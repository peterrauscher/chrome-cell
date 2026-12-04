package controller

import (
	"fmt"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// cellProblem is why a cell could not be created. It overrides the Ready
// condition until the cause goes away.
type cellProblem struct {
	Reason, Message string
}

// poolStatus derives the pool's status from this reconcile's observations,
// plan and the first cell problem met while creating cells (nil if none).
func poolStatus(
	pool *chromecellv1alpha1.BrowserPool, p *poolPlan, problem *cellProblem,
) chromecellv1alpha1.BrowserPoolStatus {
	n := p.Counts
	status := chromecellv1alpha1.BrowserPoolStatus{
		DesiredReplicas: p.Desired,
		Replicas:        n.replicas,
		ReadyReplicas:   n.ready,
		IdleReplicas:    n.idle,
		LeasedReplicas:  n.leased,
		Selector:        labels.SelectorFromSet(selectorLabels(pool.Name)).String(),
		ScaleDown:       p.ScaleDown,
	}
	// Carry over the previous conditions this operator owns, so unchanged ones
	// keep their transition time.
	for _, c := range pool.Status.Conditions {
		if c.Type == chromecellv1alpha1.ConditionReady || c.Type == chromecellv1alpha1.ConditionUpToDate {
			status.Conditions = append(status.Conditions, c)
		}
	}
	set := func(conditionType string, s metav1.ConditionStatus, reason, message string) {
		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type:               conditionType,
			Status:             s,
			Reason:             reason,
			Message:            message,
			ObservedGeneration: pool.Generation,
		})
	}

	ready := fmt.Sprintf("%d/%d cells ready", n.ready, p.Desired)
	switch {
	case problem != nil:
		set(chromecellv1alpha1.ConditionReady, metav1.ConditionFalse, problem.Reason, problem.Message)
	case n.ready >= p.Desired:
		set(chromecellv1alpha1.ConditionReady, metav1.ConditionTrue, chromecellv1alpha1.ReasonCellsReady, ready)
	default:
		set(chromecellv1alpha1.ConditionReady, metav1.ConditionFalse, chromecellv1alpha1.ReasonCellsNotReady, ready)
	}

	r := &p.Rollout
	switch {
	case r.Outdated == 0:
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionTrue, chromecellv1alpha1.ReasonAllCellsUpdated,
			"Every cell runs the current template")
	case r.Replacing != "":
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionFalse, chromecellv1alpha1.ReasonRolloutInProgress,
			fmt.Sprintf("%d cells outdated; replacing %s", r.Outdated, r.Replacing))
	case r.WaitingFor != "":
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionFalse, chromecellv1alpha1.ReasonRolloutInProgress,
			fmt.Sprintf("%d cells outdated; waiting for cell %s before replacing the next", r.Outdated, r.WaitingFor))
	default:
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionFalse, chromecellv1alpha1.ReasonOutdatedCellsLeased,
			fmt.Sprintf("%d outdated cells are leased (e.g. %s); each is replaced when its session ends", r.Outdated, r.Leased))
	}
	return status
}
