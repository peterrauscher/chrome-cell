package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
)

// BrowserPoolSpec defines the desired state of a BrowserPool.
type BrowserPoolSpec struct {
	// Replicas is the number of browser cells to run.
	// +kubebuilder:default=1
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=50
	// +optional
	Replicas int32 `json:"replicas,omitempty"`

	// Cell contains the configuration shared by every cell in the pool.
	// +required
	Cell CellSpec `json:"cell"`
}

// CellSpec is the per-cell configuration.
type CellSpec struct {
	// Image is the container image for a cell.
	// +kubebuilder:validation:MinLength=1
	// +required
	Image string `json:"image"`
}

// BrowserPoolStatus defines the observed state of a BrowserPool.
type BrowserPoolStatus struct {
	// ReadyReplicas is the number of cells that are ready.
	// +optional
	ReadyReplicas int32 `json:"readyReplicas,omitempty"`

	// Selector is a label selector matching the cells in this pool.
	// It is used by the scale subresource.
	// +optional
	Selector string `json:"selector,omitempty"`

	// Conditions describe the current state of the pool.
	// +listType=map
	// +listMapKey=type
	// +optional
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:resource:shortName=bpool
// +kubebuilder:subresource:status
// +kubebuilder:subresource:scale:specpath=.spec.replicas,statuspath=.status.readyReplicas,selectorpath=.status.selector
// +kubebuilder:printcolumn:name="Ready",type=integer,JSONPath=`.status.readyReplicas`
// +kubebuilder:printcolumn:name="Desired",type=integer,JSONPath=`.spec.replicas`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`

// BrowserPool is the Schema for the browserpools API.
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
