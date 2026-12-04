package controller

import (
	"context"
	"errors"
	"fmt"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/types"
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
	// blockedRetry re-checks a cell blocked by something the operator does not
	// watch: a foreign pod holding its name, or a profile claim being deleted.
	blockedRetry = 30 * time.Second
)

// BrowserPoolReconciler performs the plan from planPool. All decisions live in
// planPool and poolStatus; this type only reads state and performs writes.
type BrowserPoolReconciler struct {
	client.Client
	// APIReader reads objects the cache does not hold: profile claims, and a
	// pod that holds a cell's name without being one of the pool's cells.
	APIReader client.Reader
	Recorder  events.EventRecorder
}

// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools,verbs=get;list;watch
// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools/status,verbs=get;patch
// +kubebuilder:rbac:groups=chrome-cell.peterrauscher.dev,namespace=chrome-cell,resources=browserpools/finalizers,verbs=update
// +kubebuilder:rbac:groups="",namespace=chrome-cell,resources=services,verbs=get;list;watch;create;patch
// +kubebuilder:rbac:groups="",namespace=chrome-cell,resources=pods,verbs=get;list;watch;create;delete
// +kubebuilder:rbac:groups="",namespace=chrome-cell,resources=persistentvolumeclaims,verbs=get;create
// +kubebuilder:rbac:groups=events.k8s.io,namespace=chrome-cell,resources=events,verbs=create;patch

// Reconcile converges one pool: it observes the cells, plans, applies the
// Service, creates missing cells, records status, then issues the deletes.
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
	plan, err := r.plan(ctx, r.Client, &pool, hash)
	if err != nil {
		return ctrl.Result{}, err
	}
	if len(plan.Create) > 0 {
		// A cell created moments ago may be missing from the cache. Deletes
		// are conditional and safe on a stale view, but a create at another
		// ordinal is not, so plan creates from an authoritative list.
		if plan, err = r.plan(ctx, r.APIReader, &pool, hash); err != nil {
			return ctrl.Result{}, err
		}
	}

	if err := r.Apply(ctx, desiredService(&pool), fieldOwner, client.ForceOwnership); err != nil {
		return ctrl.Result{}, fmt.Errorf("apply service: %w", err)
	}

	problem, lostRace, createErr, err := r.createCells(ctx, &pool, &template, hash, &plan)
	if err != nil {
		return ctrl.Result{}, err
	}

	// Status goes first, under an optimistic lock, and is written whenever a
	// delete follows. A plan made from a stale cached pool (an old desired
	// size or scale-down window) or by a second leader then conflicts here,
	// and its deletes are skipped.
	previousDesired := pool.Status.DesiredReplicas
	previousReady := meta.FindStatusCondition(pool.Status.Conditions, chromecellv1alpha1.ConditionReady)
	previousReadyMessage := ""
	if previousReady != nil {
		previousReadyMessage = previousReady.Message
	}
	patched, err := r.updateStatus(ctx, &pool, poolStatus(&pool, &plan, problem), len(plan.Delete) > 0)
	if err != nil {
		return ctrl.Result{}, errors.Join(createErr, err)
	}
	if patched {
		for _, d := range plan.Delete {
			deleted, err := r.deleteCell(ctx, d.Pod)
			if err != nil {
				return ctrl.Result{}, errors.Join(createErr, err)
			}
			if deleted {
				r.recordDeletion(&pool, d)
			}
			lostRace = lostRace || !deleted
		}
		r.recordScale(&pool, previousDesired, plan.Desired)
		if problem != nil && problem.Message != previousReadyMessage {
			r.Recorder.Eventf(&pool, nil, corev1.EventTypeWarning, problem.Reason, "Create", "%s", problem.Message)
		}
	} else {
		lostRace = true
	}

	if createErr != nil {
		// Back off through the controller's rate limiter.
		return ctrl.Result{}, createErr
	}
	return requeue(&plan, lostRace, problem), nil
}

