package controller

import (
	"reflect"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

var now = time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)

const (
	oldRev = "pool-old"
	newRev = "pool-new"
)

func fixedPool(replicas int32) *chromecellv1alpha1.BrowserPool {
	return &chromecellv1alpha1.BrowserPool{
		ObjectMeta: metav1.ObjectMeta{Name: "pool"},
		Spec:       chromecellv1alpha1.BrowserPoolSpec{Replicas: new(replicas)},
	}
}

// autoscaledPool scales between 0 and 10 with minIdle 1.
func autoscaledPool(delaySeconds int32, pending *chromecellv1alpha1.PendingScaleDown) *chromecellv1alpha1.BrowserPool {
	pool := fixedPool(0)
	pool.Spec.Autoscaling = &chromecellv1alpha1.AutoscalingSpec{
		MinReplicas:           ptr.To[int32](0),
		MaxReplicas:           10,
		MinIdle:               ptr.To[int32](1),
		ScaleDownDelaySeconds: new(delaySeconds),
	}
	pool.Status.ScaleDown = pending
	return pool
}

func pending(ago time.Duration, replicas int32) *chromecellv1alpha1.PendingScaleDown {
	return &chromecellv1alpha1.PendingScaleDown{Since: metav1.NewTime(now.Add(-ago)), Replicas: replicas}
}

// statefulSet has an observed update revision unless rev is empty.
func statefulSet(replicas int32, rev string) *appsv1.StatefulSet {
	return &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Generation: 1},
		Spec:       appsv1.StatefulSetSpec{Replicas: new(replicas)},
		Status:     appsv1.StatefulSetStatus{ObservedGeneration: 1, UpdateRevision: rev},
	}
}

type cellState int

const (
	ready cellState = iota
	unready
	leased
	draining
	terminating
	outdated
)

// cell builds pod <pool>-<ordinal> at newRev; states add to a ready, idle cell.
func cell(ordinal int32, states ...cellState) *corev1.Pod {
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
		Name:        cellName("pool", ordinal),
		Labels:      map[string]string{appsv1.ControllerRevisionHashLabelKey: newRev},
		Annotations: map[string]string{},
	}}
	readiness := corev1.ConditionTrue
	for _, s := range states {
		switch s {
		case unready:
			readiness = corev1.ConditionFalse
		case leased:
			pod.Annotations[chromecellv1alpha1.AnnotationLease] = `{"id":"x"}`
		case draining:
			pod.Annotations[chromecellv1alpha1.AnnotationDraining] = chromecellv1alpha1.DrainingTrue
		case terminating:
			pod.DeletionTimestamp = new(metav1.NewTime(now))
		case outdated:
			pod.Labels[appsv1.ControllerRevisionHashLabelKey] = oldRev
		}
	}
	pod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: readiness}}
	return pod
}

func idleCells(n int32) []*corev1.Pod {
	pods := make([]*corev1.Pod, n)
	for i := range n {
		pods[i] = cell(i)
	}
	return pods
}

func with(pods []*corev1.Pod, replace ...*corev1.Pod) []*corev1.Pod {
	out := append([]*corev1.Pod(nil), pods...)
	for _, r := range replace {
		ordinal, _ := cellOrdinal("pool", r.Name)
		out[ordinal] = r
	}
	return out
}

func without(pods []*corev1.Pod, ordinals ...int32) []*corev1.Pod {
	out := append([]*corev1.Pod(nil), pods...)
	for _, o := range ordinals {
		out[o] = nil
	}
	return out
}

// summary is the comparable shape of a poolPlan.
type summary struct {
	Target, Goal, Replicas int32
	Drain, Undrain         []string
	BlockedBy              string
	ScaleDown              *chromecellv1alpha1.PendingScaleDown
	RequeueAfter           time.Duration
	RolloutDrain           string
	RolloutDelete          string
	WaitingFor             string
	Outdated               int32
}

func summarize(p poolPlan) summary {
	names := func(pods []*corev1.Pod) []string {
		if len(pods) == 0 {
			return nil
		}
		out := make([]string, 0, len(pods))
		for _, pod := range pods {
			out = append(out, pod.Name)
		}
		return out
	}
	name := func(pod *corev1.Pod) string {
		if pod == nil {
			return ""
		}
		return pod.Name
	}
	return summary{
		Target: p.Target, Goal: p.Goal, Replicas: p.Replicas,
		Drain: names(p.Drain), Undrain: names(p.Undrain),
		BlockedBy: p.BlockedBy, ScaleDown: p.ScaleDown, RequeueAfter: p.RequeueAfter,
		RolloutDrain: name(p.Rollout.Drain), RolloutDelete: name(p.Rollout.Delete),
		WaitingFor: p.Rollout.WaitingFor, Outdated: p.Rollout.Outdated,
	}
}

