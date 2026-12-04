package controller

import (
	"context"
	"fmt"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/client-go/tools/events"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

const (
	// fieldOwner is the server-side apply manager for the pool's Service.
	fieldOwner = client.FieldOwner(chromecellv1alpha1.ManagedBy)
	// raceRetry re-plans a pool soon after one of its writes lost a race. The
	// event that caused the loss may be filtered out or may already be in the
	// cache, so the retry is explicit.
	raceRetry = time.Second
)

// BrowserPoolReconciler performs the plan from planPool. All decisions live in
// planPool and poolStatus; this type only reads state and performs writes.
type BrowserPoolReconciler struct {
	client.Client
	Recorder events.EventRecorder
}

// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools,verbs=get;list;watch
// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools/status,verbs=get;patch
// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools/finalizers,verbs=update
// +kubebuilder:rbac:groups="",namespace=chrome-cell,resources=services,verbs=get;list;watch;create;patch
// +kubebuilder:rbac:groups="",namespace=chrome-cell,resources=pods,verbs=get;list;watch;create;delete
// +kubebuilder:rbac:groups="",namespace=chrome-cell,resources=persistentvolumeclaims,verbs=create
// +kubebuilder:rbac:groups=events.k8s.io,namespace=chrome-cell,resources=events,verbs=create;patch

// Reconcile converges one pool: it observes the cell pods, plans, applies the
// Service, creates and conditionally deletes cells, then reports status.
func (r *BrowserPoolReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var pool chromecellv1alpha1.BrowserPool
	if err := r.Get(ctx, req.NamespacedName, &pool); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	if !pool.DeletionTimestamp.IsZero() {
		// Owner references garbage-collect the Service and the cells.
		return ctrl.Result{}, nil
	}

	template, hash, err := cellTemplate(&pool)
	if err != nil {
		return ctrl.Result{}, err
	}
	var pods corev1.PodList
	if err := r.List(ctx, &pods, client.InNamespace(pool.Namespace), client.MatchingLabels(selectorLabels(pool.Name))); err != nil {
		return ctrl.Result{}, fmt.Errorf("list cells: %w", err)
	}
	plan := planPool(&pool, indexCells(pool.Name, pods.Items), hash, time.Now())

	if err := r.Apply(ctx, desiredService(&pool), fieldOwner, client.ForceOwnership); err != nil {
		return ctrl.Result{}, fmt.Errorf("apply service: %w", err)
	}

	lostRace := false
	for _, ordinal := range plan.Create {
		created, err := r.createCell(ctx, &pool, &template, hash, ordinal)
		if err != nil {
			return ctrl.Result{}, err
		}
		lostRace = lostRace || !created
	}
	for _, d := range plan.Delete {
		deleted, err := r.deleteCell(ctx, d.Pod)
		if err != nil {
			return ctrl.Result{}, err
		}
		if deleted {
			r.recordDeletion(&pool, d)
		}
		lostRace = lostRace || !deleted
	}

	previousDesired := pool.Status.DesiredReplicas
	patched, err := r.updateStatus(ctx, &pool, poolStatus(&pool, &plan))
	if err != nil {
		return ctrl.Result{}, err
	}
	if patched {
		r.recordScale(&pool, previousDesired, plan.Desired)
	} else {
		lostRace = true
	}

	result := ctrl.Result{RequeueAfter: plan.RequeueAfter}
	if lostRace && (result.RequeueAfter == 0 || result.RequeueAfter > raceRetry) {
		result.RequeueAfter = raceRetry
	}
	return result, nil
}

// createCell creates the cell's profile claim if the pool has profiles, then
// the pod. It reports false when the pod already exists, which means the cache
// was stale; the retry re-plans from fresh state.
func (r *BrowserPoolReconciler) createCell(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, template *corev1.PodSpec, hash string, ordinal int32,
) (bool, error) {
	pod := cellPod(pool, template, hash, ordinal)
	if pool.Spec.Cell.Profile != nil {
		// Create if absent: an existing claim is this cell's profile and is
		// reused as it is.
		err := r.Create(ctx, profileClaim(pool, pod.Name))
		if err != nil && !apierrors.IsAlreadyExists(err) {
			return false, fmt.Errorf("create profile claim for %s: %w", pod.Name, err)
		}
	}
	err := r.Create(ctx, pod)
	if apierrors.IsAlreadyExists(err) {
		logf.FromContext(ctx).V(1).Info("Cell already exists, re-planning", "pod", pod.Name)
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("create cell %s: %w", pod.Name, err)
	}
	return true, nil
}

// deleteCell deletes a pod only if it is exactly the object the plan saw
// without a lease. A lease written since changes the resourceVersion, so the
// delete fails and the cell survives: this precondition is the operator's
// compare-and-swap against the gateway. It reports false on a lost race.
func (r *BrowserPoolReconciler) deleteCell(ctx context.Context, pod *corev1.Pod) (bool, error) {
	err := r.Delete(ctx, pod, client.Preconditions{UID: &pod.UID, ResourceVersion: &pod.ResourceVersion})
	if apierrors.IsConflict(err) || apierrors.IsNotFound(err) {
		logf.FromContext(ctx).V(1).Info("Cell changed since observed, re-planning", "pod", pod.Name)
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("delete cell %s: %w", pod.Name, err)
	}
	return true, nil
}

// updateStatus patches status when it changed. It reports false when the
// pool changed since it was read.
func (r *BrowserPoolReconciler) updateStatus(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, status chromecellv1alpha1.BrowserPoolStatus,
) (bool, error) {
	if equality.Semantic.DeepEqual(pool.Status, status) {
		return true, nil
	}
	original := pool.DeepCopy()
	pool.Status = status
	err := r.Status().Patch(ctx, pool, client.MergeFromWithOptions(original, client.MergeFromWithOptimisticLock{}))
	if apierrors.IsConflict(err) {
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("patch status: %w", err)
	}
	return true, nil
}

func (r *BrowserPoolReconciler) recordDeletion(pool *chromecellv1alpha1.BrowserPool, d deletion) {
	switch d.Reason {
	case deleteFinished:
		r.Recorder.Eventf(pool, d.Pod, corev1.EventTypeNormal, "RecreatingCell", "Delete",
			"Deleted cell %s in phase %s; it is recreated", d.Pod.Name, d.Pod.Status.Phase)
	case deleteScaleDown:
		r.Recorder.Eventf(pool, d.Pod, corev1.EventTypeNormal, "RemovedCell", "Delete",
			"Deleted unleased cell %s to shrink the pool", d.Pod.Name)
	case deleteRollout:
		r.Recorder.Eventf(pool, d.Pod, corev1.EventTypeNormal, "ReplacingCell", "Delete",
			"Deleted outdated cell %s; it is recreated from the current template", d.Pod.Name)
	}
}

func (r *BrowserPoolReconciler) recordScale(pool *chromecellv1alpha1.BrowserPool, from, to int32) {
	switch {
	case to > from:
		r.Recorder.Eventf(pool, nil, corev1.EventTypeNormal, "ScaledUp", "Scale",
			"Desired cells raised from %d to %d", from, to)
	case to < from:
		r.Recorder.Eventf(pool, nil, corev1.EventTypeNormal, "ScaledDown", "Scale",
			"Desired cells lowered from %d to %d", from, to)
	}
}

// SetupWithManager watches pools, their Service and their cells. A cell
// change that matters to the plan reconciles its pool at once.
func (r *BrowserPoolReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return ctrl.NewControllerManagedBy(mgr).
		For(&chromecellv1alpha1.BrowserPool{}).
		Owns(&corev1.Service{}).
		Owns(&corev1.Pod{}, builder.WithPredicates(predicate.Funcs{UpdateFunc: cellChanged})).
		Named("browserpool").
		Complete(r)
}

// cellChanged drops pod updates the plan cannot see, chiefly the gateway's
// lease renewals, which rewrite the lease annotation but not its presence.
func cellChanged(e event.UpdateEvent) bool {
	oldPod, okOld := e.ObjectOld.(*corev1.Pod)
	newPod, okNew := e.ObjectNew.(*corev1.Pod)
	if !okOld || !okNew {
		return true
	}
	return isLeased(oldPod) != isLeased(newPod) ||
		isReady(oldPod) != isReady(newPod) ||
		isIdle(oldPod) != isIdle(newPod) ||
		isTerminating(oldPod) != isTerminating(newPod) ||
		isFinished(oldPod) != isFinished(newPod)
}
