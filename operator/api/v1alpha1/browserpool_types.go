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
	// +kubebuilder:default=1
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=1000
	// +optional
	MinIdle *int32 `json:"minIdle,omitempty"`

	// ScaleDownDelaySeconds is how long the target must stay below the current
	// size before the pool shrinks. Growth is never delayed.
	// +kubebuilder:default=60
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=86400
	// +optional
	ScaleDownDelaySeconds *int32 `json:"scaleDownDelaySeconds,omitempty"`
}

// CellSpec configures the cell pods.
// +kubebuilder:validation:XValidation:rule="has(self.profile) == has(oldSelf.profile) && (!has(self.profile) || self.profile == oldSelf.profile)",message="profile is immutable: StatefulSet volumeClaimTemplates cannot change after creation"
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

	// Env adds environment variables to the cell container (LAUNCH_URL, TZ, CHROME_FLAGS, ...).
	// An entry replaces an operator default of the same name. POD_NAME and
	// SUBFOLDER are reserved because the gateway depends on them; CHROME_SANDBOX
	// is set through ChromeSandbox. A literal value must not be empty (the
	// image's init drops empty variables and Chrome then fails to start), except
	// for CHROME_FLAGS.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:XValidation:rule="self.all(e, !(e.name in ['POD_NAME', 'SUBFOLDER', 'CHROME_SANDBOX']))",message="POD_NAME, SUBFOLDER and CHROME_SANDBOX are set by the operator; use chromeSandbox for the sandbox"
	// +kubebuilder:validation:XValidation:rule="self.all(e, has(e.valueFrom) || e.name == 'CHROME_FLAGS' || (has(e.value) && e.value != ''))",message="env entries need a non-empty value or a valueFrom; only CHROME_FLAGS may be empty"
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

	// Profile gives every cell a PersistentVolumeClaim at /config and makes the
	// gateway keep the cell (and its profile) when a session ends. Unset, /config
	// is an emptyDir and the gateway deletes the pod after each session, so every
	// session starts from a clean profile. Immutable.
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
	// Size of each cell's PersistentVolumeClaim.
	// +kubebuilder:default="5Gi"
	// +optional
	Size *resource.Quantity `json:"size,omitempty"`

	// StorageClassName for the claims. Unset uses the cluster default.
	// +optional
	StorageClassName *string `json:"storageClassName,omitempty"`
}

// BrowserPoolStatus defines the observed state of a BrowserPool.
type BrowserPoolStatus struct {
	// DesiredReplicas is the pool size the operator is converging to.
	// +optional
	DesiredReplicas int32 `json:"desiredReplicas,omitempty"`

	// Replicas is the number of cell pods that exist and are not terminating.
	// +optional
	Replicas int32 `json:"replicas,omitempty"`

	// ReadyReplicas is the number of cells whose CDP endpoint answers.
	// +optional
	ReadyReplicas int32 `json:"readyReplicas,omitempty"`

	// IdleReplicas is the number of cells a session can lease right now.
	// +optional
	IdleReplicas int32 `json:"idleReplicas,omitempty"`

	// LeasedReplicas is the number of cells held by a session.
	// +optional
	LeasedReplicas int32 `json:"leasedReplicas,omitempty"`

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

// PendingScaleDown records a target below the current size.
type PendingScaleDown struct {
	// Since is when the target first dropped below the current size.
	// +required
	Since metav1.Time `json:"since"`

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
// +kubebuilder:validation:XValidation:rule="self.metadata.name.size() <= 52 && self.metadata.name.matches('^[a-z]([-a-z0-9]*[a-z0-9])?$')",message="name must be a DNS-1035 label of at most 52 characters: it names the StatefulSet, its pods and the headless Service"

// BrowserPool is a pool of browser cells that sessions lease through the gateway.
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
