package controller

import (
	"reflect"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

var now = time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)

const (
	newHash = "new"
	oldHash = "old"
)

func fixedPool(replicas int32) *chromecellv1alpha1.BrowserPool {
	return &chromecellv1alpha1.BrowserPool{
		ObjectMeta: metav1.ObjectMeta{Name: "pool"},
		Spec:       chromecellv1alpha1.BrowserPoolSpec{Replicas: new(replicas)},
	}
}

func persistentPool(replicas int32) *chromecellv1alpha1.BrowserPool {
	pool := fixedPool(replicas)
	pool.Spec.Cell.Profile = &chromecellv1alpha1.ProfileSpec{}
	return pool
}

// autoscaledPool scales between 0 and 10 with minIdle 1. desired and pending
// are the status a previous reconcile left.
func autoscaledPool(delaySeconds, desired int32, pending *chromecellv1alpha1.PendingScaleDown) *chromecellv1alpha1.BrowserPool {
	pool := fixedPool(0)
	pool.Spec.Autoscaling = &chromecellv1alpha1.AutoscalingSpec{
		MinReplicas:           ptr.To[int32](0),
		MaxReplicas:           10,
		MinIdle:               ptr.To[int32](1),
		ScaleDownDelaySeconds: new(delaySeconds),
	}
	pool.Status.DesiredReplicas = desired
	pool.Status.ScaleDown = pending
	return pool
}

func pending(ago time.Duration, replicas int32) *chromecellv1alpha1.PendingScaleDown {
	return &chromecellv1alpha1.PendingScaleDown{Since: metav1.NewMicroTime(now.Add(-ago)), Replicas: replicas}
}

type cellState int

const (
	unready cellState = iota
	leased
	terminating
	outdated
	failed
)

// cell builds pod <pool>-<ordinal> on the current template; with no states it
// is idle.
func cell(ordinal int32, states ...cellState) *corev1.Pod {
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:        cellName("pool", ordinal),
			Labels:      map[string]string{chromecellv1alpha1.LabelTemplateHash: newHash},
			Annotations: map[string]string{},
		},
		Status: corev1.PodStatus{Phase: corev1.PodRunning, PodIP: "10.0.0.1"},
	}
	readiness := corev1.ConditionTrue
	for _, s := range states {
		switch s {
		case unready:
			readiness = corev1.ConditionFalse
		case leased:
			pod.Annotations[chromecellv1alpha1.AnnotationLease] = `{"id":"x"}`
		case terminating:
			pod.DeletionTimestamp = new(metav1.NewTime(now))
		case outdated:
			pod.Labels[chromecellv1alpha1.LabelTemplateHash] = oldHash
		case failed:
			pod.Status.Phase = corev1.PodFailed
			readiness = corev1.ConditionFalse
		}
	}
	pod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: readiness}}
	return pod
}

func idleCells(ordinals ...int32) []*corev1.Pod {
	pods := make([]*corev1.Pod, 0, len(ordinals))
	for _, o := range ordinals {
		pods = append(pods, cell(o))
	}
	return pods
}

// summary is the comparable shape of a poolPlan. Deletes read "<reason>:<cell>".
type summary struct {
	Target, Desired int32
	Create          []int32
	Delete          []string
	ScaleDown       *chromecellv1alpha1.PendingScaleDown
	RequeueAfter    time.Duration
	Outdated        int32
	Replacing       string
	WaitingFor      string
	ClaimChecks     []string
}

var reasonNames = map[deleteReason]string{deleteFinished: "finished", deleteScaleDown: "scale", deleteRollout: "rollout"}

func summarize(p poolPlan) summary {
	var deletes []string
	if len(p.Delete) > 0 {
		deletes = make([]string, 0, len(p.Delete))
	}
	for _, d := range p.Delete {
		deletes = append(deletes, reasonNames[d.Reason]+":"+d.Pod.Name)
	}
	var claimChecks []string
	if len(p.ClaimChecks) > 0 {
		claimChecks = make([]string, 0, len(p.ClaimChecks))
	}
	for _, pod := range p.ClaimChecks {
		claimChecks = append(claimChecks, pod.Name)
	}
	return summary{
		Target: p.Target, Desired: p.Desired, Create: p.Create, Delete: deletes,
		ScaleDown: p.ScaleDown, RequeueAfter: p.RequeueAfter,
		Outdated: p.Rollout.Outdated, Replacing: p.Rollout.Replacing, WaitingFor: p.Rollout.WaitingFor,
		ClaimChecks: claimChecks,
	}
}

