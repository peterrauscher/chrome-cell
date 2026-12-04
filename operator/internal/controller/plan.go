package controller

import (
	"slices"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// deleteReason says why the plan deletes a cell; it picks the event.
type deleteReason int

const (
	// deleteFinished removes a pod in a terminal phase so it can be recreated.
	deleteFinished deleteReason = iota
	// deleteScaleDown removes a cell the pool no longer needs.
	deleteScaleDown
	// deleteRollout removes an outdated cell so it is recreated from the
	// current template.
	deleteRollout
	// deleteClaimHolder removes an unleased, unready cell whose profile claim
	// is being deleted. Claim protection keeps the claim until no pod uses
	// it, so without this the cell and its claim would wait on each other.
	deleteClaimHolder
)

// deletion is a conditional delete of a pod observed without a lease. The
// delete carries the observed uid and resourceVersion, so it loses against any
// lease the gateway wrote since.
type deletion struct {
	Pod    *corev1.Pod
	Reason deleteReason
}

// poolPlan is everything one reconcile should do to a pool, decided from
// observed state alone.
type poolPlan struct {
	// Counts summarises the observed cells for status.
	Counts cellCounts
	// Target is the size the pool's spec and leases ask for right now.
	Target int32
	// Desired is the size the pool converges to: Target, held up while a
	// scale-down waits out its delay (status.desiredReplicas).
	Desired int32
	// ScaleDown is the pending scale-down to persist in status.
	ScaleDown *chromecellv1alpha1.PendingScaleDown
	// RequeueAfter wakes the pool when the scale-down delay elapses.
	RequeueAfter time.Duration
	// Create lists the ordinals to create, lowest first.
	Create []int32
	// Delete lists the conditional deletes to issue.
	Delete []deletion
	// ClaimChecks lists the unleased, not-ready cells of a persistent pool
	// whose profile claim the shell re-checks.
	ClaimChecks []*corev1.Pod
	Rollout     rolloutStatus
}

// rolloutStatus explains the rollout for the UpToDate condition.
type rolloutStatus struct {
	// Outdated counts live cells created from an older template.
	Outdated int32
	// Replacing names the outdated cell deleted this round.
	Replacing string
	// WaitingFor names a cell that blocks the next replacement: missing,
	// terminating, or on the current template but not ready.
	WaitingFor string
	// Leased names one outdated cell that waits for its session to end.
	Leased string
}

// planPool decides the pool's size and the pod writes for this reconcile.
// hash identifies the current pod template.
func planPool(pool *chromecellv1alpha1.BrowserPool, c cells, hash string, now time.Time) poolPlan {
	var p poolPlan
	p.Counts = countCells(c)
	p.Target = targetSize(&pool.Spec, p.Counts.leased)
	p.Desired, p.ScaleDown, p.RequeueAfter = stabilize(&pool.Spec, pool.Status.DesiredReplicas,
		pool.Status.ScaleDown, p.Target, now)

	ordinals := c.ordinals()
	persistent := pool.Spec.Cell.Profile != nil

	// A pod in a terminal phase never runs again. Delete it (unless a session
	// still holds it; the gateway reaps that lease) and recreate its ordinal.
	var live int32
	finished := map[int32]bool{}
	for _, ordinal := range ordinals {
		pod := c[ordinal]
		if isTerminating(pod) {
			continue
		}
		if isFinished(pod) && !isLeased(pod) {
			p.Delete = append(p.Delete, deletion{Pod: pod, Reason: deleteFinished})
			finished[ordinal] = true
			continue
		}
		live++
		if persistent && !isLeased(pod) && !isReady(pod) {
			// Its claim may be missing or lost; a cell Pending on it would
			// otherwise wait forever.
			p.ClaimChecks = append(p.ClaimChecks, pod)
		}
	}

	// waiting names a missing ordinal that cannot be created yet.
	var waiting string
	switch {
	case live < p.Desired:
		// Fill the lowest ordinals that are not live. In a persistent pool an
		// ordinal whose old pod is still terminating waits for it: its profile
		// claim is bound to that ordinal. An ephemeral cell has nothing to
		// re-attach, so it takes the next free ordinal instead of waiting
		// (also for a pod stuck terminating on a dead node).
		need := p.Desired - live
		for ordinal := int32(0); need > 0; ordinal++ {
			pod, exists := c[ordinal]
			switch {
			case !exists:
				p.Create = append(p.Create, ordinal)
			case persistent && (isTerminating(pod) || finished[ordinal]):
				if waiting == "" {
					waiting = pod.Name
				}
			default:
				continue
			}
			need--
		}
	case live > p.Desired && persistent:
		p.Delete = append(p.Delete, trailingVictims(c, ordinals, finished, live-p.Desired)...)
	case live > p.Desired:
		p.Delete = append(p.Delete, scaleDownVictims(c, ordinals, finished, hash, live-p.Desired)...)
	}

	var next *corev1.Pod
	p.Rollout, next = planRollout(c, ordinals, finished, hash)
	if next == nil {
		// Nothing replaceable now: every outdated cell (if any) is leased.
		p.Rollout.WaitingFor = ""
		return p
	}
	if p.Rollout.WaitingFor == "" {
		p.Rollout.WaitingFor = firstBlocker(pool.Name, c, ordinals, &p, waiting)
	}
	if p.Rollout.WaitingFor == "" {
		p.Rollout.Replacing = next.Name
		p.Delete = append(p.Delete, deletion{Pod: next, Reason: deleteRollout})
	}
	return p
}

// targetSize is spec.replicas, or clamp(leased + minIdle, min, max) when
// autoscaling.
func targetSize(spec *chromecellv1alpha1.BrowserPoolSpec, leased int32) int32 {
	a := spec.Autoscaling
	if a == nil {
		return ptr.Deref(spec.Replicas, chromecellv1alpha1.DefaultReplicas)
	}
	want := leased + ptr.Deref(a.MinIdle, chromecellv1alpha1.DefaultMinIdle)
	return min(max(want, ptr.Deref(a.MinReplicas, chromecellv1alpha1.DefaultMinReplicas)), a.MaxReplicas)
}

// stabilize returns the desired size. Growth is immediate. An autoscaled pool
// shrinks only after the target has stayed below the desired size for
// scaleDownDelaySeconds, and then to the highest target seen in that window.
// The window is persisted in status; one recorded in the future (a leader
// with a skewed clock) or for a larger pool is discarded.
func stabilize(
	spec *chromecellv1alpha1.BrowserPoolSpec,
	desired int32,
	prev *chromecellv1alpha1.PendingScaleDown,
	target int32,
	now time.Time,
) (int32, *chromecellv1alpha1.PendingScaleDown, time.Duration) {
	if spec.Autoscaling == nil {
		return target, nil, 0
	}
	// A lowered maxReplicas applies at once, also to a size held for the delay.
	desired = min(desired, spec.Autoscaling.MaxReplicas)
	if target >= desired {
		return target, nil, 0
	}
	delay := time.Duration(ptr.Deref(spec.Autoscaling.ScaleDownDelaySeconds,
		chromecellv1alpha1.DefaultScaleDownDelaySeconds)) * time.Second
	if delay == 0 {
		return target, nil, 0
	}

	// Status keeps microseconds; truncating here keeps the plan equal to what
	// the next reconcile reads back, so an unchanged status is not patched.
	pending := &chromecellv1alpha1.PendingScaleDown{
		Since:    metav1.NewMicroTime(now.Truncate(time.Microsecond)),
		Replicas: target,
	}
	if prev != nil && prev.Replicas < desired && !prev.Since.After(now) {
		pending.Since = prev.Since
		pending.Replicas = max(prev.Replicas, target)
	}
	if elapsed := now.Sub(pending.Since.Time); elapsed < delay {
		return desired, pending, delay - elapsed
	}
	return pending.Replicas, nil, 0
}

// trailingVictims picks up to n live cells of a persistent pool from the
// highest ordinal down and stops at the first leased one. A persistent cell's
// ordinal is its profile's identity, so the pool keeps ordinals 0..desired-1
// and never removes a lower cell to get around a leased higher one. The pool
// stays larger until that session ends: its release deletes the pod, and the
// ordinal is not recreated above the desired size.
func trailingVictims(c cells, ordinals []int32, finished map[int32]bool, n int32) []deletion {
	var victims []deletion
	for _, ordinal := range slices.Backward(ordinals) {
		if int32(len(victims)) == n {
			break
		}
		pod := c[ordinal]
		if isTerminating(pod) || finished[ordinal] {
			continue
		}
		if isLeased(pod) {
			break
		}
		victims = append(victims, deletion{Pod: pod, Reason: deleteScaleDown})
	}
	return victims
}

// scaleDownVictims picks up to n unleased live cells of an ephemeral pool:
// unready ones first, then idle ones; within each, outdated cells first
// (they would be replaced anyway), then the highest ordinal. Leased cells are
// never candidates; with too few candidates the pool simply stays larger.
func scaleDownVictims(c cells, ordinals []int32, finished map[int32]bool, hash string, n int32) []deletion {
	// Buckets in deletion order: unready outdated, unready current, idle
	// outdated, idle current.
	var buckets [4][]deletion
	for _, ordinal := range slices.Backward(ordinals) {
		pod := c[ordinal]
		if isTerminating(pod) || finished[ordinal] || isLeased(pod) {
			continue
		}
		rank := 0
		if isIdle(pod) {
			rank = 2
		}
		if pod.Labels[chromecellv1alpha1.LabelTemplateHash] == hash {
			rank++
		}
		buckets[rank] = append(buckets[rank], deletion{Pod: pod, Reason: deleteScaleDown})
	}
	victims := slices.Concat(buckets[:]...)
	return victims[:min(int(n), len(victims))]
}

// planRollout counts outdated cells and picks the next one to replace:
// unleased unready ones first, then idle ones, each the highest ordinal.
// Leased outdated cells are replaced when their session ends, because the
// release deletes the pod and the recreated one uses the current template.
//
// The gate only limits proactive replacement. Cells recreated after a
// release or created by a scale-up always use the current template, so a
// broken template still spreads through a busy pool as sessions end; the
// Ready and UpToDate conditions show it, and the fix is to roll the spec back.
func planRollout(c cells, ordinals []int32, finished map[int32]bool, hash string) (rolloutStatus, *corev1.Pod) {
	var r rolloutStatus
	var unready, idle *corev1.Pod
	for _, ordinal := range ordinals {
		pod := c[ordinal]
		if isTerminating(pod) || finished[ordinal] {
			continue
		}
		if pod.Labels[chromecellv1alpha1.LabelTemplateHash] == hash {
			if !isReady(pod) && r.WaitingFor == "" {
				// A cell on the current template that is not ready may be a
				// broken template: replace nothing more proactively until it is.
				r.WaitingFor = pod.Name
			}
			continue
		}
		r.Outdated++
		switch {
		case isLeased(pod):
			r.Leased = pod.Name
		case isReady(pod):
			idle = pod
		default:
			unready = pod
		}
	}
	if unready != nil {
		return r, unready
	}
	return r, idle
}

// firstBlocker names a cell that keeps the pool below full strength, so a
// replacement must wait: one being created or deleted, or still terminating.
func firstBlocker(poolName string, c cells, ordinals []int32, p *poolPlan, waiting string) string {
	switch {
	case waiting != "":
		return waiting
	case len(p.Create) > 0:
		return cellName(poolName, p.Create[0])
	case len(p.Delete) > 0:
		return p.Delete[0].Pod.Name
	}
	for _, ordinal := range ordinals {
		if isTerminating(c[ordinal]) {
			return c[ordinal].Name
		}
	}
	return ""
}
