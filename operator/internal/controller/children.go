package controller

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	corev1ac "k8s.io/client-go/applyconfigurations/core/v1"
	metav1ac "k8s.io/client-go/applyconfigurations/meta/v1"
	"k8s.io/utils/ptr"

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
	// worth flushing beyond what Chrome writes as it goes, and a released
	// cell's ordinal is recreated only once the old pod is gone.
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

// selectorLabels identify a pool's cells.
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

func ownerReference(pool *chromecellv1alpha1.BrowserPool) metav1.OwnerReference {
	return metav1.OwnerReference{
		APIVersion:         chromecellv1alpha1.GroupVersion.String(),
		Kind:               "BrowserPool",
		Name:               pool.Name,
		UID:                pool.UID,
		Controller:         new(true),
		BlockOwnerDeletion: new(true),
	}
}

// desiredService gives each cell a stable DNS name,
// <cell>.<pool>.<namespace>.svc, through the pods' hostname and subdomain.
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
	ref := ownerReference(pool)
	return corev1ac.Service(pool.Name, pool.Namespace).
		WithLabels(cellLabels(pool.Name)).
		WithOwnerReferences(metav1ac.OwnerReference().
			WithAPIVersion(ref.APIVersion).
			WithKind(ref.Kind).
			WithName(ref.Name).
			WithUID(ref.UID).
			WithController(true).
			WithBlockOwnerDeletion(true)).
		WithSpec(spec)
}

// cellTemplate renders the pod spec shared by every cell of the pool and its
// hash. Per-cell fields (hostname, the profile claim) are filled in by cellPod
// and are not part of the hash, so the hash changes exactly when the pool's
// cells would differ. It hashes the rendered spec, never a live pod, so API
// server defaulting cannot make a cell look outdated.
func cellTemplate(pool *chromecellv1alpha1.BrowserPool) (corev1.PodSpec, string, error) {
	cell := &pool.Spec.Cell
	spec := corev1.PodSpec{
		Subdomain: pool.Name,
		// Cells never talk to the API server.
		AutomountServiceAccountToken: new(false),
		// Service environment variables could shadow the image's own
		// (CDP_PORT, CHROME_*) when a Service has a matching name.
		EnableServiceLinks:            new(false),
		TerminationGracePeriodSeconds: ptr.To[int64](terminationGracePeriodSeconds),
		SecurityContext:               cellPodSecurityContext(cell.ChromeSandbox),
		Affinity:                      spreadAcrossNodes(pool.Name),
		Containers:                    []corev1.Container{cellContainerSpec(cell)},
		Volumes:                       cellVolumes(cell),
		RuntimeClassName:              cell.RuntimeClassName,
		NodeSelector:                  cell.NodeSelector,
		Tolerations:                   cell.Tolerations,
		ImagePullSecrets:              cell.ImagePullSecrets,
	}
	raw, err := json.Marshal(&spec)
	if err != nil {
		return corev1.PodSpec{}, "", fmt.Errorf("encode cell template: %w", err)
	}
	sum := sha256.Sum256(raw)
	return spec, hex.EncodeToString(sum[:8]), nil
}

// cellPod instantiates the template for one ordinal.
func cellPod(pool *chromecellv1alpha1.BrowserPool, template *corev1.PodSpec, hash string, ordinal int32) *corev1.Pod {
	name := cellName(pool.Name, ordinal)
	labels := cellLabels(pool.Name)
	labels[chromecellv1alpha1.LabelTemplateHash] = hash
	// Pod metadata, outside the hashed spec: adding it rolls no cell.
	labels[chromecellv1alpha1.LabelProfile] = chromecellv1alpha1.ProfileEphemeral
	if pool.Spec.Cell.Profile != nil {
		labels[chromecellv1alpha1.LabelProfile] = chromecellv1alpha1.ProfilePersistent
	}
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:            name,
			Namespace:       pool.Namespace,
			Labels:          labels,
			OwnerReferences: []metav1.OwnerReference{ownerReference(pool)},
		},
		Spec: *template.DeepCopy(),
	}
	pod.Spec.Hostname = name
	if pool.Spec.Cell.Profile != nil {
		for i := range pod.Spec.Volumes {
			if v := &pod.Spec.Volumes[i]; v.Name == configVolume {
				v.PersistentVolumeClaim = &corev1.PersistentVolumeClaimVolumeSource{ClaimName: profileClaimName(name)}
			}
		}
	}
	return pod
}

// profileClaimName matches the StatefulSet convention (<template>-<pod>), so
// volumes of an earlier StatefulSet-based install are reused.
func profileClaimName(cell string) string {
	return configVolume + "-" + cell
}

