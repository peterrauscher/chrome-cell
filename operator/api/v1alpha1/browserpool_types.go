package v1alpha1

import (
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
)

// Defaults the API server applies through the markers below. The controller
// falls back to the same values when it reads an object that was never
// defaulted (for example one built in a unit test).
const (
	DefaultReplicas              int32 = 1
	DefaultMinReplicas           int32 = 0
	DefaultMinIdle               int32 = 1
	DefaultScaleDownDelaySeconds int32 = 60
)

// BrowserPoolSpec defines the desired state of a BrowserPool.
type BrowserPoolSpec struct {
	// Replicas is the fixed number of cells. It is ignored when Autoscaling is set.
	// +kubebuilder:default=1
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=1000
	// +optional
	Replicas *int32 `json:"replicas,omitempty"`

	// Autoscaling sizes the pool from its leases instead of Replicas:
	// target = clamp(leased + minIdle, minReplicas, maxReplicas).
	// +optional
	Autoscaling *AutoscalingSpec `json:"autoscaling,omitempty"`

	// Cell configures every cell in the pool.
	// +required
	Cell CellSpec `json:"cell"`
}

// AutoscalingSpec sizes the pool from the number of leased cells.
// +kubebuilder:validation:XValidation:rule="!has(self.minReplicas) || self.minReplicas <= self.maxReplicas",message="minReplicas must not exceed maxReplicas"
type AutoscalingSpec struct {
	// MinReplicas is the smallest pool size.
	// +kubebuilder:default=0
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=1000
	// +optional
	MinReplicas *int32 `json:"minReplicas,omitempty"`

	// MaxReplicas is the largest pool size.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=1000
	// +required
	MaxReplicas int32 `json:"maxReplicas"`

	// MinIdle is the number of warm idle cells kept beyond the leased ones.
	// At least 1: with none, the target is only the leased count and the pool
	// could never grow to give a new session a cell.
	// +kubebuilder:default=1
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=1000
	// +optional
	MinIdle *int32 `json:"minIdle,omitempty"`

	// ScaleDownDelaySeconds is how long the target must stay below the desired
	// size before the pool shrinks. Growth is never delayed.
	// +kubebuilder:default=60
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=86400
	// +optional
	ScaleDownDelaySeconds *int32 `json:"scaleDownDelaySeconds,omitempty"`
}