func TestPlanPool(t *testing.T) {
	cases := []struct {
		name string
		pool *chromecellv1alpha1.BrowserPool
		pods []*corev1.Pod
		want summary
	}{{
		name: "new pool creates the lowest ordinals",
		pool: fixedPool(3),
		want: summary{Target: 3, Desired: 3, Create: []int32{0, 1, 2}},
	}, {
		name: "sparse ordinals are filled from the lowest gap",
		pool: fixedPool(4), pods: idleCells(1, 4),
		want: summary{Target: 4, Desired: 4, Create: []int32{0, 2}},
	}, {
		name: "a persistent ordinal whose pod is terminating waits for it",
		pool: persistentPool(3), pods: []*corev1.Pod{cell(0), cell(1, terminating, leased), cell(2)},
		want: summary{Target: 3, Desired: 3},
	}, {
		name: "an ephemeral pool takes the next free ordinal instead of waiting",
		pool: fixedPool(3), pods: []*corev1.Pod{cell(0), cell(1, terminating, leased), cell(2)},
		want: summary{Target: 3, Desired: 3, Create: []int32{3}},
	}, {
		name: "terminating pods are not live",
		pool: fixedPool(2), pods: []*corev1.Pod{cell(0), cell(1), cell(2, terminating)},
		want: summary{Target: 2, Desired: 2},
	}, {
		name: "scale-down removes unready cells first, then idle ones from the top, never leased ones",
		pool: fixedPool(2),
		pods: []*corev1.Pod{cell(0), cell(1, unready), cell(2), cell(3, leased), cell(4)},
		want: summary{Target: 2, Desired: 2, Delete: []string{"scale:pool-1", "scale:pool-4", "scale:pool-2"}},
	}, {
		name: "scale-down prefers outdated cells within each readiness class",
		pool: fixedPool(2),
		pods: []*corev1.Pod{
			cell(0, outdated), cell(1, unready), cell(2, outdated, unready), cell(3), cell(4, outdated),
		},
		want: summary{
			Target: 2, Desired: 2, Outdated: 3, WaitingFor: "pool-1",
			Delete: []string{"scale:pool-2", "scale:pool-1", "scale:pool-4"},
		},
	}, {
		name: "a pool with only leased cells above target stays larger",
		pool: fixedPool(1), pods: []*corev1.Pod{cell(0, leased), cell(1, leased)},
		want: summary{Target: 1, Desired: 1},
	}, {
		name: "an unleased failed pod is deleted and an ephemeral pool replaces it at once",
		pool: fixedPool(2), pods: []*corev1.Pod{cell(0, failed), cell(1)},
		want: summary{Target: 2, Desired: 2, Create: []int32{2}, Delete: []string{"finished:pool-0"}},
	}, {
		name: "an unleased failed pod in a persistent pool is deleted and its ordinal waits",
		pool: persistentPool(2), pods: []*corev1.Pod{cell(0, failed), cell(1)},
		want: summary{Target: 2, Desired: 2, Delete: []string{"finished:pool-0"}},
	}, {
		name: "a leased failed pod is left to the gateway",
		pool: fixedPool(2), pods: []*corev1.Pod{cell(0, failed, leased), cell(1)},
		want: summary{Target: 2, Desired: 2},
	}, {
		name: "a persistent pool shrinks its idle tail from the top",
		pool: persistentPool(2), pods: idleCells(0, 1, 2, 3),
		want: summary{Target: 2, Desired: 2, Delete: []string{"scale:pool-3", "scale:pool-2"}},
	}, {
		name: "a persistent pool with a leased top cell waits instead of removing lower cells",
		pool: persistentPool(2), pods: []*corev1.Pod{cell(0), cell(1), cell(2), cell(3, leased)},
		want: summary{Target: 2, Desired: 2},
	}, {
		name: "a persistent pool shrinks once the top session has released its cell",
		pool: persistentPool(2), pods: idleCells(0, 1, 2),
		want: summary{Target: 2, Desired: 2, Delete: []string{"scale:pool-2"}},
	}, {
		name: "a persistent pool never removes an outdated low ordinal to shrink",
		pool: persistentPool(2), pods: []*corev1.Pod{cell(0, outdated), cell(1), cell(2)},
		want: summary{Target: 2, Desired: 2, Delete: []string{"scale:pool-2"}, Outdated: 1, WaitingFor: "pool-2"},
	}, {
		name: "a persistent pool recreates a replaced cell at the same ordinal",
		pool: persistentPool(2), pods: idleCells(1),
		want: summary{Target: 2, Desired: 2, Create: []int32{0}},
	}, {
		name: "a persistent pool re-checks the claims of its unleased unready cells",
		pool: persistentPool(3), pods: []*corev1.Pod{cell(0, unready), cell(1, unready, leased), cell(2)},
		want: summary{Target: 3, Desired: 3, ClaimChecks: []string{"pool-0"}},
	}, {
		name: "an empty autoscaled pool wakes through minIdle",
		pool: autoscaledPool(60, 0, nil),
		want: summary{Target: 1, Desired: 1, Create: []int32{0}},
	}, {
		name: "autoscaled target is leased plus minIdle",
		pool: autoscaledPool(60, 2, nil), pods: []*corev1.Pod{cell(0, leased), cell(1, leased)},
		want: summary{Target: 3, Desired: 3, Create: []int32{2}},
	}, {
		name: "an autoscaled pool without a delay shrinks at once",
		pool: autoscaledPool(0, 3, nil), pods: idleCells(0, 1, 2),
		want: summary{Target: 1, Desired: 1, Delete: []string{"scale:pool-2", "scale:pool-1"}},
	}, {
		name: "scale-down delay not elapsed holds the size and starts the window",
		pool: autoscaledPool(60, 3, nil), pods: idleCells(0, 1, 2),
		want: summary{Target: 1, Desired: 3, ScaleDown: pending(0, 1), RequeueAfter: 60 * time.Second},
	}, {
		name: "scale-down window keeps its start and the highest target",
		pool: autoscaledPool(60, 3, pending(20*time.Second, 2)), pods: idleCells(0, 1, 2),
		want: summary{Target: 1, Desired: 3, ScaleDown: pending(20*time.Second, 2), RequeueAfter: 40 * time.Second},
	}, {
		name: "released cells are recreated while the window runs",
		pool: autoscaledPool(60, 3, pending(10*time.Second, 1)), pods: idleCells(0, 1),
		want: summary{
			Target: 1, Desired: 3, Create: []int32{2},
			ScaleDown: pending(10*time.Second, 1), RequeueAfter: 50 * time.Second,
		},
	}, {
		name: "a lowered maxReplicas caps a size held for the delay",
		pool: autoscaledPool(60, 12, pending(10*time.Second, 1)), pods: idleCells(0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11),
		want: summary{
			Target: 1, Desired: 10, Delete: []string{"scale:pool-11", "scale:pool-10"},
			ScaleDown: pending(10*time.Second, 1), RequeueAfter: 50 * time.Second,
		},
	}, {
		name: "scale-down delay elapsed shrinks to the highest target in the window",
		pool: autoscaledPool(60, 4, pending(61*time.Second, 2)), pods: idleCells(0, 1, 2, 3),
		want: summary{Target: 1, Desired: 2, Delete: []string{"scale:pool-3", "scale:pool-2"}},
	}, {
		name: "a window recorded in the future restarts",
		pool: autoscaledPool(60, 3, pending(-30*time.Second, 1)), pods: idleCells(0, 1, 2),
		want: summary{Target: 1, Desired: 3, ScaleDown: pending(0, 1), RequeueAfter: 60 * time.Second},
	}, {
		name: "a window recorded for a larger pool restarts",
		pool: autoscaledPool(60, 3, pending(61*time.Second, 3)), pods: idleCells(0, 1, 2),
		want: summary{Target: 1, Desired: 3, ScaleDown: pending(0, 1), RequeueAfter: 60 * time.Second},
	}, {
		name: "demand back at the desired size cancels the window",
		pool: autoscaledPool(60, 2, pending(30*time.Second, 1)), pods: []*corev1.Pod{cell(0, leased), cell(1)},
		want: summary{Target: 2, Desired: 2},
	}, {
		name: "rollout replaces one unleased outdated cell, unready first",
		pool: fixedPool(3), pods: []*corev1.Pod{cell(0, outdated), cell(1, outdated, unready), cell(2, outdated, leased)},
		want: summary{Target: 3, Desired: 3, Outdated: 3, Replacing: "pool-1", Delete: []string{"rollout:pool-1"}},
	}, {
		name: "rollout replaces the highest idle outdated cell",
		pool: fixedPool(3), pods: []*corev1.Pod{cell(0, outdated), cell(1, outdated), cell(2)},
		want: summary{Target: 3, Desired: 3, Outdated: 2, Replacing: "pool-1", Delete: []string{"rollout:pool-1"}},
	}, {
		name: "a broken new template stops proactive replacement after one cell",
		pool: fixedPool(3), pods: []*corev1.Pod{cell(0, unready), cell(1, outdated), cell(2, outdated)},
		want: summary{Target: 3, Desired: 3, Outdated: 2, WaitingFor: "pool-0"},
	}, {
		name: "rollout waits for the replaced cell to finish terminating",
		pool: persistentPool(3), pods: []*corev1.Pod{cell(0, terminating, outdated), cell(1, outdated), cell(2, outdated)},
		want: summary{Target: 3, Desired: 3, Outdated: 2, WaitingFor: "pool-0"},
	}, {
		name: "rollout waits for a missing cell to be created",
		pool: fixedPool(3), pods: []*corev1.Pod{cell(0, outdated), cell(1, outdated)},
		want: summary{Target: 3, Desired: 3, Create: []int32{2}, Outdated: 2, WaitingFor: "pool-2"},
	}, {
		name: "rollout waits while the pool shrinks, which removes outdated cells first",
		pool: fixedPool(1), pods: []*corev1.Pod{cell(0, outdated), cell(1)},
		want: summary{Target: 1, Desired: 1, Outdated: 1, WaitingFor: "pool-0", Delete: []string{"scale:pool-0"}},
	}, {
		name: "rollout leaves leased outdated cells to their sessions",
		pool: fixedPool(2), pods: []*corev1.Pod{cell(0, outdated, leased), cell(1, outdated, leased)},
		want: summary{Target: 2, Desired: 2, Outdated: 2},
	}}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			pods := make([]corev1.Pod, 0, len(tc.pods))
			for _, p := range tc.pods {
				pods = append(pods, *p)
			}
			got := summarize(planPool(tc.pool, indexCells("pool", pods), newHash, now))
			if !reflect.DeepEqual(got, tc.want) {
				t.Errorf("plan mismatch\n got: %+v\nwant: %+v", got, tc.want)
			}
		})
	}
}