// profileClaim is the cell's profile volume. It has no owner: profiles
// outlive cells and pools, and the operator never deletes them.
func profileClaim(pool *chromecellv1alpha1.BrowserPool, cell string) *corev1.PersistentVolumeClaim {
	profile := pool.Spec.Cell.Profile
	claim := &corev1.PersistentVolumeClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      profileClaimName(cell),
			Namespace: pool.Namespace,
			Labels:    cellLabels(pool.Name),
		},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes:      []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
			StorageClassName: profile.StorageClassName,
		},
	}
	if profile.Size != nil {
		claim.Spec.Resources.Requests = corev1.ResourceList{corev1.ResourceStorage: *profile.Size}
	}
	return claim
}

func cellContainerSpec(cell *chromecellv1alpha1.CellSpec) corev1.Container {
	c := corev1.Container{
		Name:            cellContainer,
		Image:           cell.Image,
		ImagePullPolicy: cell.ImagePullPolicy,
		Env:             cellEnv(cell),
		// The startup probe polls every second so a recycled cell is leasable
		// as soon as Chrome answers, and allows three minutes to boot.
		StartupProbe: cdpProbe(1, 1, 180),
		// Readiness tolerates a browser busy for a few seconds: an unready
		// leased cell becomes evictable (the PDB lets unhealthy pods go), so
		// it must not flap under load. A dead CDP endpoint drops the cell from
		// the idle set within about 9s.
		ReadinessProbe: cdpProbe(3, 3, 3),
		// Liveness restarts a hung browser after about a minute.
		LivenessProbe: cdpProbe(10, 5, 6),
		VolumeMounts: []corev1.VolumeMount{
			{Name: configVolume, MountPath: "/config"},
			{Name: shmVolume, MountPath: "/dev/shm"},
		},
		SecurityContext: cellContainerSecurityContext(),
	}
	for _, p := range cellPorts {
		c.Ports = append(c.Ports, corev1.ContainerPort{Name: p.name, ContainerPort: p.port, Protocol: corev1.ProtocolTCP})
	}
	if cell.Resources != nil {
		c.Resources = *cell.Resources
	}
	return c
}

func cdpProbe(periodSeconds, timeoutSeconds, failureThreshold int32) *corev1.Probe {
	return &corev1.Probe{
		ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
			Path: "/json/version",
			Port: intstr.FromString("cdp"),
		}},
		PeriodSeconds:    periodSeconds,
		TimeoutSeconds:   timeoutSeconds,
		FailureThreshold: failureThreshold,
	}
}

// cellEnv puts POD_NAME first so SUBFOLDER can expand it: the gateway proxies
// the cell's desktop at /desktop/<cell>/. Pool env entries replace the
// operator's user defaults of the same name; the CRD rejects the rest.
func cellEnv(cell *chromecellv1alpha1.CellSpec) []corev1.EnvVar {
	env := make([]corev1.EnvVar, 0, 6+len(cell.Env))
	env = append(env,
		corev1.EnvVar{Name: "POD_NAME", ValueFrom: &corev1.EnvVarSource{
			FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.name"},
		}},
		corev1.EnvVar{Name: "SUBFOLDER", Value: "/desktop/$(POD_NAME)/"},
		chromeSandboxEnv(cell.ChromeSandbox),
		// Without a profile volume every browser start begins from a clean
		// profile, even when Chrome restarts inside a running cell.
		corev1.EnvVar{Name: "CHROME_EPHEMERAL_PROFILE", Value: boolEnv(cell.Profile == nil)},
	)
	for _, d := range cellUserEnv() {
		if !hasEnv(cell.Env, d.Name) {
			env = append(env, d)
		}
	}
	return append(env, cell.Env...)
}

func hasEnv(env []corev1.EnvVar, name string) bool {
	for i := range env {
		if env[i].Name == name {
			return true
		}
	}
	return false
}

// cellVolumes leaves the persistent profile claim to cellPod: its name is
// per cell.
func cellVolumes(cell *chromecellv1alpha1.CellSpec) []corev1.Volume {
	shm := &corev1.EmptyDirVolumeSource{Medium: corev1.StorageMediumMemory, SizeLimit: cell.ShmSize}
	config := corev1.Volume{Name: configVolume}
	if cell.Profile == nil {
		config.EmptyDir = &corev1.EmptyDirVolumeSource{}
	}
	return []corev1.Volume{{Name: shmVolume, VolumeSource: corev1.VolumeSource{EmptyDir: shm}}, config}
}

// spreadAcrossNodes prefers one cell per node so a node failure takes down as
// few sessions as possible, without blocking scheduling on small clusters.
func spreadAcrossNodes(poolName string) *corev1.Affinity {
	return &corev1.Affinity{PodAntiAffinity: &corev1.PodAntiAffinity{
		PreferredDuringSchedulingIgnoredDuringExecution: []corev1.WeightedPodAffinityTerm{{
			Weight: 100,
			PodAffinityTerm: corev1.PodAffinityTerm{
				TopologyKey:   corev1.LabelHostname,
				LabelSelector: &metav1.LabelSelector{MatchLabels: selectorLabels(poolName)},
			},
		}},
	}}
}
