package controller

import (
	"fmt"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// poolStatus derives the pool's status from this reconcile's observations and plan.
func poolStatus(pool *chromecellv1alpha1.BrowserPool, p *poolPlan) chromecellv1alpha1.BrowserPoolStatus {
	n := p.Counts
	status := chromecellv1alpha1.BrowserPoolStatus{
		DesiredReplicas: p.Target,
		Replicas:        n.replicas,
		ReadyReplicas:   n.ready,
		IdleReplicas:    n.idle,
		LeasedReplicas:  n.leased,
		Selector:        labels.SelectorFromSet(selectorLabels(pool.Name)).String(),
		ScaleDown:       p.ScaleDown,
		Conditions:      append([]metav1.Condition(nil), pool.Status.Conditions...),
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

	ready := fmt.Sprintf("%d/%d cells ready", n.ready, p.Target)
	if n.ready >= p.Target {
		set(chromecellv1alpha1.ConditionReady, metav1.ConditionTrue, chromecellv1alpha1.ReasonCellsReady, ready)
	} else {
		set(chromecellv1alpha1.ConditionReady, metav1.ConditionFalse, chromecellv1alpha1.ReasonCellsNotReady, ready)
	}

	if p.BlockedBy != "" {
		set(chromecellv1alpha1.ConditionScaleDownBlocked, metav1.ConditionTrue, chromecellv1alpha1.ReasonCellLeased,
			fmt.Sprintf("Cell %s is leased; the pool shrinks to %d cells after its session ends", p.BlockedBy, p.Goal))
	} else {
		set(chromecellv1alpha1.ConditionScaleDownBlocked, metav1.ConditionFalse, chromecellv1alpha1.ReasonNotBlocked, "")
	}

	r := &p.Rollout
	switch {
	case !r.Known:
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionUnknown, chromecellv1alpha1.ReasonRevisionUnknown,
			"Waiting for the StatefulSet controller to observe the current template")
	case r.Outdated == 0:
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionTrue, chromecellv1alpha1.ReasonAllCellsUpdated,
			"Every cell runs revision "+r.Revision)
	case r.Delete != nil:
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionFalse, chromecellv1alpha1.ReasonRolloutInProgress,
			fmt.Sprintf("%d cells outdated; replacing %s", r.Outdated, r.Delete.Name))
	case r.Drain != nil:
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionFalse, chromecellv1alpha1.ReasonRolloutInProgress,
			fmt.Sprintf("%d cells outdated; draining %s", r.Outdated, r.Drain.Name))
	case r.WaitingFor != "":
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionFalse, chromecellv1alpha1.ReasonRolloutInProgress,
			fmt.Sprintf("%d cells outdated; waiting for cell %s to be ready", r.Outdated, r.WaitingFor))
	default:
		set(chromecellv1alpha1.ConditionUpToDate, metav1.ConditionFalse, chromecellv1alpha1.ReasonOutdatedCellsLeased,
			fmt.Sprintf("%d outdated cells are leased (e.g. %s); each is replaced after its session ends", r.Outdated, r.Leased))
	}
	return status
}
