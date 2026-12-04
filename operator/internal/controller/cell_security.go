package controller

import (
	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"
)

// The cell's security posture lives in this file. By default a cell meets the
// "baseline" Pod Security level:
//
//   - seccomp RuntimeDefault and no privilege escalation. Chrome runs with its
//     own sandbox off (CHROME_SANDBOX=0); the container is the sandbox.
//   - capabilities: drop ALL, add back only what the image's s6-overlay init
//     needs to prepare /config and drop from root to the in-image user.
//   - fsGroup and PUID/PGID 1000: the in-image user that owns /config, so a
//     profile volume is writable by Chrome.
//
// spec.cell.chromeSandbox turns Chrome's sandbox on instead. Chrome then
// creates user namespaces, which the runtime's default seccomp profile blocks,
// so those cells run seccomp Unconfined.
const cellUID = "1000"

var cellCapabilities = []corev1.Capability{
	"CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE", "FOWNER", "KILL", "NET_BIND_SERVICE",
}

func cellPodSecurityContext(chromeSandbox bool) *corev1.PodSecurityContext {
	seccomp := corev1.SeccompProfileTypeRuntimeDefault
	if chromeSandbox {
		seccomp = corev1.SeccompProfileTypeUnconfined
	}
	return &corev1.PodSecurityContext{
		FSGroup: ptr.To[int64](1000),
		// Every session ends by recreating the pod; a recursive chown of a
		// large persistent profile on each start would delay the cell.
		FSGroupChangePolicy: new(corev1.FSGroupChangeOnRootMismatch),
		SeccompProfile:      &corev1.SeccompProfile{Type: seccomp},
	}
}

func cellContainerSecurityContext() *corev1.SecurityContext {
	return &corev1.SecurityContext{
		AllowPrivilegeEscalation: new(false),
		Capabilities: &corev1.Capabilities{
			Drop: []corev1.Capability{"ALL"},
			Add:  cellCapabilities,
		},
	}
}

// chromeSandboxEnv states the sandbox setting explicitly so the pod always
// shows it. The CRD forbids CHROME_SANDBOX in spec.cell.env.
func chromeSandboxEnv(chromeSandbox bool) corev1.EnvVar {
	return corev1.EnvVar{Name: "CHROME_SANDBOX", Value: boolEnv(chromeSandbox)}
}

// cellUserEnv sets the in-image user. Pool env entries of the same name win.
func cellUserEnv() []corev1.EnvVar {
	return []corev1.EnvVar{{Name: "PUID", Value: cellUID}, {Name: "PGID", Value: cellUID}}
}

func boolEnv(b bool) string {
	if b {
		return "1"
	}
	return "0"
}
