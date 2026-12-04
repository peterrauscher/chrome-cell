package controller

import (
	"context"
	"fmt"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// BrowserPoolReconciler reconciles a BrowserPool object.
type BrowserPoolReconciler struct {
	client.Client
	Scheme *runtime.Scheme
}

// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools,verbs=get;list;watch;create;update;patch;delete
// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools/finalizers,verbs=update
// +kubebuilder:rbac:groups=apps,namespace=chrome-cell,resources=statefulsets,verbs=get;list;watch;create;update;patch;delete
// +kubebuilder:rbac:groups="",namespace=chrome-cell,resources=services,verbs=get;list;watch;create;update;patch;delete

// Reconcile makes the cluster match the BrowserPool spec.
//
// It is level-triggered: every event enqueues this object, and this function
// reads the current state and converges. It may run many times for one change;
// it must be idempotent.
func (r *BrowserPoolReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	log := logf.FromContext(ctx)

	var pool chromecellv1alpha1.BrowserPool
	if err := r.Get(ctx, req.NamespacedName, &pool); err != nil {
		// The object was deleted between the event and this reconcile.
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}

	if !pool.DeletionTimestamp.IsZero() {
		// Owner references garbage-collect the children. No finalizer is needed.
		return ctrl.Result{}, nil
	}

	if _, err := r.reconcileService(ctx, &pool); err != nil {
		return ctrl.Result{}, err
	}

	sts, err := r.reconcileStatefulSet(ctx, &pool)
	if err != nil {
		return ctrl.Result{}, err
	}

	if err := r.updateStatus(ctx, &pool, sts); err != nil {
		return ctrl.Result{}, err
	}

	log.V(1).Info("reconciled pool",
		"replicas", pool.Spec.Replicas,
		"readyReplicas", sts.Status.ReadyReplicas,
	)
	return ctrl.Result{}, nil
}

func (r *BrowserPoolReconciler) reconcileService(ctx context.Context, pool *chromecellv1alpha1.BrowserPool) (*corev1.Service, error) {
	svc := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{Name: pool.Name, Namespace: pool.Namespace},
	}
	desired := desiredHeadlessService(pool)

	if _, err := controllerutil.CreateOrUpdate(ctx, r.Client, svc, func() error {
		if err := controllerutil.SetControllerReference(pool, svc, r.Scheme); err != nil {
			return err
		}
		// Set only the fields we own. The API server fills in the rest.
		svc.Spec.Type = corev1.ServiceTypeClusterIP
		svc.Spec.ClusterIP = corev1.ClusterIPNone
		svc.Spec.PublishNotReadyAddresses = desired.Spec.PublishNotReadyAddresses
		svc.Spec.Selector = desired.Spec.Selector
		svc.Spec.Ports = desired.Spec.Ports
		return nil
	}); err != nil {
		return nil, fmt.Errorf("reconcile headless service: %w", err)
	}
	return svc, nil
}

func (r *BrowserPoolReconciler) reconcileStatefulSet(ctx context.Context, pool *chromecellv1alpha1.BrowserPool) (*appsv1.StatefulSet, error) {
	sts := &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Name: pool.Name, Namespace: pool.Namespace},
	}
	desired := desiredStatefulSet(pool)

	if _, err := controllerutil.CreateOrUpdate(ctx, r.Client, sts, func() error {
		if err := controllerutil.SetControllerReference(pool, sts, r.Scheme); err != nil {
			return err
		}

		if sts.CreationTimestamp.IsZero() {
			// Immutable fields are set once, at creation.
			sts.Spec.ServiceName = desired.Spec.ServiceName
			sts.Spec.Selector = desired.Spec.Selector
			sts.Spec.PodManagementPolicy = desired.Spec.PodManagementPolicy
			sts.Spec.Template = desired.Spec.Template
		} else {
			// The API server defaults many pod fields. On update, touch only
			// the fields we own so we do not fight those defaults every loop.
			sts.Spec.Template.Labels = desired.Spec.Template.Labels
			if len(sts.Spec.Template.Spec.Containers) == 0 {
				sts.Spec.Template.Spec.Containers = desired.Spec.Template.Spec.Containers
			} else {
				sts.Spec.Template.Spec.Containers[0].Image = pool.Spec.Cell.Image
			}
		}

		sts.Spec.Replicas = ptr.To(pool.Spec.Replicas)
		return nil
	}); err != nil {
		return nil, fmt.Errorf("reconcile statefulset: %w", err)
	}
	return sts, nil
}

func (r *BrowserPoolReconciler) updateStatus(ctx context.Context, pool *chromecellv1alpha1.BrowserPool, sts *appsv1.StatefulSet) error {
	original := pool.DeepCopy()

	pool.Status.ReadyReplicas = sts.Status.ReadyReplicas
	pool.Status.Selector = labels.SelectorFromSet(cellSelectorLabels(pool)).String()

	condition := metav1.Condition{
		Type:               "Ready",
		ObservedGeneration: pool.Generation,
	}
	switch {
	case pool.Spec.Replicas == 0:
		condition.Status = metav1.ConditionTrue
		condition.Reason = "NoCellsRequested"
		condition.Message = "pool scaled to zero"
	case sts.Status.ReadyReplicas == pool.Spec.Replicas:
		condition.Status = metav1.ConditionTrue
		condition.Reason = "AllCellsReady"
		condition.Message = fmt.Sprintf("%d/%d cells ready", sts.Status.ReadyReplicas, pool.Spec.Replicas)
	default:
		condition.Status = metav1.ConditionFalse
		condition.Reason = "CellsNotReady"
		condition.Message = fmt.Sprintf("%d/%d cells ready", sts.Status.ReadyReplicas, pool.Spec.Replicas)
	}
	meta.SetStatusCondition(&pool.Status.Conditions, condition)

	if equality.Semantic.DeepEqual(original.Status, pool.Status) {
		return nil
	}
	if err := r.Status().Patch(ctx, pool, client.MergeFrom(original)); err != nil {
		return fmt.Errorf("update status: %w", err)
	}
	return nil
}

// SetupWithManager tells the manager which objects to watch. For our own CR
// every change enqueues it. Owns() maps child changes back to the parent, so
// deleting a Service or StatefulSet triggers a repair.
func (r *BrowserPoolReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return ctrl.NewControllerManagedBy(mgr).
		For(&chromecellv1alpha1.BrowserPool{}).
		Owns(&appsv1.StatefulSet{}).
		Owns(&corev1.Service{}).
		Named("browserpool").
		Complete(r)
}