// CellSpec configures the cell pods.
// +kubebuilder:validation:XValidation:rule="has(self.profile) == has(oldSelf.profile) && (!has(self.profile) || self.profile == oldSelf.profile)",message="profile is immutable: existing cells keep their volumes"
type CellSpec struct {
	// Image is the cell container image.
	// +kubebuilder:validation:MinLength=1
	// +required
	Image string `json:"image"`

	// ImagePullPolicy for the cell container.
	// +kubebuilder:default=IfNotPresent
	// +kubebuilder:validation:Enum=Always;Never;IfNotPresent
	// +optional
	ImagePullPolicy corev1.PullPolicy `json:"imagePullPolicy,omitempty"`

	// ImagePullSecrets for the cell pods.
	// +listType=atomic
	// +optional
	ImagePullSecrets []corev1.LocalObjectReference `json:"imagePullSecrets,omitempty"`

	// Resources for the cell container. Setting this replaces the whole default.
	// +kubebuilder:default={requests:{cpu:"500m",memory:"2Gi"},limits:{cpu:"2",memory:"4Gi"}}
	// +optional
	Resources *corev1.ResourceRequirements `json:"resources,omitempty"`

	// Env adds environment variables to the cell container (LAUNCH_URL, TZ,
	// CHROME_FLAGS, ...). An entry replaces an operator default of the same name
	// (PUID, PGID). Names the platform owns are rejected: the operator sets them,
	// the gateway, probes, Service and NetworkPolicy depend on their fixed
	// values, or (PASSWORD, CUSTOM_USER) they turn on basic auth in the desktop,
	// which the gateway's proxy cannot answer. A valueFrom entry names exactly
	// one source and no literal value.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=100
	// +kubebuilder:validation:XValidation:rule="self.all(e, !(e.name in ['POD_NAME', 'SUBFOLDER', 'CHROME_SANDBOX', 'CHROME_EPHEMERAL_PROFILE', 'CHROME_PROFILE_DIR', 'CDP_PORT', 'CDP_PROXY_PORT', 'CUSTOM_PORT', 'CUSTOM_HTTPS_PORT', 'PASSWORD', 'CUSTOM_USER']))",message="POD_NAME, SUBFOLDER, CHROME_SANDBOX, CHROME_EPHEMERAL_PROFILE, CHROME_PROFILE_DIR, CDP_PORT, CDP_PROXY_PORT, CUSTOM_PORT, CUSTOM_HTTPS_PORT, PASSWORD and CUSTOM_USER are owned by the platform; use chromeSandbox and profile instead"
	// +kubebuilder:validation:XValidation:rule="self.all(e, !has(e.valueFrom) || ((!has(e.value) || e.value == '') && [has(e.valueFrom.fieldRef), has(e.valueFrom.resourceFieldRef), has(e.valueFrom.configMapKeyRef), has(e.valueFrom.secretKeyRef), has(e.valueFrom.fileKeyRef)].exists_one(s, s)))",message="a valueFrom entry needs exactly one source and no value"
	// +optional
	Env []corev1.EnvVar `json:"env,omitempty"`

	// ChromeSandbox turns on Chrome's own sandbox (CHROME_SANDBOX=1). Chrome
	// then creates user namespaces, so the cells run with seccomp Unconfined
	// and the nodes must allow unprivileged user namespaces. Unconfined seccomp
	// needs a namespace whose Pod Security level is "privileged"; the shipped
	// chrome-cell namespace enforces "baseline" and rejects such cells until you
	// relabel it. Off, the container is the sandbox and the cells meet baseline.
	// +kubebuilder:default=false
	// +optional
	ChromeSandbox bool `json:"chromeSandbox,omitempty"`

	// ShmSize is the size of the memory-backed /dev/shm.
	// +kubebuilder:default="1Gi"
	// +optional
	ShmSize *resource.Quantity `json:"shmSize,omitempty"`

	// Profile gives every cell a PersistentVolumeClaim config-<cell> at /config.
	// The claim outlives the cell and the pool, so a cell recreated after a
	// session (or a pool recreated under the same name) gets its profile back.
	// The operator never deletes these claims; deleting the namespace does
	// (kubectl delete -k config/default deletes namespace chrome-cell). Unset,
	// /config is an emptyDir and the profile is wiped before every browser
	// start. Immutable.
	//
	// A cell's ordinal is its profile's identity, so a persistent pool keeps
	// ordinals 0..N-1: it shrinks from the highest ordinal down and stops at
	// the first leased cell, never removing a lower one to get around it. A
	// shrinking persistent pool may therefore stay larger until its top cells
	// are released.
	// +optional
	Profile *ProfileSpec `json:"profile,omitempty"`

	// RuntimeClassName runs the cells under another container runtime (gvisor, kata, ...).
	// +optional
	RuntimeClassName *string `json:"runtimeClassName,omitempty"`

	// NodeSelector constrains the nodes the cells run on.
	// +optional
	NodeSelector map[string]string `json:"nodeSelector,omitempty"`

	// Tolerations for the cell pods.
	// +listType=atomic
	// +optional
	Tolerations []corev1.Toleration `json:"tolerations,omitempty"`
}

// ProfileSpec configures the per-cell profile volume.
type ProfileSpec struct {
	// Size of each cell's PersistentVolumeClaim. Must be positive.
	// +kubebuilder:default="5Gi"
	// +kubebuilder:validation:XValidation:rule="type(self) == int ? self > 0 : quantity(self).isGreaterThan(quantity('0'))",message="size must be positive"
	// +optional
	Size *resource.Quantity `json:"size,omitempty"`

	// StorageClassName for the claims. Unset uses the cluster default.
	// +optional
	StorageClassName *string `json:"storageClassName,omitempty"`
}

