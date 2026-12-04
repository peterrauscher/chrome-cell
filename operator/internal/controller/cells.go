package controller

import (
	"slices"
	"strconv"
	"strings"

	corev1 "k8s.io/api/core/v1"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// cells maps an ordinal to the pod currently holding that name.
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

// ordinals returns the occupied ordinals in ascending order.
func (c cells) ordinals() []int32 {
	out := make([]int32, 0, len(c))
	for ordinal := range c {
		out = append(out, ordinal)
	}
	slices.Sort(out)
	return out
}

func cellOrdinal(poolName, podName string) (int32, bool) {
	suffix, ok := strings.CutPrefix(podName, poolName+"-")
	if !ok || suffix == "" || (len(suffix) > 1 && suffix[0] == '0') {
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

// isTerminating pods are gone for every purpose except holding their name.
func isTerminating(pod *corev1.Pod) bool {
	return pod.DeletionTimestamp != nil
}

// isLeased checks presence only: an expired lease still holds the cell until
// the gateway reaps it.
func isLeased(pod *corev1.Pod) bool {
	_, ok := pod.Annotations[chromecellv1alpha1.AnnotationLease]
	return ok
}

// isFinished pods never run again: the kubelet does not restart a pod that
// reached a terminal phase (for example after an eviction).
func isFinished(pod *corev1.Pod) bool {
	return pod.Status.Phase == corev1.PodFailed || pod.Status.Phase == corev1.PodSucceeded
}

func isReady(pod *corev1.Pod) bool {
	for _, c := range pod.Status.Conditions {
		if c.Type == corev1.PodReady {
			return c.Status == corev1.ConditionTrue
		}
	}
	return false
}

// isIdle is the contract's definition of a cell a session can lease.
func isIdle(pod *corev1.Pod) bool {
	return pod.Status.Phase == corev1.PodRunning && pod.Status.PodIP != "" && isReady(pod) &&
		!isTerminating(pod) && !isLeased(pod)
}

// cellCounts summarises the pool for status and autoscaling. Terminating
// pods are not counted.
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
