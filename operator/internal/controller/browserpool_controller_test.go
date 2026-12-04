package controller

import (
	"context"
	"strings"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// envtest runs an API server only: no StatefulSet controller, kubelet or
// garbage collector. Tests create cell pods and set their status themselves,
// and each test works in its own namespace.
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
	reconcilePool := func(pool *chromecellv1alpha1.BrowserPool) {
		_, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(pool)})
		Expect(err).NotTo(HaveOccurred())
	}
	get := func(obj client.Object, name string) {
		Expect(k8sClient.Get(ctx, types.NamespacedName{Namespace: ns, Name: name}, obj)).To(Succeed())
	}
	// createCell stands in for the StatefulSet controller and kubelet.
	createCell := func(pool string, ordinal int32, isReady bool, annotations map[string]string) *corev1.Pod {
		pod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Name: cellName(pool, ordinal), Namespace: ns,
				Labels: cellLabels(pool), Annotations: annotations,
			},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: cellContainer, Image: "chrome"}}},
		}
		Expect(k8sClient.Create(ctx, pod)).To(Succeed())
		status := corev1.ConditionFalse
		if isReady {
			status = corev1.ConditionTrue
		}
		pod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: status}}
		Expect(k8sClient.Status().Update(ctx, pod)).To(Succeed())
		return pod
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
			Expect(c.ShmSize.Equal(resource.MustParse("1Gi"))).To(BeTrue())
			Expect(c.Profile.Size.Equal(resource.MustParse("5Gi"))).To(BeTrue())
			Expect(c.Resources.Requests.Cpu().Equal(resource.MustParse("500m"))).To(BeTrue())
			Expect(c.Resources.Requests.Memory().Equal(resource.MustParse("2Gi"))).To(BeTrue())
			Expect(c.Resources.Limits.Cpu().Equal(resource.MustParse("2"))).To(BeTrue())
			Expect(c.Resources.Limits.Memory().Equal(resource.MustParse("4Gi"))).To(BeTrue())
		})

		It("accepts valueFrom env entries and an empty CHROME_FLAGS", func() {
			createPool("env", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{Env: []corev1.EnvVar{
					{Name: "CHROME_FLAGS", Value: ""},
					{Name: "NODE", ValueFrom: &corev1.EnvVarSource{
						FieldRef: &corev1.ObjectFieldSelector{FieldPath: "spec.nodeName"},
					}},
				}},
			})
		})

		DescribeTable("rejects invalid pools",
			func(name string, spec chromecellv1alpha1.BrowserPoolSpec, message string) {
				err := k8sClient.Create(ctx, newPool(name, spec))
				Expect(apierrors.IsInvalid(err)).To(BeTrue(), "got %v", err)
				Expect(err.Error()).To(ContainSubstring(message))
			},
			Entry("minReplicas above maxReplicas", "minmax", chromecellv1alpha1.BrowserPoolSpec{
				Autoscaling: &chromecellv1alpha1.AutoscalingSpec{MinReplicas: ptr.To[int32](3), MaxReplicas: 2},
			}, "minReplicas must not exceed maxReplicas"),
			Entry("operator-owned env", "env", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{Env: []corev1.EnvVar{{Name: "SUBFOLDER", Value: "/"}}},
			}, "POD_NAME, SUBFOLDER and CHROME_SANDBOX are set by the operator"),
			Entry("sandbox through env", "sandbox", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{Env: []corev1.EnvVar{{Name: "CHROME_SANDBOX", Value: "1"}}},
			}, "use chromeSandbox for the sandbox"),
			Entry("empty env value", "empty", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{Env: []corev1.EnvVar{{Name: "TZ"}}},
			}, "env entries need a non-empty value or a valueFrom"),
			Entry("too many replicas", "big", chromecellv1alpha1.BrowserPoolSpec{Replicas: ptr.To[int32](1001)},
				"spec.replicas"),
			Entry("name too long for a StatefulSet", strings.Repeat("a", 53), chromecellv1alpha1.BrowserPoolSpec{},
				"name must be a DNS-1035 label"),
			Entry("name starting with a digit", "1pool", chromecellv1alpha1.BrowserPoolSpec{},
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

	Context("children", func() {
		It("renders the cell contract and re-applies without writes", func() {
			pool := createPool("persistent", chromecellv1alpha1.BrowserPoolSpec{
				Replicas: ptr.To[int32](2),
				Cell: chromecellv1alpha1.CellSpec{
					Profile:     &chromecellv1alpha1.ProfileSpec{},
					Env:         []corev1.EnvVar{{Name: "PUID", Value: "1001"}, {Name: "TZ", Value: "UTC"}},
					Tolerations: []corev1.Toleration{{Key: "browsers", Operator: corev1.TolerationOpExists}},
				},
			})
			reconcilePool(pool)

			svc := &corev1.Service{}
			get(svc, pool.Name)
			Expect(svc.Spec.ClusterIP).To(Equal(corev1.ClusterIPNone))
			Expect(svc.Spec.Selector).To(Equal(selectorLabels(pool.Name)))
			Expect(svc.OwnerReferences).To(HaveLen(1))

			sts := &appsv1.StatefulSet{}
			get(sts, pool.Name)
			Expect(*sts.Spec.Replicas).To(BeEquivalentTo(2))
			Expect(sts.Spec.UpdateStrategy.Type).To(Equal(appsv1.OnDeleteStatefulSetStrategyType))
			Expect(sts.Spec.PodManagementPolicy).To(Equal(appsv1.ParallelPodManagement))
			Expect(sts.Spec.VolumeClaimTemplates).To(HaveLen(1))
			tmpl := sts.Spec.Template
			Expect(tmpl.Labels).To(Equal(cellLabels(pool.Name)))
			Expect(tmpl.Annotations).To(HaveKeyWithValue(chromecellv1alpha1.AnnotationOnRelease, chromecellv1alpha1.OnReleaseRetain))
			Expect(*tmpl.Spec.AutomountServiceAccountToken).To(BeFalse())
			Expect(*tmpl.Spec.TerminationGracePeriodSeconds).To(BeEquivalentTo(10))
			Expect(tmpl.Spec.Tolerations).To(HaveLen(1))
			chrome := tmpl.Spec.Containers[0]
			Expect(chrome.ReadinessProbe.HTTPGet.Path).To(Equal("/json/version"))
			Expect(chrome.Resources.Limits.Memory().Equal(resource.MustParse("4Gi"))).To(BeTrue())
			envNames := make([]string, 0, len(chrome.Env))
			for _, e := range chrome.Env {
				envNames = append(envNames, e.Name+"="+e.Value)
			}
			Expect(envNames).To(Equal([]string{
				"POD_NAME=", "SUBFOLDER=/desktop/$(POD_NAME)/", "CHROME_SANDBOX=0", "PGID=1000", "PUID=1001", "TZ=UTC",
			}))
			Expect(tmpl.Spec.SecurityContext.SeccompProfile.Type).To(Equal(corev1.SeccompProfileTypeRuntimeDefault))
			Expect(*chrome.SecurityContext.AllowPrivilegeEscalation).To(BeFalse())
			Expect(chrome.SecurityContext.Capabilities.Drop).To(Equal([]corev1.Capability{"ALL"}))
			Expect(chrome.SecurityContext.Capabilities.Add).To(Equal(cellCapabilities))

			reconcilePool(pool)
			again := &appsv1.StatefulSet{}
			get(again, pool.Name)
			Expect(again.ResourceVersion).To(Equal(sts.ResourceVersion))
			svcAgain := &corev1.Service{}
			get(svcAgain, pool.Name)
			Expect(svcAgain.ResourceVersion).To(Equal(svc.ResourceVersion))
		})

		It("gives ephemeral pools an emptyDir profile that the gateway deletes", func() {
			pool := createPool("ephemeral", chromecellv1alpha1.BrowserPoolSpec{})
			reconcilePool(pool)
			sts := &appsv1.StatefulSet{}
			get(sts, pool.Name)
			Expect(sts.Spec.VolumeClaimTemplates).To(BeEmpty())
			Expect(sts.Spec.Template.Annotations).To(
				HaveKeyWithValue(chromecellv1alpha1.AnnotationOnRelease, chromecellv1alpha1.OnReleaseDelete))
			Expect(sts.Spec.Template.Spec.Volumes).To(ContainElement(HaveField("Name", configVolume)))
		})

		It("runs sandboxed pools unconfined with Chrome's sandbox on", func() {
			pool := createPool("sandboxed", chromecellv1alpha1.BrowserPoolSpec{
				Cell: chromecellv1alpha1.CellSpec{ChromeSandbox: true},
			})
			reconcilePool(pool)
			sts := &appsv1.StatefulSet{}
			get(sts, pool.Name)
			pod := sts.Spec.Template.Spec
			Expect(pod.SecurityContext.SeccompProfile.Type).To(Equal(corev1.SeccompProfileTypeUnconfined))
			Expect(pod.Containers[0].Env).To(ContainElement(corev1.EnvVar{Name: "CHROME_SANDBOX", Value: "1"}))
			Expect(*pod.Containers[0].SecurityContext.AllowPrivilegeEscalation).To(BeFalse())
		})

		It("renders cells that Pod Security baseline admits unless sandboxed", func() {
			Expect(k8sClient.Patch(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
				Name: ns, Labels: map[string]string{"pod-security.kubernetes.io/enforce": "baseline"},
			}}, client.Merge)).To(Succeed())
			admit := func(name string, sandbox bool) error {
				pool := createPool(name, chromecellv1alpha1.BrowserPoolSpec{
					Cell: chromecellv1alpha1.CellSpec{ChromeSandbox: sandbox},
				})
				reconcilePool(pool)
				sts := &appsv1.StatefulSet{}
				get(sts, pool.Name)
				return k8sClient.Create(ctx, &corev1.Pod{
					ObjectMeta: metav1.ObjectMeta{Name: cellName(name, 0), Namespace: ns},
					Spec:       sts.Spec.Template.Spec,
				}, client.DryRunAll)
			}
			Expect(admit("plain", false)).To(Succeed())
			Expect(admit("sandboxed", true)).To(MatchError(ContainSubstring("violates PodSecurity")))
		})
	})

	Context("cells", func() {
		It("loses the drain race against a concurrent lease", func() {
			pod := createCell("race", 0, true, nil)
			stale := pod.DeepCopy()

			leased := pod.DeepCopy()
			leased.Annotations = map[string]string{chromecellv1alpha1.AnnotationLease: `{"id":"race-0.n"}`}
			Expect(k8sClient.Update(ctx, leased)).To(Succeed())

			ok, err := r.setDraining(ctx, stale, true)
			Expect(err).NotTo(HaveOccurred())
			Expect(ok).To(BeFalse())
			get(pod, pod.Name)
			Expect(pod.Annotations).NotTo(HaveKey(chromecellv1alpha1.AnnotationDraining))
			Expect(pod.Annotations).To(HaveKey(chromecellv1alpha1.AnnotationLease))
		})

		It("drains, then shrinks, and reports a leased tail", func() {
			pool := createPool("shrink", chromecellv1alpha1.BrowserPoolSpec{Replicas: ptr.To[int32](3)})
			reconcilePool(pool)
			createCell(pool.Name, 0, true, map[string]string{chromecellv1alpha1.AnnotationLease: "{}"})
			createCell(pool.Name, 1, true, nil)
			createCell(pool.Name, 2, false, nil)

			reconcilePool(pool)
			get(pool, pool.Name)
			Expect(pool.Status).To(haveCounts(3, 3, 2, 1, 1))
			Expect(meta.IsStatusConditionTrue(pool.Status.Conditions, chromecellv1alpha1.ConditionReady)).To(BeFalse())

			pool.Spec.Replicas = ptr.To[int32](0)
			Expect(k8sClient.Update(ctx, pool)).To(Succeed())

			By("draining the unleased tail first")
			reconcilePool(pool)
			sts := &appsv1.StatefulSet{}
			get(sts, pool.Name)
			Expect(*sts.Spec.Replicas).To(BeEquivalentTo(3))
			for _, name := range []string{"shrink-1", "shrink-2"} {
				pod := &corev1.Pod{}
				get(pod, name)
				Expect(pod.Annotations).To(HaveKeyWithValue(chromecellv1alpha1.AnnotationDraining, "true"))
			}

			By("removing drained cells and stopping at the leased one")
			reconcilePool(pool)
			get(sts, pool.Name)
			Expect(*sts.Spec.Replicas).To(BeEquivalentTo(1))
			get(pool, pool.Name)
			blocked := meta.FindStatusCondition(pool.Status.Conditions, chromecellv1alpha1.ConditionScaleDownBlocked)
			Expect(blocked).NotTo(BeNil())
			Expect(blocked.Status).To(Equal(metav1.ConditionTrue))
			Expect(blocked.Reason).To(Equal(chromecellv1alpha1.ReasonCellLeased))
			Expect(blocked.Message).To(ContainSubstring("shrink-0"))
			Expect(blocked.ObservedGeneration).To(Equal(pool.Generation))
		})
	})
})

// haveCounts matches the cell counts in a pool status.
func haveCounts(desired, replicas, readyCount, leasedCount, idle int32) OmegaMatcher {
	return And(
		HaveField("DesiredReplicas", desired),
		HaveField("Replicas", replicas),
		HaveField("ReadyReplicas", readyCount),
		HaveField("LeasedReplicas", leasedCount),
		HaveField("IdleReplicas", idle),
	)
}
