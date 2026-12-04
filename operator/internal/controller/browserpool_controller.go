package controller

import (
	"context"
	"fmt"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// fieldOwner is the server-side apply manager for the pool's children.
const fieldOwner = client.FieldOwner(chromecellv1alpha1.ManagedBy)

// BrowserPoolReconciler applies the plan from planPool. All decisions live in
// planPool and poolStatus; this type only reads state and performs writes.
type BrowserPoolReconciler struct {
	client.Client
	// APIReader reads past the cache. It confirms trailing cells are drained
	// before the StatefulSet shrinks, because a stale cache could otherwise
	// hide a lease taken after the operator cleared draining.
	APIReader client.Reader
	Recorder  events.EventRecorder
}

// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools,verbs=get;list;watch
// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools/status,verbs=get;patch
// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools/finalizers,verbs=update
// +kubebuilder:rbac:groups=apps,namespace=chrome-cell,resources=statefulsets,verbs=get;list;watch;create;patch
// +kubebuilder:rbac:groups="",namespace=chrome-cell,resources=services,verbs=get;list;watch;create;patch
// +kubebuilder:rbac:groups="",namespace=chrome-cell,resources=pods,verbs=get;list;watch;patch;delete
// +kubebuilder:rbac:groups=events.k8s.io,namespace=chrome-cell,resources=events,verbs=create;patch

// Reconcile converges one pool: it observes the StatefulSet and cell pods,
// plans, applies the children, performs the plan's pod writes, then reports
// status.
func (r *BrowserPoolReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var pool chromecellv1alpha1.BrowserPool
	if err := r.Get(ctx, req.NamespacedName, &pool); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	if !pool.DeletionTimestamp.IsZero() {
		// Owner references garbage-collect the children.
		return ctrl.Result{}, nil
	}

	sts := &appsv1.StatefulSet{}
	if err := r.Get(ctx, req.NamespacedName, sts); apierrors.IsNotFound(err) {
		sts = nil
	} else if err != nil {
		return ctrl.Result{}, fmt.Errorf("get statefulset: %w", err)
	}
	var pods corev1.PodList
	if err := r.List(ctx, &pods, client.InNamespace(pool.Namespace), client.MatchingLabels(selectorLabels(pool.Name))); err != nil {
		return ctrl.Result{}, fmt.Errorf("list cells: %w", err)
	}
	cells := indexCells(pool.Name, pods.Items)
	plan := planPool(&pool, sts, cells, time.Now())

	if err := r.applyChildren(ctx, &pool, sts, plan.Replicas); err != nil {
		return ctrl.Result{}, err
	}
	if err := r.applyPodWrites(ctx, &pool, &plan); err != nil {
		return ctrl.Result{}, err
	}
	if err := r.updateStatus(ctx, &pool, poolStatus(&pool, &plan)); err != nil {
		return ctrl.Result{}, err
	}
	return ctrl.Result{RequeueAfter: plan.RequeueAfter}, nil
}

func (r *BrowserPoolReconciler) applyChildren(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, sts *appsv1.StatefulSet, replicas int32,
) error {
	if err := r.Apply(ctx, desiredService(pool), fieldOwner, client.ForceOwnership); err != nil {
		return fmt.Errorf("apply service: %w", err)
	}

	current := int32(0)
	if sts != nil {
		current = ptr.Deref(sts.Spec.Replicas, 1)
	}
	if replicas < current {
		var err error
		if replicas, err = r.confirmRemovable(ctx, pool, replicas, current); err != nil {
			return err
		}
	}
	desired, err := desiredStatefulSet(pool, replicas)
	if err != nil {
		return err
	}
	if err := r.Apply(ctx, desired, fieldOwner, client.ForceOwnership); err != nil {
		return fmt.Errorf("apply statefulset: %w", err)
	}

	switch {
	case replicas > current:
		r.Recorder.Eventf(pool, nil, corev1.EventTypeNormal, "ScaledUp", "Scale",
			"Scaled from %d to %d cells", current, replicas)
	case replicas < current:
		r.Recorder.Eventf(pool, nil, corev1.EventTypeNormal, "ScaledDown", "Scale",
			"Scaled from %d to %d cells", current, replicas)
	}
	return nil
}

// confirmRemovable re-reads the trailing cells from the API server and returns
// the smallest size down to want that removes only removable cells. Only the
// operator clears draining and it reconciles a pool serially, so a cell found
// drained here cannot be leased before the StatefulSet drops it.
func (r *BrowserPoolReconciler) confirmRemovable(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, want, current int32,
) (int32, error) {
	for ordinal := current - 1; ordinal >= want; ordinal-- {
		pod := &corev1.Pod{}
		key := types.NamespacedName{Namespace: pool.Namespace, Name: cellName(pool.Name, ordinal)}
		if err := r.APIReader.Get(ctx, key, pod); apierrors.IsNotFound(err) {
			continue
		} else if err != nil {
			return current, fmt.Errorf("get cell %s: %w", key.Name, err)
		}
		if !isRemovable(pod) {
			return ordinal + 1, nil
		}
	}
	return want, nil
}

func (r *BrowserPoolReconciler) applyPodWrites(ctx context.Context, pool *chromecellv1alpha1.BrowserPool, p *poolPlan) error {
	for _, pod := range p.Drain {
		ok, err := r.setDraining(ctx, pod, true)
		if err != nil {
			return err
		}
		if !ok {
			// A lower cell is only worth draining once the ones above it are.
			break
		}
		r.Recorder.Eventf(pool, pod, corev1.EventTypeNormal, "DrainingCell", "Drain",
			"Draining cell %s to shrink the pool to %d cells", pod.Name, p.Goal)
	}

	for _, pod := range p.Undrain {
		ok, err := r.setDraining(ctx, pod, false)
		if err != nil {
			return err
		}
		if ok {
			r.Recorder.Eventf(pool, pod, corev1.EventTypeNormal, "UndrainedCell", "Undrain",
				"Cell %s is needed again", pod.Name)
		}
	}

	if pod := p.Rollout.Drain; pod != nil {
		ok, err := r.setDraining(ctx, pod, true)
		if err != nil {
			return err
		}
		if ok {
			r.Recorder.Eventf(pool, pod, corev1.EventTypeNormal, "DrainingCell", "Drain",
				"Draining outdated cell %s to replace it", pod.Name)
		}
	}

	if pod := p.Rollout.Delete; pod != nil {
		ok, err := r.deleteCell(ctx, pod)
		if err != nil {
			return err
		}
		if ok {
			r.Recorder.Eventf(pool, pod, corev1.EventTypeNormal, "ReplacingCell", "Delete",
				"Deleted outdated cell %s; the StatefulSet recreates it at revision %s", pod.Name, p.Rollout.Revision)
		}
	}
	return nil
}

// setDraining sets or clears the draining annotation with a JSON merge patch
// that carries the observed resourceVersion. It reports false when the pod
// changed since it was observed (for example the gateway leased it) or is gone;
// the resulting pod event triggers a fresh reconcile that re-decides.
func (r *BrowserPoolReconciler) setDraining(ctx context.Context, pod *corev1.Pod, draining bool) (bool, error) {
	patched := pod.DeepCopy()
	if draining {
		if patched.Annotations == nil {
			patched.Annotations = map[string]string{}
		}
		patched.Annotations[chromecellv1alpha1.AnnotationDraining] = chromecellv1alpha1.DrainingTrue
	} else {
		delete(patched.Annotations, chromecellv1alpha1.AnnotationDraining)
	}
	err := r.Patch(ctx, patched, client.MergeFromWithOptions(pod, client.MergeFromWithOptimisticLock{}))
	if apierrors.IsConflict(err) || apierrors.IsNotFound(err) {
		logf.FromContext(ctx).V(1).Info("Lost race on cell, re-deciding", "pod", pod.Name, "draining", draining)
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("patch cell %s: %w", pod.Name, err)
	}
	return true, nil
}

// deleteCell deletes a drained cell only if it is unchanged since observed, so
// a stale cache can never delete a cell that was undrained and leased since.
func (r *BrowserPoolReconciler) deleteCell(ctx context.Context, pod *corev1.Pod) (bool, error) {
	err := r.Delete(ctx, pod, client.Preconditions{UID: &pod.UID, ResourceVersion: &pod.ResourceVersion})
	if apierrors.IsConflict(err) || apierrors.IsNotFound(err) {
		logf.FromContext(ctx).V(1).Info("Lost race on cell, re-deciding", "pod", pod.Name)
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("delete cell %s: %w", pod.Name, err)
	}
	return true, nil
}

func (r *BrowserPoolReconciler) updateStatus(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, status chromecellv1alpha1.BrowserPoolStatus,
) error {
	if equality.Semantic.DeepEqual(pool.Status, status) {
		return nil
	}
	wasBlocked := meta.IsStatusConditionTrue(pool.Status.Conditions, chromecellv1alpha1.ConditionScaleDownBlocked)
	if blocked := meta.FindStatusCondition(status.Conditions, chromecellv1alpha1.ConditionScaleDownBlocked); !wasBlocked &&
		blocked != nil && blocked.Status == metav1.ConditionTrue {
		r.Recorder.Eventf(pool, nil, corev1.EventTypeNormal, "ScaleDownBlocked", "Scale", "%s", blocked.Message)
	}

	original := pool.DeepCopy()
	pool.Status = status
	err := r.Status().Patch(ctx, pool, client.MergeFromWithOptions(original, client.MergeFromWithOptimisticLock{}))
	if apierrors.IsConflict(err) {
		// The pool changed since it was read; its own event reconciles again.
		return nil
	}
	if err != nil {
		return fmt.Errorf("patch status: %w", err)
	}
	return nil
}

// SetupWithManager watches pools, their children and their cell pods. Pod
// events map to the pool named by the instance label, so a lease taken or
// released reconciles the pool at once.
func (r *BrowserPoolReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return ctrl.NewControllerManagedBy(mgr).
		For(&chromecellv1alpha1.BrowserPool{}).
		Owns(&appsv1.StatefulSet{}).
		Owns(&corev1.Service{}).
		Watches(&corev1.Pod{},
			handler.EnqueueRequestsFromMapFunc(poolForCell),
			builder.WithPredicates(predicate.Funcs{UpdateFunc: cellChanged})).
		Named("browserpool").
		Complete(r)
}

func poolForCell(_ context.Context, obj client.Object) []reconcile.Request {
	l := obj.GetLabels()
	pool := l[chromecellv1alpha1.LabelInstance]
	if pool == "" || l[chromecellv1alpha1.LabelName] != chromecellv1alpha1.CellAppName ||
		l[chromecellv1alpha1.LabelManagedBy] != chromecellv1alpha1.ManagedBy {
		return nil
	}
	return []reconcile.Request{{NamespacedName: types.NamespacedName{Namespace: obj.GetNamespace(), Name: pool}}}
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
		isDraining(oldPod) != isDraining(newPod) ||
		isReady(oldPod) != isReady(newPod) ||
		isTerminating(oldPod) != isTerminating(newPod) ||
		oldPod.Labels[appsv1.ControllerRevisionHashLabelKey] != newPod.Labels[appsv1.ControllerRevisionHashLabelKey]
}