// BrowserPoolStatus defines the observed state of a BrowserPool. The counts
// are always serialized, zero included.
type BrowserPoolStatus struct {
	// DesiredReplicas is the pool size the operator converges to: the target,
	// held up while a scale-down waits out its delay.
	// +optional
	DesiredReplicas int32 `json:"desiredReplicas"`

	// Replicas is the number of cell pods that exist and are not terminating.
	// +optional
	Replicas int32 `json:"replicas"`

	// ReadyReplicas is the number of cells whose CDP endpoint answers.
	// +optional
	ReadyReplicas int32 `json:"readyReplicas"`

	// IdleReplicas is the number of cells a session can lease right now.
	// +optional
	IdleReplicas int32 `json:"idleReplicas"`

	// LeasedReplicas is the number of cells held by a session.
	// +optional
	LeasedReplicas int32 `json:"leasedReplicas"`

	// Selector is the label selector of the pool's cells, for the scale subresource.
	// +optional
	Selector string `json:"selector,omitempty"`

	// ScaleDown is the pending scale-down. It lives in status so the delay
	// survives operator restarts.
	// +optional
	ScaleDown *PendingScaleDown `json:"scaleDown,omitempty"`

	// Conditions describe the current state of the pool.
	// +listType=map
	// +listMapKey=type
	// +optional
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}

// PendingScaleDown records a target below the desired size.
type PendingScaleDown struct {
	// Since is when the target first dropped below the desired size.
	// Microsecond precision keeps a short delay from expiring early.
	// +required
	Since metav1.MicroTime `json:"since"`

	// Replicas is the highest target seen since then. Once the delay elapses the
	// pool shrinks to it, so a brief dip in demand cannot shrink it further.
	// +required
	Replicas int32 `json:"replicas"`
}

// +kubebuilder:object:root=true
// +kubebuilder:resource:shortName=bpool
// +kubebuilder:subresource:status
// +kubebuilder:subresource:scale:specpath=.spec.replicas,statuspath=.status.replicas,selectorpath=.status.selector
// +kubebuilder:printcolumn:name="Desired",type=integer,JSONPath=`.status.desiredReplicas`
// +kubebuilder:printcolumn:name="Ready",type=integer,JSONPath=`.status.readyReplicas`
// +kubebuilder:printcolumn:name="Leased",type=integer,JSONPath=`.status.leasedReplicas`
// +kubebuilder:printcolumn:name="Idle",type=integer,JSONPath=`.status.idleReplicas`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`
// +kubebuilder:validation:XValidation:rule="self.metadata.name.size() <= 52 && self.metadata.name.matches('^[a-z]([-a-z0-9]*[a-z0-9])?$')",message="name must be a DNS-1035 label of at most 52 characters: it names the headless Service, the cells and their profile claims"

// BrowserPool is a pool of browser cells that sessions lease through the gateway.
//
// The operator never deletes or replaces a leased cell. A leased cell can
// still go away in four deliberate cases: a liveness-probe restart of a hung
// browser's container; deleting the BrowserPool, which garbage-collects all
// of its cells through owner references, leased ones included; an eviction
// of a leased cell that is not Ready (the PodDisruptionBudget allows unhealthy
// evictions); and involuntary disruptions such as a node failure. The
// profile claims of a persistent pool survive all of these, including the
// deletion of the pool.
type BrowserPool struct {
	metav1.TypeMeta `json:",inline"`

	// metadata is a standard object metadata
	// +optional
	metav1.ObjectMeta `json:"metadata,omitzero"`

	// spec defines the desired state of BrowserPool
	// +required
	Spec BrowserPoolSpec `json:"spec"`

	// status defines the observed state of BrowserPool
	// +optional
	Status BrowserPoolStatus `json:"status,omitzero"`
}

// +kubebuilder:object:root=true

// BrowserPoolList contains a list of BrowserPool.
type BrowserPoolList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitzero"`
	Items           []BrowserPool `json:"items"`
}

func init() {
	SchemeBuilder.Register(func(s *runtime.Scheme) error {
		s.AddKnownTypes(SchemeGroupVersion, &BrowserPool{}, &BrowserPoolList{})
		return nil
	})
}
