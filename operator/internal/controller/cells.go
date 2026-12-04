package controller

import (
	"strconv"
	"strings"

	corev1 "k8s.io/api/core/v1"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// cells maps a StatefulSet ordinal to the pod currently holding it.
type cells map[int32]*corev1.Pod

// indexCells keys a pool's pods by ordinal. Pods whose name is not
// <pool>-<ordinal> are not cells of this pool and are skipped.
func indexCells(poolName string, pods []corev1.Pod) cells {
	byOrdinal := make(cells, len(pods))
	for i := range pods {
		if ordinal, ok := cellOrdinal(poolName, pods[i].Name); ok {
			byOrdinal[ordinal] = &pods[i]
		}
	}
	return byOrdinal
}

func cellOrdinal(poolName, podName string) (int32, bool) {
	suffix, ok := strings.CutPrefix(podName, poolName+"-")
	if !ok {
		return 0, false
	}
	ordinal, err := strconv.ParseInt(suffix, 10, 32)
	if err != nil || ordinal < 0 {
		return 0, false
	}
	return int32(ordinal), true
}

func cellName(poolName string, ordinal int32) string {
	return poolName + "-" + strconv.FormatInt(int64(ordinal), 10)
}

func isTerminating(pod *corev1.Pod) bool {
	return pod.DeletionTimestamp != nil
}

// isLeased checks presence only: an expired lease still holds the cell until
// the gateway reaps it.
func isLeased(pod *corev1.Pod) bool {
	_, ok := pod.Annotations[chromecellv1alpha1.AnnotationLease]
	return ok
}

func isDraining(pod *corev1.Pod) bool {
	return pod.Annotations[chromecellv1alpha1.AnnotationDraining] == chromecellv1alpha1.DrainingTrue
}

func isReady(pod *corev1.Pod) bool {
	for _, c := range pod.Status.Conditions {
		if c.Type == corev1.PodReady {
			return c.Status == corev1.ConditionTrue
		}
	}
	return false
}

func isIdle(pod *corev1.Pod) bool {
	return isReady(pod) && !isTerminating(pod) && !isLeased(pod) && !isDraining(pod)
}

// isRemovable reports whether the StatefulSet may drop the pod's ordinal
// without killing a session: it is already going away, or it is drained and
// unleased. The gateway never leases a draining pod, so a drained pod stays
// removable until the operator clears the annotation.
func isRemovable(pod *corev1.Pod) bool {
	return pod == nil || isTerminating(pod) || (isDraining(pod) && !isLeased(pod))
}

// cellCounts summarises the pool for status and autoscaling.
type cellCounts struct {
	replicas, ready, idle, leased int32
}

func countCells(c cells) cellCounts {
	var n cellCounts
	for _, pod := range c {
		if isTerminating(pod) {
			continue
		}
		n.replicas++
		if isReady(pod) {
			n.ready++
		}
		if isLeased(pod) {
			n.leased++
		}
		if isIdle(pod) {
			n.idle++
		}
	}
	return n
}