func TestTargetSize(t *testing.T) {
	autoscaled := func(minReplicas, maxReplicas, minIdle int32) *chromecellv1alpha1.BrowserPoolSpec {
		return &chromecellv1alpha1.BrowserPoolSpec{
			Replicas: ptr.To[int32](7),
			Autoscaling: &chromecellv1alpha1.AutoscalingSpec{
				MinReplicas: new(minReplicas), MaxReplicas: maxReplicas, MinIdle: new(minIdle),
			},
		}
	}
	cases := []struct {
		name   string
		spec   *chromecellv1alpha1.BrowserPoolSpec
		leased int32
		want   int32
	}{
		{"fixed ignores leases", &chromecellv1alpha1.BrowserPoolSpec{Replicas: ptr.To[int32](3)}, 9, 3},
		{"fixed defaults to one", &chromecellv1alpha1.BrowserPoolSpec{}, 0, 1},
		{"autoscaled ignores replicas", autoscaled(0, 10, 2), 3, 5},
		{"clamped to max", autoscaled(0, 4, 2), 3, 4},
		{"clamped to min", autoscaled(3, 10, 1), 0, 3},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := targetSize(tc.spec, tc.leased); got != tc.want {
				t.Errorf("targetSize = %d, want %d", got, tc.want)
			}
		})
	}
}