func TestPlanPool(t *testing.T) {
	cases := []struct {
		name string
		pool *chromecellv1alpha1.BrowserPool
		sts  *appsv1.StatefulSet
		pods []*corev1.Pod
		want summary
	}{{
		name: "new pool starts at its target",
		pool: fixedPool(3),
		want: summary{Target: 3, Goal: 3, Replicas: 3},
	}, {
		name: "scale up is immediate",
		pool: fixedPool(4), sts: statefulSet(2, newRev), pods: idleCells(2),
		want: summary{Target: 4, Goal: 4, Replicas: 4, WaitingFor: "pool-3"},
	}, {
		name: "shrink drains the idle tail first",
		pool: fixedPool(2), sts: statefulSet(4, newRev), pods: idleCells(4),
		want: summary{Target: 2, Goal: 2, Replicas: 4, Drain: []string{"pool-3", "pool-2"}},
	}, {
		name: "shrink removes a drained tail",
		pool: fixedPool(2), sts: statefulSet(4, newRev),
		pods: with(idleCells(4), cell(2, draining), cell(3, draining)),
		want: summary{Target: 2, Goal: 2, Replicas: 2},
	}, {
		name: "shrink removes drained cells above a cell still to drain",
		pool: fixedPool(2), sts: statefulSet(4, newRev), pods: with(idleCells(4), cell(3, draining)),
		want: summary{Target: 2, Goal: 2, Replicas: 3, Drain: []string{"pool-2"}},
	}, {
		name: "missing and terminating cells are removable",
		pool: fixedPool(2), sts: statefulSet(4, newRev), pods: without(with(idleCells(4), cell(2, terminating, leased)), 3),
		want: summary{Target: 2, Goal: 2, Replicas: 2},
	}, {
		name: "leased trailing cell blocks the shrink",
		pool: fixedPool(2), sts: statefulSet(4, newRev), pods: with(idleCells(4), cell(3, leased)),
		want: summary{Target: 2, Goal: 2, Replicas: 4, BlockedBy: "pool-3"},
	}, {
		name: "partial shrink stops at a leased cell",
		pool: fixedPool(1), sts: statefulSet(4, newRev), pods: with(idleCells(4), cell(2, leased)),
		want: summary{Target: 1, Goal: 1, Replicas: 4, Drain: []string{"pool-3"}, BlockedBy: "pool-2"},
	}, {
		name: "partial shrink removes the drained tail above a leased cell",
		pool: fixedPool(1), sts: statefulSet(4, newRev), pods: with(idleCells(4), cell(2, leased), cell(3, draining)),
		want: summary{Target: 1, Goal: 1, Replicas: 3, BlockedBy: "pool-2"},
	}, {
		name: "a leased cell that is also draining blocks and is undrained",
		pool: fixedPool(2), sts: statefulSet(3, newRev), pods: with(idleCells(3), cell(2, leased, draining)),
		want: summary{Target: 2, Goal: 2, Replicas: 3, BlockedBy: "pool-2", Undrain: []string{"pool-2"}},
	}, {
		name: "draining cells below the target are undrained",
		pool: fixedPool(4), sts: statefulSet(3, newRev), pods: with(idleCells(3), cell(1, draining), cell(2, draining)),
		want: summary{Target: 4, Goal: 4, Replicas: 4, Undrain: []string{"pool-1", "pool-2"}, WaitingFor: "pool-3"},
	}, {
		name: "draining cells are left alone while the revision is unknown",
		pool: fixedPool(3), sts: statefulSet(3, ""), pods: with(idleCells(3), cell(1, draining)),
		want: summary{Target: 3, Goal: 3, Replicas: 3},
	}, {
		name: "autoscaled target is leased plus minIdle",
		pool: autoscaledPool(0, nil), sts: statefulSet(3, newRev), pods: with(idleCells(3), cell(0, leased), cell(1, leased)),
		want: summary{Target: 3, Goal: 3, Replicas: 3},
	}, {
		name: "scale-down delay not elapsed holds the size and starts the window",
		pool: autoscaledPool(60, nil), sts: statefulSet(3, newRev), pods: idleCells(3),
		want: summary{
			Target: 1, Goal: 3, Replicas: 3,
			ScaleDown: pending(0, 1), RequeueAfter: 60 * time.Second,
		},
	}, {
		name: "scale-down window keeps its start and the highest target",
		pool: autoscaledPool(60, pending(20*time.Second, 2)), sts: statefulSet(3, newRev), pods: idleCells(3),
		want: summary{
			Target: 1, Goal: 3, Replicas: 3,
			ScaleDown: pending(20*time.Second, 2), RequeueAfter: 40 * time.Second,
		},
	}, {
		name: "scale-down delay elapsed shrinks to the highest target in the window",
		pool: autoscaledPool(60, pending(61*time.Second, 2)), sts: statefulSet(4, newRev), pods: idleCells(4),
		want: summary{
			Target: 1, Goal: 2, Replicas: 4, Drain: []string{"pool-3", "pool-2"},
			ScaleDown: pending(61*time.Second, 2),
		},
	}, {
		name: "scale-down window ends once the pool reaches its goal",
		pool: autoscaledPool(60, pending(61*time.Second, 2)), sts: statefulSet(4, newRev),
		pods: with(idleCells(4), cell(2, draining), cell(3, draining)),
		want: summary{Target: 1, Goal: 2, Replicas: 2},
	}, {
		name: "a window recorded for a larger pool is discarded",
		pool: autoscaledPool(60, pending(61*time.Second, 3)), sts: statefulSet(3, newRev), pods: idleCells(3),
		want: summary{
			Target: 1, Goal: 3, Replicas: 3,
			ScaleDown: pending(0, 1), RequeueAfter: 60 * time.Second,
		},
	}, {
		name: "demand back at the current size cancels the window",
		pool: autoscaledPool(60, pending(30*time.Second, 1)), sts: statefulSet(2, newRev),
		pods: with(idleCells(2), cell(0, leased)),
		want: summary{Target: 2, Goal: 2, Replicas: 2},
	}, {
		name: "rollout drains the highest idle outdated cell",
		pool: fixedPool(4), sts: statefulSet(4, newRev),
		pods: []*corev1.Pod{cell(0, outdated), cell(1, outdated), cell(2, outdated, leased), cell(3)},
		want: summary{Target: 4, Goal: 4, Replicas: 4, Outdated: 3, RolloutDrain: "pool-1"},
	}, {
		name: "rollout deletes the drained outdated cell and undrains other ones",
		pool: fixedPool(3), sts: statefulSet(3, newRev),
		pods: []*corev1.Pod{cell(0, outdated, draining), cell(1, outdated, draining), cell(2, outdated)},
		want: summary{Target: 3, Goal: 3, Replicas: 3, Outdated: 3, RolloutDelete: "pool-1", Undrain: []string{"pool-0"}},
	}, {
		name: "rollout waits for an updated cell to become ready",
		pool: fixedPool(3), sts: statefulSet(3, newRev),
		pods: []*corev1.Pod{cell(0, outdated), cell(1, unready), cell(2, outdated)},
		want: summary{Target: 3, Goal: 3, Replicas: 3, Outdated: 2, WaitingFor: "pool-1"},
	}, {
		name: "rollout waits for a replaced cell to come back",
		pool: fixedPool(3), sts: statefulSet(3, newRev),
		pods: []*corev1.Pod{cell(0, outdated), cell(1, terminating), nil},
		want: summary{Target: 3, Goal: 3, Replicas: 3, Outdated: 1, WaitingFor: "pool-2"},
	}, {
		name: "rollout replaces an unready outdated cell",
		pool: fixedPool(2), sts: statefulSet(2, newRev),
		pods: []*corev1.Pod{cell(0), cell(1, outdated, unready)},
		want: summary{Target: 2, Goal: 2, Replicas: 2, Outdated: 1, RolloutDrain: "pool-1"},
	}, {
		name: "rollout never touches leased cells",
		pool: fixedPool(2), sts: statefulSet(2, newRev),
		pods: []*corev1.Pod{cell(0, outdated, leased), cell(1, outdated, leased)},
		want: summary{Target: 2, Goal: 2, Replicas: 2, Outdated: 2},
	}, {
		name: "rollout ignores cells being removed",
		pool: fixedPool(1), sts: statefulSet(2, newRev),
		pods: []*corev1.Pod{cell(0), cell(1, outdated)},
		want: summary{Target: 1, Goal: 1, Replicas: 2, Drain: []string{"pool-1"}},
	}, {
		name: "rollout waits until the StatefulSet controller observed the template",
		pool: fixedPool(1), sts: func() *appsv1.StatefulSet { s := statefulSet(1, oldRev); s.Generation = 2; return s }(),
		pods: []*corev1.Pod{cell(0, outdated)},
		want: summary{Target: 1, Goal: 1, Replicas: 1},
	}}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			pods := make([]corev1.Pod, 0, len(tc.pods))
			for _, p := range tc.pods {
				if p != nil {
					pods = append(pods, *p)
				}
			}
			got := summarize(planPool(tc.pool, tc.sts, indexCells("pool", pods), now))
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
		{"scales to zero without minIdle", autoscaled(0, 10, 0), 0, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := targetSize(tc.spec, tc.leased); got != tc.want {
				t.Errorf("targetSize = %d, want %d", got, tc.want)
			}
		})
	}
}
