package controller

import (
	"encoding/json"
	"fmt"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	appsv1ac "k8s.io/client-go/applyconfigurations/apps/v1"
	corev1ac "k8s.io/client-go/applyconfigurations/core/v1"
	metav1ac "k8s.io/client-go/applyconfigurations/meta/v1"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

const (
	cellContainer = "chrome"
	configVolume  = "config"
	shmVolume     = "dshm"

	uiHTTPPort  = 3000
	uiHTTPSPort = 3001
	cdpPort     = 9223

	// terminationGracePeriodSeconds is short because a cell holds no state
	// worth flushing beyond what Chrome writes as it goes.
	terminationGracePeriodSeconds = 10
)

// cellPorts are the ports of the §3 cell contract, by name.
var cellPorts = []struct {
	name string
	port int32
}{
	{"ui-http", uiHTTPPort},
	{"ui-https", uiHTTPSPort},
	{"cdp", cdpPort},
}

// selectorLabels identify a pool's cells. StatefulSet selectors are
// immutable, so these must never change for an existing pool.
func selectorLabels(poolName string) map[string]string {
	return map[string]string{
		chromecellv1alpha1.LabelName:     chromecellv1alpha1.CellAppName,
		chromecellv1alpha1.LabelInstance: poolName,
	}
}

func cellLabels(poolName string) map[string]string {
	l := selectorLabels(poolName)
	l[chromecellv1alpha1.LabelManagedBy] = chromecellv1alpha1.ManagedBy
	return l
}

func ownerReference(pool *chromecellv1alpha1.BrowserPool) *metav1ac.OwnerReferenceApplyConfiguration {
	return metav1ac.OwnerReference().
		WithAPIVersion(chromecellv1alpha1.GroupVersion.String()).
		WithKind("BrowserPool").
		WithName(pool.Name).
		WithUID(pool.UID).
		WithController(true).
		WithBlockOwnerDeletion(true)
}

// desiredService gives each cell a stable DNS name,
// <cell>.<pool>.<namespace>.svc, which the StatefulSet requires.
func desiredService(pool *chromecellv1alpha1.BrowserPool) *corev1ac.ServiceApplyConfiguration {
	spec := corev1ac.ServiceSpec().
		WithClusterIP(corev1.ClusterIPNone).
		// Cells must resolve while they start, before they pass readiness.
		WithPublishNotReadyAddresses(true).
		WithSelector(selectorLabels(pool.Name))
	for _, p := range cellPorts {
		spec.WithPorts(corev1ac.ServicePort().
			WithName(p.name).
			WithPort(p.port).
			WithTargetPort(intstr.FromString(p.name)).
			WithProtocol(corev1.ProtocolTCP))
	}
	return corev1ac.Service(pool.Name, pool.Namespace).
		WithLabels(cellLabels(pool.Name)).
		WithOwnerReferences(ownerReference(pool)).
		WithSpec(spec)
}

// desiredStatefulSet runs one pod per cell at the given size.
func desiredStatefulSet(pool *chromecellv1alpha1.BrowserPool, replicas int32) (*appsv1ac.StatefulSetApplyConfiguration, error) {
	template, err := podTemplate(pool)
	if err != nil {
		return nil, err
	}
	spec := appsv1ac.StatefulSetSpec().
		WithReplicas(replicas).
		WithServiceName(pool.Name).
		WithPodManagementPolicy(appsv1.ParallelPodManagement).
		// The operator replaces outdated cells itself, and only idle ones.
		WithUpdateStrategy(appsv1ac.StatefulSetUpdateStrategy().WithType(appsv1.OnDeleteStatefulSetStrategyType)).
		WithSelector(metav1ac.LabelSelector().WithMatchLabels(selectorLabels(pool.Name))).
		WithTemplate(template)
	if profile := pool.Spec.Cell.Profile; profile != nil {
		spec.WithVolumeClaimTemplates(profileClaim(profile))
	}
	return appsv1ac.StatefulSet(pool.Name, pool.Namespace).
		WithLabels(cellLabels(pool.Name)).
		WithOwnerReferences(ownerReference(pool)).
		WithSpec(spec), nil
}

func profileClaim(profile *chromecellv1alpha1.ProfileSpec) *corev1ac.PersistentVolumeClaimApplyConfiguration {
	resources := corev1ac.VolumeResourceRequirements()
	if profile.Size != nil {
		resources.WithRequests(corev1.ResourceList{corev1.ResourceStorage: *profile.Size})
	}
	spec := corev1ac.PersistentVolumeClaimSpec().
		WithAccessModes(corev1.ReadWriteOnce).
		WithResources(resources)
	if profile.StorageClassName != nil {
		spec.WithStorageClassName(*profile.StorageClassName)
	}
	// Built without the constructor: a claim template carries no namespace,
	// kind or apiVersion.
	claim := &corev1ac.PersistentVolumeClaimApplyConfiguration{}
	return claim.WithName(configVolume).WithSpec(spec)
}

func podTemplate(pool *chromecellv1alpha1.BrowserPool) (*corev1ac.PodTemplateSpecApplyConfiguration, error) {
	cell := &pool.Spec.Cell
	onRelease := chromecellv1alpha1.OnReleaseDelete
	if cell.Profile != nil {
		onRelease = chromecellv1alpha1.OnReleaseRetain
	}

	container, err := cellContainerSpec(cell)
	if err != nil {
		return nil, err
	}

	spec := corev1ac.PodSpec().
		// Cells never talk to the API server.
		WithAutomountServiceAccountToken(false).
		// Service environment variables could shadow the image's own
		// (CDP_PORT, CHROME_*) when a Service has a matching name.
		WithEnableServiceLinks(false).
		WithTerminationGracePeriodSeconds(terminationGracePeriodSeconds).
		WithSecurityContext(cellPodSecurityContext(cell.ChromeSandbox)).
		WithAffinity(spreadAcrossNodes(pool.Name)).
		WithContainers(container).
		WithVolumes(cellVolumes(cell)...)
	if cell.RuntimeClassName != nil {
		spec.WithRuntimeClassName(*cell.RuntimeClassName)
	}
	if len(cell.NodeSelector) > 0 {
		spec.WithNodeSelector(cell.NodeSelector)
	}
	for i := range cell.ImagePullSecrets {
		spec.WithImagePullSecrets(corev1ac.LocalObjectReference().WithName(cell.ImagePullSecrets[i].Name))
	}
	for i := range cell.Tolerations {
		t, err := convert[corev1ac.TolerationApplyConfiguration](&cell.Tolerations[i])
		if err != nil {
			return nil, err
		}
		spec.WithTolerations(t)
	}

	return corev1ac.PodTemplateSpec().
		WithLabels(cellLabels(pool.Name)).
		WithAnnotations(map[string]string{chromecellv1alpha1.AnnotationOnRelease: onRelease}).
		WithSpec(spec), nil
}

func cellContainerSpec(cell *chromecellv1alpha1.CellSpec) (*corev1ac.ContainerApplyConfiguration, error) {
	env, err := cellEnv(cell)
	if err != nil {
		return nil, err
	}
	c := corev1ac.Container().
		WithName(cellContainer).
		WithImage(cell.Image).
		WithEnv(env...).
		WithReadinessProbe(corev1ac.Probe().
			WithHTTPGet(corev1ac.HTTPGetAction().
				WithPath("/json/version").
				WithPort(intstr.FromString("cdp"))).
			WithPeriodSeconds(5).
			WithTimeoutSeconds(2)).
		WithVolumeMounts(
			corev1ac.VolumeMount().WithName(configVolume).WithMountPath("/config"),
			corev1ac.VolumeMount().WithName(shmVolume).WithMountPath("/dev/shm"),
		).
		WithSecurityContext(cellContainerSecurityContext())
	if cell.ImagePullPolicy != "" {
		c.WithImagePullPolicy(cell.ImagePullPolicy)
	}
	for _, p := range cellPorts {
		c.WithPorts(corev1ac.ContainerPort().WithName(p.name).WithContainerPort(p.port).WithProtocol(corev1.ProtocolTCP))
	}
	if cell.Resources != nil {
		r, err := convert[corev1ac.ResourceRequirementsApplyConfiguration](cell.Resources)
		if err != nil {
			return nil, err
		}
		c.WithResources(r)
	}
	return c, nil
}

// cellEnv puts POD_NAME first so SUBFOLDER can expand it: the gateway proxies
// the cell's desktop at /desktop/<cell>/. Pool env entries replace the
// operator's user defaults of the same name.
func cellEnv(cell *chromecellv1alpha1.CellSpec) ([]*corev1ac.EnvVarApplyConfiguration, error) {
	extra := cell.Env
	env := make([]*corev1ac.EnvVarApplyConfiguration, 0, 5+len(extra))
	env = append(env,
		corev1ac.EnvVar().WithName("POD_NAME").WithValueFrom(corev1ac.EnvVarSource().
			WithFieldRef(corev1ac.ObjectFieldSelector().WithFieldPath("metadata.name"))),
		corev1ac.EnvVar().WithName("SUBFOLDER").WithValue("/desktop/$(POD_NAME)/"),
		chromeSandboxEnv(cell.ChromeSandbox),
	)
	for _, d := range cellUserEnv() {
		if !hasEnv(extra, *d.Name) {
			env = append(env, d)
		}
	}
	for i := range extra {
		e, err := convert[corev1ac.EnvVarApplyConfiguration](&extra[i])
		if err != nil {
			return nil, err
		}
		env = append(env, e)
	}
	return env, nil
}

func hasEnv(env []corev1.EnvVar, name string) bool {
	for i := range env {
		if env[i].Name == name {
			return true
		}
	}
	return false
}

func cellVolumes(cell *chromecellv1alpha1.CellSpec) []*corev1ac.VolumeApplyConfiguration {
	shm := corev1ac.EmptyDirVolumeSource().WithMedium(corev1.StorageMediumMemory)
	if cell.ShmSize != nil {
		shm.WithSizeLimit(*cell.ShmSize)
	}
	volumes := []*corev1ac.VolumeApplyConfiguration{corev1ac.Volume().WithName(shmVolume).WithEmptyDir(shm)}
	if cell.Profile == nil {
		volumes = append(volumes, corev1ac.Volume().WithName(configVolume).WithEmptyDir(corev1ac.EmptyDirVolumeSource()))
	}
	return volumes
}

// spreadAcrossNodes prefers one cell per node so a node failure takes down as
// few sessions as possible, without blocking scheduling on small clusters.
func spreadAcrossNodes(poolName string) *corev1ac.AffinityApplyConfiguration {
	return corev1ac.Affinity().WithPodAntiAffinity(corev1ac.PodAntiAffinity().
		WithPreferredDuringSchedulingIgnoredDuringExecution(corev1ac.WeightedPodAffinityTerm().
			WithWeight(100).
			WithPodAffinityTerm(corev1ac.PodAffinityTerm().
				WithTopologyKey(corev1.LabelHostname).
				WithLabelSelector(metav1ac.LabelSelector().WithMatchLabels(selectorLabels(poolName))))))
}

// convert turns a user-supplied API value into its apply configuration. The
// JSON round trip keeps exactly the fields the user set, including ones added
// to the API after this operator was built.
func convert[T any](in any) (*T, error) {
	raw, err := json.Marshal(in)
	if err != nil {
		return nil, fmt.Errorf("encode %T: %w", in, err)
	}
	out := new(T)
	if err := json.Unmarshal(raw, out); err != nil {
		return nil, fmt.Errorf("decode %T: %w", out, err)
	}
	return out, nil
}