// createCells creates the planned cells and re-checks the planned profile
// claims. A cell that cannot be created does not stop the pass: the deletes
// and status still go through. The first rejected create (createErr) ends the
// creates of this pass, since the rest would most likely be rejected the same
// way. It returns the first problem met and whether a create lost a race; err
// is a failure that ends the pass.
func (r *BrowserPoolReconciler) createCells(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, template *corev1.PodSpec, hash string, p *poolPlan,
) (problem *cellProblem, lostRace bool, createErr, err error) {
	for _, ordinal := range p.Create {
		res, err := r.createCell(ctx, pool, template, hash, ordinal)
		if err != nil {
			createErr = err
			problem = &cellProblem{Reason: chromecellv1alpha1.ReasonCreateFailed, Message: err.Error()}
			break
		}
		if problem == nil {
			problem = res.problem
		}
		lostRace = lostRace || (!res.created && res.problem == nil)
	}
	for _, pod := range p.ClaimChecks {
		claimProblem, err := r.ensureProfileClaim(ctx, pool, pod.Name)
		if err != nil {
			return nil, false, nil, errors.Join(createErr, err)
		}
		if problem == nil {
			problem = claimProblem
		}
		if claimProblem != nil && claimProblem.Reason == chromecellv1alpha1.ReasonProfileClaimTerminating &&
			!plannedDelete(p, pod) {
			// The claim waits for this pod and the pod for the claim; the
			// conditional delete breaks the tie unless a lease arrived.
			p.Delete = append(p.Delete, deletion{Pod: pod, Reason: deleteClaimHolder})
		}
	}
	return problem, lostRace, createErr, nil
}

// requeue schedules the next pass: at the scale-down deadline, sooner after a
// lost race, and within blockedRetry while a cell is blocked.
func requeue(p *poolPlan, lostRace bool, problem *cellProblem) ctrl.Result {
	result := ctrl.Result{RequeueAfter: p.RequeueAfter}
	retry := time.Duration(0)
	switch {
	case lostRace:
		retry = raceRetry
	case problem != nil:
		retry = blockedRetry
	}
	if retry > 0 && (result.RequeueAfter == 0 || result.RequeueAfter > retry) {
		result.RequeueAfter = retry
	}
	return result
}

// createResult is the outcome of one cell create that returned no error.
type createResult struct {
	created bool
	// problem is set when the cell cannot be created until something the
	// operator does not control changes.
	problem *cellProblem
}

// createCell makes sure a persistent cell's profile claim exists, then
// creates the pod. A result with neither created nor problem set means the
// cache was stale; the retry re-plans from fresh state.
func (r *BrowserPoolReconciler) createCell(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, template *corev1.PodSpec, hash string, ordinal int32,
) (createResult, error) {
	pod := cellPod(pool, template, hash, ordinal)
	if pool.Spec.Cell.Profile != nil {
		problem, err := r.ensureProfileClaim(ctx, pool, pod.Name)
		if err != nil || problem != nil {
			return createResult{problem: problem}, err
		}
	}
	err := r.Create(ctx, pod)
	if apierrors.IsAlreadyExists(err) {
		return r.nameTaken(ctx, pool, pod.Name)
	}
	if err != nil {
		return createResult{}, fmt.Errorf("create cell %s: %w", pod.Name, err)
	}
	return createResult{created: true}, nil
}

// ensureProfileClaim reuses the cell's claim as it is, or creates it. A claim
// being deleted cannot be mounted: a new cell waits until it is gone and gets
// a new one, and createCells releases an unready cell already holding it.
func (r *BrowserPoolReconciler) ensureProfileClaim(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, cell string,
) (*cellProblem, error) {
	claim := profileClaim(pool, cell)
	var existing corev1.PersistentVolumeClaim
	err := r.APIReader.Get(ctx, client.ObjectKeyFromObject(claim), &existing)
	switch {
	case err == nil && existing.DeletionTimestamp != nil:
		return &cellProblem{
			Reason: chromecellv1alpha1.ReasonProfileClaimTerminating,
			Message: fmt.Sprintf("Cell %s waits for its profile claim %s to finish deleting; it then gets a new, empty one",
				cell, claim.Name),
		}, nil
	case err == nil && existing.Status.Phase == corev1.ClaimLost:
		// The claim's volume is gone. Deleting the claim would discard the
		// record of the profile, so that is left to an administrator. Once
		// they delete it, the cell holding it is released (see createCells).
		return &cellProblem{
			Reason: chromecellv1alpha1.ReasonProfileClaimLost,
			Message: fmt.Sprintf("Profile claim %s of cell %s is Lost: its volume no longer exists. "+
				"Delete the claim to start the cell over with a new, empty profile: the operator then deletes "+
				"the unready cell holding it and creates both again", claim.Name, cell),
		}, nil
	case err == nil:
		return nil, nil
	case !apierrors.IsNotFound(err):
		return nil, fmt.Errorf("get profile claim %s: %w", claim.Name, err)
	}
	if err := r.Create(ctx, claim); err != nil && !apierrors.IsAlreadyExists(err) {
		return nil, fmt.Errorf("create profile claim %s: %w", claim.Name, err)
	}
	return nil, nil
}

