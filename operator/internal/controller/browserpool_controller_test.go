package controller

import (
	"context"
	"strings"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// envtest runs an API server only: no scheduler, kubelet or garbage
// collector. Unscheduled pods are deleted at once, and tests set pod status
// themselves. Each test works in its own namespace.
var _ = Describe("BrowserPool controller", func() {
	var (
		ctx context.Context
		ns  string
		r   *BrowserPoolReconciler
	)

	BeforeEach(func() {
		ctx = context.Background()
		namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{GenerateName: "bpool-"}}
		Expect(k8sClient.Create(ctx, namespace)).To(Succeed())
		ns = namespace.Name
		// Pod admission needs the namespace's default ServiceAccount, which
		// no controller creates here.
		Expect(k8sClient.Create(ctx, &corev1.ServiceAccount{
			ObjectMeta: metav1.ObjectMeta{Name: "default", Namespace: ns},
		})).To(Succeed())
		r = &BrowserPoolReconciler{Client: k8sClient, APIReader: k8sClient, Recorder: &events.FakeRecorder{}}
	})

	newPool := func(name string, spec chromecellv1alpha1.BrowserPoolSpec) *chromecellv1alpha1.BrowserPool {
		if spec.Cell.Image == "" {
			spec.Cell.Image = "ghcr.io/peterrauscher/chrome-cell:test"
		}
		return &chromecellv1alpha1.BrowserPool{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns}, Spec: spec}
	}
	createPool := func(name string, spec chromecellv1alpha1.BrowserPoolSpec) *chromecellv1alpha1.BrowserPool {
		pool := newPool(name, spec)
		Expect(k8sClient.Create(ctx, pool)).To(Succeed())
		return pool
	}
	get := func(obj client.Object, name string) {
		Expect(k8sClient.Get(ctx, types.NamespacedName{Namespace: ns, Name: name}, obj)).To(Succeed())
	}
	reconcilePool := func(pool *chromecellv1alpha1.BrowserPool) {
		_, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(pool)})
		Expect(err).NotTo(HaveOccurred())
		get(pool, pool.Name)
	}
	listCells := func(pool string) []corev1.Pod {
		var pods corev1.PodList
		Expect(k8sClient.List(ctx, &pods, client.InNamespace(ns), client.MatchingLabels(selectorLabels(pool)))).To(Succeed())
		return pods.Items
	}
	// setStatus stands in for the scheduler and kubelet.
	setStatus := func(name string, ready bool) {
		pod := &corev1.Pod{}
		get(pod, name)
		status := corev1.ConditionFalse
		if ready {
			status = corev1.ConditionTrue
		}
		pod.Status = corev1.PodStatus{
			Phase: corev1.PodRunning, PodIP: "10.0.0.1",
			Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: status}},
		}
		Expect(k8sClient.Status().Update(ctx, pod)).To(Succeed())
	}
	lease := func(name string) {
		pod := &corev1.Pod{}
		get(pod, name)
		patched := pod.DeepCopy()
		patched.Annotations = map[string]string{chromecellv1alpha1.AnnotationLease: `{"id":"` + name + `.n"}`}
		patched.Labels[chromecellv1alpha1.LabelLeased] = "true"
		Expect(k8sClient.Patch(ctx, patched, client.MergeFromWithOptions(pod, client.MergeFromWithOptimisticLock{}))).To(Succeed())
	}
	// intercept makes the reconciler's cached client misbehave as funcs say;
	// its APIReader stays authoritative.
	intercept := func(funcs interceptor.Funcs) {
		watching, err := client.NewWithWatch(cfg, client.Options{Scheme: k8sClient.Scheme()})
		Expect(err).NotTo(HaveOccurred())
		r.Client = interceptor.NewClient(watching, funcs)
	}

	Context("CRD schema", func() {
		It("applies defaults", func() {
			pool := createPool("defaults", chromecellv1alpha1.BrowserPoolSpec{
				Autoscaling: &chromecellv1alpha1.AutoscalingSpec{MaxReplicas: 5},
				Cell:        chromecellv1alpha1.CellSpec{Profile: &chromecellv1alpha1.ProfileSpec{}},
			})
			get(pool, pool.Name)
			Expect(pool.Spec.Replicas).To(Equal(ptr.To[int32](1)))
			a := pool.Spec.Autoscaling
			Expect(*a.MinReplicas).To(BeEquivalentTo(0))
			Expect(*a.MinIdle).To(BeEquivalentTo(1))
			Expect(*a.ScaleDownDelaySeconds).To(BeEquivalentTo(60))
			c := pool.Spec.Cell
			Expect(c.ImagePullPolicy).To(Equal(corev1.PullIfNotPresent))
			Expect(c.ChromeSandbox).To(BeFalse())
			Expect(c.ShmSize.Equal(resource.MustParse("1Gi"))).To(BeTrue())
			Expect(c.Profile.Size.Equal(resource.MustParse("5Gi"))).To(BeTrue())
			Expect(c.Resources.Requests.Cpu().Equal(resource.MustParse("500m"))).To(BeTrue())
			Expect(c.Resources.Requests.Memory().Equal(resource.MustParse("2Gi"))).To(BeTrue())
			Expect(c.Resources.Limits.Cpu().Equal(resource.MustParse("2"))).To(BeTrue())
			Expect(c.Resources.Limits.Memory().Equal(resource.MustParse("4Gi"))).To(BeTrue())
		})

		It("accepts single-source valueFrom entries and empty literals", func() {
			createPool("env", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{Env: []corev1.EnvVar{
					{Name: "CHROME_FLAGS", Value: ""},
					{Name: "NODE", ValueFrom: &corev1.EnvVarSource{
						FieldRef: &corev1.ObjectFieldSelector{FieldPath: "spec.nodeName"},
					}},
				}},
			})
		})

		twoSources := &corev1.EnvVarSource{
			FieldRef: &corev1.ObjectFieldSelector{FieldPath: "spec.nodeName"},
			SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "s"}, Key: "k",
			},
		}
		withEnv := func(env ...corev1.EnvVar) chromecellv1alpha1.BrowserPoolSpec {
			return chromecellv1alpha1.BrowserPoolSpec{Cell: chromecellv1alpha1.CellSpec{Env: env}}
		}
		withProfileSize := func(size string) chromecellv1alpha1.BrowserPoolSpec {
			return chromecellv1alpha1.BrowserPoolSpec{Cell: chromecellv1alpha1.CellSpec{
				Profile: &chromecellv1alpha1.ProfileSpec{Size: new(resource.MustParse(size))},
			}}
		}
		DescribeTable("rejects invalid pools",
			func(name string, spec chromecellv1alpha1.BrowserPoolSpec, message string) {
				err := k8sClient.Create(ctx, newPool(name, spec))
				Expect(apierrors.IsInvalid(err)).To(BeTrue(), "got %v", err)
				Expect(err.Error()).To(ContainSubstring(message))
			},
			Entry("minReplicas above maxReplicas", "minmax", chromecellv1alpha1.BrowserPoolSpec{
				Autoscaling: &chromecellv1alpha1.AutoscalingSpec{MinReplicas: ptr.To[int32](3), MaxReplicas: 2},
			}, "minReplicas must not exceed maxReplicas"),
			Entry("a pool that can never grow", "asleep", chromecellv1alpha1.BrowserPoolSpec{
				Autoscaling: &chromecellv1alpha1.AutoscalingSpec{MaxReplicas: 2, MinIdle: ptr.To[int32](0)},
			}, "spec.autoscaling.minIdle"),
			Entry("a platform-owned env name", "port", withEnv(corev1.EnvVar{Name: "CDP_PROXY_PORT", Value: "9999"}),
				"are owned by the platform"),
			Entry("the sandbox through env", "sandbox", withEnv(corev1.EnvVar{Name: "CHROME_SANDBOX", Value: "1"}),
				"are owned by the platform"),
			Entry("desktop basic auth", "auth", withEnv(corev1.EnvVar{Name: "PASSWORD", Value: "x"}),
				"are owned by the platform"),
			Entry("valueFrom with two sources", "two", withEnv(corev1.EnvVar{Name: "X", ValueFrom: twoSources}),
				"a valueFrom entry needs exactly one source and no value"),
			Entry("valueFrom without a source", "none", withEnv(corev1.EnvVar{Name: "X", ValueFrom: &corev1.EnvVarSource{}}),
				"a valueFrom entry needs exactly one source and no value"),
			Entry("valueFrom next to a value", "both", withEnv(corev1.EnvVar{Name: "X", Value: "v", ValueFrom: &corev1.EnvVarSource{
				FieldRef: &corev1.ObjectFieldSelector{FieldPath: "spec.nodeName"},
			}}), "a valueFrom entry needs exactly one source and no value"),
			Entry("a zero profile size", "zero", withProfileSize("0"), "size must be positive"),
			Entry("a negative profile size", "negative", withProfileSize("-1Gi"), "size must be positive"),
			Entry("too many replicas", "big", chromecellv1alpha1.BrowserPoolSpec{Replicas: ptr.To[int32](1001)},
				"spec.replicas"),
			Entry("a name too long for its cells", strings.Repeat("a", 53), chromecellv1alpha1.BrowserPoolSpec{},
				"name must be a DNS-1035 label"),
			Entry("a name starting with a digit", "1pool", chromecellv1alpha1.BrowserPoolSpec{},
				"name must be a DNS-1035 label"),
		)

		It("keeps profile immutable", func() {
			ephemeral := createPool("ephemeral", chromecellv1alpha1.BrowserPoolSpec{})
			ephemeral.Spec.Cell.Profile = &chromecellv1alpha1.ProfileSpec{}
			Expect(k8sClient.Update(ctx, ephemeral)).To(MatchError(ContainSubstring("profile is immutable")))

			persistent := createPool("persistent", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{Profile: &chromecellv1alpha1.ProfileSpec{}},
			})
			persistent.Spec.Cell.Profile.Size = new(resource.MustParse("10Gi"))
			Expect(k8sClient.Update(ctx, persistent)).To(MatchError(ContainSubstring("profile is immutable")))

			get(persistent, persistent.Name)
			persistent.Spec.Cell.Profile = nil
			Expect(k8sClient.Update(ctx, persistent)).To(MatchError(ContainSubstring("profile is immutable")))

			get(persistent, persistent.Name)
			persistent.Spec.Cell.Image = "ghcr.io/peterrauscher/chrome-cell:next"
			Expect(k8sClient.Update(ctx, persistent)).To(Succeed())
		})
	})

	Context("cells", func() {
		It("renders the cell contract, reuses profile claims, and makes no writes once converged", func() {
			existing := &corev1.PersistentVolumeClaim{
				ObjectMeta: metav1.ObjectMeta{Name: "config-persistent-0", Namespace: ns},
				Spec: corev1.PersistentVolumeClaimSpec{
					AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
					Resources: corev1.VolumeResourceRequirements{
						Requests: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("7Gi")},
					},
				},
			}
			Expect(k8sClient.Create(ctx, existing)).To(Succeed())
			pool := createPool("persistent", chromecellv1alpha1.BrowserPoolSpec{
				Replicas: ptr.To[int32](2),
				Cell: chromecellv1alpha1.CellSpec{
					Profile: &chromecellv1alpha1.ProfileSpec{},
					Env:     []corev1.EnvVar{{Name: "PUID", Value: "1001"}, {Name: "TZ", Value: "UTC"}},
				},
			})
			reconcilePool(pool)

			svc := &corev1.Service{}
			get(svc, pool.Name)
			Expect(svc.Spec.ClusterIP).To(Equal(corev1.ClusterIPNone))
			Expect(svc.Spec.Selector).To(Equal(selectorLabels(pool.Name)))

			pods := listCells(pool.Name)
			Expect(pods).To(HaveLen(2))
			pod := &corev1.Pod{}
			get(pod, "persistent-1")
			Expect(pod.Labels).To(HaveKeyWithValue(chromecellv1alpha1.LabelManagedBy, chromecellv1alpha1.ManagedBy))
			Expect(pod.Labels).To(HaveKey(chromecellv1alpha1.LabelTemplateHash))
			Expect(pod.OwnerReferences).To(ConsistOf(HaveField("UID", pool.UID)))
			Expect(pod.Spec.Hostname).To(Equal("persistent-1"))
			Expect(pod.Labels).To(HaveKeyWithValue(chromecellv1alpha1.LabelProfile, chromecellv1alpha1.ProfilePersistent))
			Expect(pod.Spec.Subdomain).To(Equal(pool.Name))
			Expect(pod.Spec.Volumes).To(ContainElement(HaveField("PersistentVolumeClaim.ClaimName", "config-persistent-1")))
			chrome := pod.Spec.Containers[0]
			Expect(chrome.StartupProbe.PeriodSeconds).To(BeEquivalentTo(1))
			Expect(chrome.LivenessProbe.HTTPGet.Path).To(Equal("/json/version"))
			Expect(chrome.SecurityContext.Capabilities.Add).To(Equal(cellCapabilities))
			envNames := make([]string, 0, len(chrome.Env))
			for _, e := range chrome.Env {
				envNames = append(envNames, e.Name+"="+e.Value)
			}
			Expect(envNames).To(Equal([]string{
				"POD_NAME=", "SUBFOLDER=/desktop/$(POD_NAME)/", "CHROME_SANDBOX=0", "CHROME_EPHEMERAL_PROFILE=0",
				"PGID=1000", "PUID=1001", "TZ=UTC",
			}))

			By("reusing the profile claim that already existed")
			claim := &corev1.PersistentVolumeClaim{}
			get(claim, "config-persistent-0")
			Expect(claim.ResourceVersion).To(Equal(existing.ResourceVersion))
			get(claim, "config-persistent-1")
			Expect(claim.OwnerReferences).To(BeEmpty())

			By("writing nothing once converged")
			// The second pass only reports the cells the first one created.
			reconcilePool(pool)
			Expect(pool.Status.Replicas).To(BeEquivalentTo(2))
			before := map[string]string{"pool": pool.ResourceVersion, "svc": svc.ResourceVersion}
			for _, p := range pods {
				before[p.Name] = p.ResourceVersion
			}
			reconcilePool(pool)
			get(svc, pool.Name)
			after := map[string]string{"pool": pool.ResourceVersion, "svc": svc.ResourceVersion}
			for _, p := range listCells(pool.Name) {
				after[p.Name] = p.ResourceVersion
			}
			Expect(after).To(Equal(before))
		})

		It("gives ephemeral cells an emptyDir profile that is wiped on every start", func() {
			pool := createPool("ephemeral", chromecellv1alpha1.BrowserPoolSpec{})
			reconcilePool(pool)
			pod := &corev1.Pod{}
			get(pod, "ephemeral-0")
			Expect(pod.Spec.Volumes).To(ContainElement(And(HaveField("Name", configVolume), HaveField("EmptyDir", Not(BeNil())))))
			Expect(pod.Labels).To(HaveKeyWithValue(chromecellv1alpha1.LabelProfile, chromecellv1alpha1.ProfileEphemeral))
			Expect(pod.Spec.Containers[0].Env).To(ContainElement(corev1.EnvVar{Name: "CHROME_EPHEMERAL_PROFILE", Value: "1"}))
		})

		It("renders cells that Pod Security baseline admits unless sandboxed", func() {
			Expect(k8sClient.Patch(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
				Name: ns, Labels: map[string]string{"pod-security.kubernetes.io/enforce": "baseline"},
			}}, client.Merge)).To(Succeed())
			admit := func(name string, sandbox bool) error {
				pool := createPool(name, chromecellv1alpha1.BrowserPoolSpec{
					Cell: chromecellv1alpha1.CellSpec{ChromeSandbox: sandbox},
				})
				template, hash, err := cellTemplate(pool)
				Expect(err).NotTo(HaveOccurred())
				return k8sClient.Create(ctx, cellPod(pool, &template, hash, 0), client.DryRunAll)
			}
			Expect(admit("plain", false)).To(Succeed())
			Expect(admit("sandboxed", true)).To(MatchError(ContainSubstring("violates PodSecurity")))
		})

		It("reports a cell the API server rejects and still finishes the pass", func() {
			Expect(k8sClient.Patch(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
				Name: ns, Labels: map[string]string{"pod-security.kubernetes.io/enforce": "baseline"},
			}}, client.Merge)).To(Succeed())
			pool := createPool("rejected", chromecellv1alpha1.BrowserPoolSpec{
				Replicas: ptr.To[int32](3),
				Cell:     chromecellv1alpha1.CellSpec{ChromeSandbox: true},
			})
			podCreates := 0
			intercept(interceptor.Funcs{
				Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
					if _, ok := obj.(*corev1.Pod); ok {
						podCreates++
					}
					return c.Create(ctx, obj, opts...)
				},
			})
			_, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(pool)})
			Expect(err).To(MatchError(ContainSubstring("violates PodSecurity")))
			get(pool, pool.Name)
			ready := meta.FindStatusCondition(pool.Status.Conditions, chromecellv1alpha1.ConditionReady)
			Expect(ready).NotTo(BeNil())
			Expect(ready.Reason).To(Equal(chromecellv1alpha1.ReasonCreateFailed))
			Expect(ready.Message).To(ContainSubstring("violates PodSecurity"))
			Expect(pool.Status.DesiredReplicas).To(BeEquivalentTo(3))
			Expect(podCreates).To(Equal(1), "the first rejected create ends the creates of the pass")
		})

		It("backs off from a pod it does not manage that holds a cell's name", func() {
			Expect(k8sClient.Create(ctx, &corev1.Pod{
				ObjectMeta: metav1.ObjectMeta{Name: "taken-0", Namespace: ns},
				Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "c", Image: "busybox"}}},
			})).To(Succeed())
			pool := createPool("taken", chromecellv1alpha1.BrowserPoolSpec{})
			result, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(pool)})
			Expect(err).NotTo(HaveOccurred())
			Expect(result.RequeueAfter).To(Equal(blockedRetry))
			get(pool, pool.Name)
			ready := meta.FindStatusCondition(pool.Status.Conditions, chromecellv1alpha1.ConditionReady)
			Expect(ready.Reason).To(Equal(chromecellv1alpha1.ReasonCellNameTaken))
			Expect(ready.Message).To(ContainSubstring("taken-0"))
		})

		It("waits for a profile claim that is being deleted, then creates a new one", func() {
			claim := &corev1.PersistentVolumeClaim{
				ObjectMeta: metav1.ObjectMeta{Name: "config-claimed-0", Namespace: ns, Finalizers: []string{"test/hold"}},
				Spec: corev1.PersistentVolumeClaimSpec{
					AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
					Resources: corev1.VolumeResourceRequirements{
						Requests: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("1Gi")},
					},
				},
			}
			Expect(k8sClient.Create(ctx, claim)).To(Succeed())
			Expect(k8sClient.Delete(ctx, claim)).To(Succeed())
			pool := createPool("claimed", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{Profile: &chromecellv1alpha1.ProfileSpec{}},
			})
			reconcilePool(pool)
			Expect(listCells(pool.Name)).To(BeEmpty())
			ready := meta.FindStatusCondition(pool.Status.Conditions, chromecellv1alpha1.ConditionReady)
			Expect(ready.Reason).To(Equal(chromecellv1alpha1.ReasonProfileClaimTerminating))

			get(claim, claim.Name)
			claim.Finalizers = nil
			Expect(k8sClient.Update(ctx, claim)).To(Succeed())
			reconcilePool(pool)
			Expect(listCells(pool.Name)).To(HaveLen(1))
			fresh := &corev1.PersistentVolumeClaim{}
			get(fresh, claim.Name)
			Expect(fresh.UID).NotTo(Equal(claim.UID))
		})

		It("skips its deletes when the pool it planned from is stale", func() {
			pool := createPool("fence", chromecellv1alpha1.BrowserPoolSpec{Replicas: ptr.To[int32](2)})
			reconcilePool(pool)
			reconcilePool(pool)
			pool.Spec.Replicas = ptr.To[int32](1)
			Expect(k8sClient.Update(ctx, pool)).To(Succeed())
			stale := pool.DeepCopy()

			// Another writer moves the pool on; the cache has not caught up.
			pool.Status.IdleReplicas = 7
			Expect(k8sClient.Status().Update(ctx, pool)).To(Succeed())
			intercept(interceptor.Funcs{
				Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
					if p, ok := obj.(*chromecellv1alpha1.BrowserPool); ok {
						stale.DeepCopyInto(p)
						return nil
					}
					return c.Get(ctx, key, obj, opts...)
				},
			})

			result, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(pool)})
			Expect(err).NotTo(HaveOccurred())
			Expect(result.RequeueAfter).To(Equal(raceRetry))
			Expect(listCells(pool.Name)).To(HaveLen(2))
		})

		It("plans creates from the API server, not from a stale cache", func() {
			pool := createPool("dup", chromecellv1alpha1.BrowserPoolSpec{})
			template, hash, err := cellTemplate(pool)
			Expect(err).NotTo(HaveOccurred())
			// A cell at ordinal 1 exists, for example created after its
			// predecessor at 0 was still terminating; the cache has not seen it.
			Expect(k8sClient.Create(ctx, cellPod(pool, &template, hash, 1))).To(Succeed())
			intercept(interceptor.Funcs{
				List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
					if _, ok := list.(*corev1.PodList); ok {
						return nil
					}
					return c.List(ctx, list, opts...)
				},
			})
			reconcilePool(pool)
			Expect(listCells(pool.Name)).To(ConsistOf(HaveField("Name", "dup-1")))
		})

		It("releases an unready cell whose claim is being deleted, then recreates both", func() {
			pool := createPool("held", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{Profile: &chromecellv1alpha1.ProfileSpec{}},
			})
			reconcilePool(pool)
			claim := &corev1.PersistentVolumeClaim{}
			get(claim, "config-held-0")
			first := claim.UID
			// Stands in for claim protection, which holds the claim while a pod uses it.
			claim.Finalizers = append(claim.Finalizers, "test/in-use")
			Expect(k8sClient.Update(ctx, claim)).To(Succeed())
			Expect(k8sClient.Delete(ctx, claim)).To(Succeed())

			reconcilePool(pool)
			Expect(listCells(pool.Name)).To(BeEmpty())
			ready := meta.FindStatusCondition(pool.Status.Conditions, chromecellv1alpha1.ConditionReady)
			Expect(ready.Reason).To(Equal(chromecellv1alpha1.ReasonProfileClaimTerminating))

			// With no pod left, claim protection lets the claim go.
			get(claim, "config-held-0")
			claim.Finalizers = nil
			Expect(k8sClient.Update(ctx, claim)).To(Succeed())
			reconcilePool(pool)
			Expect(listCells(pool.Name)).To(HaveLen(1))
			get(claim, "config-held-0")
			Expect(claim.UID).NotTo(Equal(first))
		})

		It("recreates a missing claim of a pending persistent cell and reports a Lost one", func() {
			pool := createPool("pending", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{Profile: &chromecellv1alpha1.ProfileSpec{}},
			})
			reconcilePool(pool)
			claim := &corev1.PersistentVolumeClaim{}
			get(claim, "config-pending-0")
			first := claim.UID
			claim.Finalizers = nil
			Expect(k8sClient.Update(ctx, claim)).To(Succeed())
			Expect(k8sClient.Delete(ctx, claim)).To(Succeed())

			reconcilePool(pool)
			get(claim, "config-pending-0")
			Expect(claim.UID).NotTo(Equal(first))

			claim.Status.Phase = corev1.ClaimLost
			Expect(k8sClient.Status().Update(ctx, claim)).To(Succeed())
			reconcilePool(pool)
			ready := meta.FindStatusCondition(pool.Status.Conditions, chromecellv1alpha1.ConditionReady)
			Expect(ready.Reason).To(Equal(chromecellv1alpha1.ReasonProfileClaimLost))
			get(claim, "config-pending-0")
			Expect(claim.DeletionTimestamp).To(BeNil())
		})

		It("reports its own pod that lost its cell labels and backs off", func() {
			pool := createPool("unlabeled", chromecellv1alpha1.BrowserPoolSpec{})
			reconcilePool(pool)
			pod := &corev1.Pod{}
			get(pod, "unlabeled-0")
			delete(pod.Labels, chromecellv1alpha1.LabelInstance)
			Expect(k8sClient.Update(ctx, pod)).To(Succeed())

			result, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(pool)})
			Expect(err).NotTo(HaveOccurred())
			Expect(result.RequeueAfter).To(Equal(blockedRetry))
			get(pool, pool.Name)
			ready := meta.FindStatusCondition(pool.Status.Conditions, chromecellv1alpha1.ConditionReady)
			Expect(ready.Reason).To(Equal(chromecellv1alpha1.ReasonCellNameTaken))
			Expect(ready.Message).To(ContainSubstring("lost its cell labels"))
		})

		It("tolerates a create for a cell that already exists", func() {
			pool := createPool("stale", chromecellv1alpha1.BrowserPoolSpec{})
			reconcilePool(pool)
			template, hash, err := cellTemplate(pool)
			Expect(err).NotTo(HaveOccurred())
			res, err := r.createCell(ctx, pool, &template, hash, 0)
			Expect(err).NotTo(HaveOccurred())
			Expect(res).To(Equal(createResult{}))
		})

		It("loses a conditional delete against a concurrent lease and keeps the cell", func() {
			pool := createPool("race", chromecellv1alpha1.BrowserPoolSpec{})
			reconcilePool(pool)
			setStatus("race-0", true)
			stale := &corev1.Pod{}
			get(stale, "race-0")

			lease("race-0")

			deleted, err := r.deleteCell(ctx, stale)
			Expect(err).NotTo(HaveOccurred())
			Expect(deleted).To(BeFalse())
			pod := &corev1.Pod{}
			get(pod, "race-0")
			Expect(pod.DeletionTimestamp).To(BeNil())
		})

		It("reports counts, then shrinks past unready and idle cells but never a leased one", func() {
			pool := createPool("shrink", chromecellv1alpha1.BrowserPoolSpec{Replicas: ptr.To[int32](3)})
			reconcilePool(pool)
			setStatus("shrink-0", true)
			setStatus("shrink-1", true)
			setStatus("shrink-2", false)
			lease("shrink-0")

			reconcilePool(pool)
			Expect(pool.Status).To(And(
				HaveField("DesiredReplicas", BeEquivalentTo(3)),
				HaveField("Replicas", BeEquivalentTo(3)),
				HaveField("ReadyReplicas", BeEquivalentTo(2)),
				HaveField("LeasedReplicas", BeEquivalentTo(1)),
				HaveField("IdleReplicas", BeEquivalentTo(1)),
			))

			pool.Spec.Replicas = ptr.To[int32](0)
			Expect(k8sClient.Update(ctx, pool)).To(Succeed())
			reconcilePool(pool)
			Expect(listCells(pool.Name)).To(ConsistOf(HaveField("Name", "shrink-0")))

			By("serializing zero counts")
			reconcilePool(pool)
			raw := &unstructured.Unstructured{}
			raw.SetGroupVersionKind(chromecellv1alpha1.GroupVersion.WithKind("BrowserPool"))
			get(raw, pool.Name)
			idle, found, err := unstructured.NestedInt64(raw.Object, "status", "idleReplicas")
			Expect(err).NotTo(HaveOccurred())
			Expect(found).To(BeTrue())
			Expect(idle).To(BeZero())
		})
	})
})
