package controller

import (
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// poolPlan is everything one reconcile should do to a pool, decided from
// observed state alone. Every pod write it asks for is a compare-and-swap, so a
// plan computed from a stale cache can lose a race but never break the lease
// contract.
type poolPlan struct {
	// Counts summarises the observed cells for status.
	Counts cellCounts
	// Target is the size the pool converges to (status.desiredReplicas).
	Target int32
	// Goal is the size this reconcile shrinks towards; it lags Target while
	// the scale-down delay runs.
	Goal int32
	// Replicas is the StatefulSet size to apply now. It only drops below the
	// current size past cells that are already removable.
	Replicas int32
	// ScaleDown is the pending scale-down to persist in status.
	ScaleDown *chromecellv1alpha1.PendingScaleDown
	// RequeueAfter wakes the pool when the scale-down delay elapses.
	RequeueAfter time.Duration
	// BlockedBy names the leased trailing cell that stops the shrink.
	BlockedBy string
	// Drain lists trailing cells to mark draining, highest ordinal first.
	// Apply them in order and stop at the first lost race.
	Drain []*corev1.Pod
	// Undrain lists draining cells the pool needs again.
	Undrain []*corev1.Pod
	Rollout rolloutPlan
}

// rolloutPlan replaces outdated cells one at a time.
type rolloutPlan struct {
	// Known is false until the StatefulSet controller has observed the
	// current template; without it a cell's revision cannot be judged.
	Known    bool
	Revision string
	// Outdated counts kept cells that run an older revision.
	Outdated int32
	// Drain is the outdated cell to drain this round.
	Drain *corev1.Pod
	// Delete is the drained outdated cell to delete this round.
	Delete *corev1.Pod
	// WaitingFor names a cell that must be running and ready before the next
	// replacement starts.
	WaitingFor string
	// Leased names one outdated cell that waits for its session to end.
	Leased string
}

// planPool decides the pool's size and the pod writes for this reconcile. sts
// is nil before the StatefulSet exists.
func planPool(pool *chromecellv1alpha1.BrowserPool, sts *appsv1.StatefulSet, c cells, now time.Time) poolPlan {
	var p poolPlan
	p.Counts = countCells(c)
	p.Target = targetSize(&pool.Spec, p.Counts.leased)

	current := p.Target
	if sts != nil {
		current = ptr.Deref(sts.Spec.Replicas, 1)
	}

	p.Goal = p.Target
	if p.Target < current {
		p.Goal, p.ScaleDown, p.RequeueAfter = stabilize(&pool.Spec, pool.Status.ScaleDown, p.Target, current, now)
	}

	// floor is the lowest ordinal being removed: cells below it are kept.
	floor := max(p.Goal, current)
	p.Replicas = floor
	for ordinal := current - 1; ordinal >= p.Goal; ordinal-- {
		pod := c[ordinal]
		if !isRemovable(pod) {
			if isLeased(pod) {
				p.BlockedBy = pod.Name
				break
			}
			p.Drain = append(p.Drain, pod)
		}
		floor = ordinal
		if len(p.Drain) == 0 {
			p.Replicas = ordinal
		}
	}
	if p.ScaleDown != nil && p.Replicas <= p.ScaleDown.Replicas {
		p.ScaleDown = nil
	}

	p.Rollout = planRollout(pool.Name, sts, c, floor)
	if p.Rollout.Known {
		// Without a known revision a draining cell below the floor may be a
		// replacement in progress; leave it until the revision is known.
		for ordinal := range floor {
			pod := c[ordinal]
			if pod != nil && !isTerminating(pod) && isDraining(pod) && pod != p.Rollout.Delete {
				p.Undrain = append(p.Undrain, pod)
			}
		}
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

// stabilize holds a scale-down until the target has stayed below the current
// size for scaleDownDelaySeconds, then shrinks to the highest target seen in
// that window. It returns the goal size, the pending scale-down to persist and
// how long to wait.
func stabilize(
	spec *chromecellv1alpha1.BrowserPoolSpec,
	prev *chromecellv1alpha1.PendingScaleDown,
	target, current int32,
	now time.Time,
) (int32, *chromecellv1alpha1.PendingScaleDown, time.Duration) {
	// A fixed-size pool shrinks as soon as the user asks.
	if spec.Autoscaling == nil {
		return target, nil, 0
	}
	delay := time.Duration(ptr.Deref(spec.Autoscaling.ScaleDownDelaySeconds,
		chromecellv1alpha1.DefaultScaleDownDelaySeconds)) * time.Second
	if delay == 0 {
		return target, nil, 0
	}

	// Status stores whole seconds; truncating keeps the plan equal to what the
	// next reconcile reads back, so an unchanged status is not patched again.
	pending := &chromecellv1alpha1.PendingScaleDown{Since: metav1.NewTime(now).Rfc3339Copy(), Replicas: target}
	// A recorded target at or above the current size belongs to an older
	// window; the pool has shrunk or grown since.
	if prev != nil && prev.Replicas < current {
		pending.Since = prev.Since
		pending.Replicas = max(prev.Replicas, target)
	}
	if elapsed := now.Sub(pending.Since.Time); elapsed < delay {
		return current, pending, delay - elapsed
	}
	return pending.Replicas, pending, 0
}

// planRollout picks the next outdated cell to replace. The StatefulSet uses
// OnDelete, so a cell moves to the new revision only when deleted. Leased
// cells are never touched. A new replacement starts only when every kept cell
// exists and every updated one is ready, so at most one cell is down for the
// rollout and a broken new revision stops it after the first cell.
func planRollout(poolName string, sts *appsv1.StatefulSet, c cells, floor int32) rolloutPlan {
	if sts == nil || sts.Status.ObservedGeneration < sts.Generation || sts.Status.UpdateRevision == "" {
		return rolloutPlan{}
	}
	r := rolloutPlan{Known: true, Revision: sts.Status.UpdateRevision}
	var next *corev1.Pod
	// Ascending order, so the highest ordinal wins each pick: high ordinals
	// are the least likely to be leased next (the gateway allocates lowest first).
	for ordinal := range floor {
		pod := c[ordinal]
		if pod == nil || isTerminating(pod) {
			r.WaitingFor = cellName(poolName, ordinal)
			continue
		}
		if pod.Labels[appsv1.ControllerRevisionHashLabelKey] == r.Revision {
			if !isReady(pod) {
				r.WaitingFor = pod.Name
			}
			continue
		}
		r.Outdated++
		switch {
		case isLeased(pod):
			r.Leased = pod.Name
		case isDraining(pod):
			// Drained by an earlier reconcile: finish that replacement first.
			r.Delete = pod
		default:
			// Idle or unready: replacing it costs no session.
			next = pod
		}
	}
	if r.Delete == nil && r.WaitingFor == "" {
		r.Drain = next
	}
	return r
}
