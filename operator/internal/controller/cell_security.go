package controller

import (
	corev1 "k8s.io/api/core/v1"
	corev1ac "k8s.io/client-go/applyconfigurations/core/v1"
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

func cellPodSecurityContext(chromeSandbox bool) *corev1ac.PodSecurityContextApplyConfiguration {
	seccomp := corev1.SeccompProfileTypeRuntimeDefault
	if chromeSandbox {
		seccomp = corev1.SeccompProfileTypeUnconfined
	}
	return corev1ac.PodSecurityContext().
		WithFSGroup(1000).
		WithSeccompProfile(corev1ac.SeccompProfile().WithType(seccomp))
}

func cellContainerSecurityContext() *corev1ac.SecurityContextApplyConfiguration {
	return corev1ac.SecurityContext().
		WithAllowPrivilegeEscalation(false).
		WithCapabilities(corev1ac.Capabilities().
			WithDrop("ALL").
			WithAdd(cellCapabilities...))
}

// chromeSandboxEnv states the sandbox setting explicitly so the pod template
// always shows it. The CRD forbids CHROME_SANDBOX in spec.cell.env.
func chromeSandboxEnv(chromeSandbox bool) *corev1ac.EnvVarApplyConfiguration {
	value := "0"
	if chromeSandbox {
		value = "1"
	}
	return corev1ac.EnvVar().WithName("CHROME_SANDBOX").WithValue(value)
}

// cellUserEnv sets the in-image user. Pool env entries of the same name win.
func cellUserEnv() []*corev1ac.EnvVarApplyConfiguration {
	return []*corev1ac.EnvVarApplyConfiguration{
		corev1ac.EnvVar().WithName("PUID").WithValue(cellUID),
		corev1ac.EnvVar().WithName("PGID").WithValue(cellUID),
	}
}