// nameTaken explains a create that found the name taken. The pod is this
// pool's cell missing from a stale cache (re-plan), this pool's pod without
// the labels that make it a cell, or a pod the pool does not own. The cache
// never shows the last two.
func (r *BrowserPoolReconciler) nameTaken(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, name string,
) (createResult, error) {
	var pod corev1.Pod
	err := r.APIReader.Get(ctx, types.NamespacedName{Namespace: pool.Namespace, Name: name}, &pod)
	if apierrors.IsNotFound(err) {
		logf.FromContext(ctx).V(1).Info("Cell changed since observed, re-planning", "pod", name)
		return createResult{}, nil
	}
	if err != nil {
		return createResult{}, fmt.Errorf("get pod %s: %w", name, err)
	}
	owned := metav1.IsControlledBy(&pod, pool)
	if owned && hasLabels(pod.Labels, cellLabels(pool.Name)) {
		logf.FromContext(ctx).V(1).Info("Cell changed since observed, re-planning", "pod", name)
		return createResult{}, nil
	}
	message := fmt.Sprintf("Pod %s holds the name of a cell of this pool but is not one of its cells; "+
		"delete it so the cell can be created", name)
	if owned {
		message = fmt.Sprintf("Pod %s belongs to this pool but lost its cell labels (%s); "+
			"restore them or delete the pod so the cell can be recreated",
			name, labels.SelectorFromSet(cellLabels(pool.Name)))
	}
	return createResult{problem: &cellProblem{Reason: chromecellv1alpha1.ReasonCellNameTaken, Message: message}}, nil
}

func hasLabels(have, want map[string]string) bool {
	for k, v := range want {
		if have[k] != v {
			return false
		}
	}
	return true
}

// plannedDelete reports whether the plan already deletes pod (the same
// observed object, so the same preconditions).
func plannedDelete(p *poolPlan, pod *corev1.Pod) bool {
	for _, d := range p.Delete {
		if d.Pod == pod {
			return true
		}
	}
	return false
}

// plan lists the pool's cells through reader and plans this pass.
func (r *BrowserPoolReconciler) plan(
	ctx context.Context, reader client.Reader, pool *chromecellv1alpha1.BrowserPool, hash string,
) (poolPlan, error) {
	var pods corev1.PodList
	if err := reader.List(ctx, &pods, client.InNamespace(pool.Namespace),
		client.MatchingLabels(selectorLabels(pool.Name))); err != nil {
		return poolPlan{}, fmt.Errorf("list cells: %w", err)
	}
	return planPool(pool, indexCells(pool.Name, pods.Items), hash, time.Now()), nil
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

// updateStatus patches status under an optimistic lock when it changed, or
// always when fence is set: an unchanged status then still proves the pool
// was read at its latest version. It reports false when the pool changed
// since it was read.
func (r *BrowserPoolReconciler) updateStatus(
	ctx context.Context, pool *chromecellv1alpha1.BrowserPool, status chromecellv1alpha1.BrowserPoolStatus, fence bool,
) (bool, error) {
	if !fence && equality.Semantic.DeepEqual(pool.Status, status) {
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
	case deleteClaimHolder:
		r.Recorder.Eventf(pool, d.Pod, corev1.EventTypeNormal, "RecreatingCell", "Delete",
			"Deleted unready cell %s so its profile claim can finish deleting; both are recreated", d.Pod.Name)
	}
}

// recordScale reports a change of a fixed pool's size, which follows a user's
// edit. An autoscaled pool resizes with every lease; status carries that.
func (r *BrowserPoolReconciler) recordScale(pool *chromecellv1alpha1.BrowserPool, from, to int32) {
	if pool.Spec.Autoscaling != nil {
		return
	}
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
