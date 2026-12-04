package controller

import (
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

const (
	appName     = "chrome-cell"
	managedBy   = "chrome-cell-operator"
	uiHTTPPort  = 3000
	uiHTTPSPort = 3001
	cdpPort     = 9223
)

// cellSelectorLabels identify the cells in one pool. They are used in
// immutable selectors, so they must stay stable for the life of the pool.
func cellSelectorLabels(pool *chromecellv1alpha1.BrowserPool) map[string]string {
	return map[string]string{
		"app.kubernetes.io/name":     appName,
		"app.kubernetes.io/instance": pool.Name,
	}
}

// cellLabels are the selector labels plus informational labels. Use these on
// the pod template, never in a selector: selectors are immutable.
func cellLabels(pool *chromecellv1alpha1.BrowserPool) map[string]string {
	labels := cellSelectorLabels(pool)
	labels["app.kubernetes.io/managed-by"] = managedBy
	return labels
}

// desiredHeadlessService gives each cell a stable DNS name:
// <pool>-<ordinal>.<pool>.<namespace>.svc.cluster.local.
func desiredHeadlessService(pool *chromecellv1alpha1.BrowserPool) *corev1.Service {
	return &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name:      pool.Name,
			Namespace: pool.Namespace,
		},
		Spec: corev1.ServiceSpec{
			ClusterIP:                corev1.ClusterIPNone,
			PublishNotReadyAddresses: true,
			Selector:                 cellSelectorLabels(pool),
			Ports: []corev1.ServicePort{
				{Name: "ui-http", Port: uiHTTPPort, TargetPort: intstr.FromString("ui-http"), Protocol: corev1.ProtocolTCP},
				{Name: "ui-https", Port: uiHTTPSPort, TargetPort: intstr.FromString("ui-https"), Protocol: corev1.ProtocolTCP},
				{Name: "cdp", Port: cdpPort, TargetPort: intstr.FromString("cdp"), Protocol: corev1.ProtocolTCP},
			},
		},
	}
}

// desiredStatefulSet runs one pod per cell. StatefulSet gives stable names,
// ordered identity, and a PVC per ordinal once we add profile storage.
func desiredStatefulSet(pool *chromecellv1alpha1.BrowserPool) *appsv1.StatefulSet {
	selectorLabels := cellSelectorLabels(pool)
	podLabels := cellLabels(pool)
	return &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{
			Name:      pool.Name,
			Namespace: pool.Namespace,
		},
		Spec: appsv1.StatefulSetSpec{
			Replicas:            ptr.To(pool.Spec.Replicas),
			ServiceName:         pool.Name,
			PodManagementPolicy: appsv1.ParallelPodManagement,
			Selector:            &metav1.LabelSelector{MatchLabels: selectorLabels},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: podLabels},
				Spec: corev1.PodSpec{
					Containers: []corev1.Container{{
						Name:  "chrome",
						Image: pool.Spec.Cell.Image,
						Ports: []corev1.ContainerPort{
							{Name: "ui-http", ContainerPort: uiHTTPPort, Protocol: corev1.ProtocolTCP},
							{Name: "ui-https", ContainerPort: uiHTTPSPort, Protocol: corev1.ProtocolTCP},
							{Name: "cdp", ContainerPort: cdpPort, Protocol: corev1.ProtocolTCP},
						},
					}},
				},
			},
		},
	}
}
