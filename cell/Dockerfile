# syntax=docker/dockerfile:1
# chrome-cell: headed Chrome in a KasmVNC desktop, persistent profile under /config, CDP bound to
# loopback and forwarded to the network on 9223.
#
# Debian is the base because it ships a real, security-maintained Chromium deb for arm64 (Ubuntu
# only has a snap) and Google's Chrome deb installs on it for amd64. The kasmvnc base family is
# no longer rebuilt upstream: the base is pinned by digest (the tag is for readers), and this
# image applies Debian's security updates itself.
FROM ghcr.io/linuxserver/baseimage-kasmvnc:debianbookworm-876361b9-ls121@sha256:c6129530811450448ab760064b27e111fb3351fc3222af652f605a48eb518ed7

ARG TARGETARCH

# The base's docker and nodesource apt repos are dropped: nothing here installs from them, and a
# third-party repo going away must not break `apt-get update` (the jammy base failed exactly so).
# Google's key file is trusted only if its one primary key is the Linux Packages Signing
# Authority; new signing subkeys under it are expected. The Chrome deb's postinst then rewrites
# its own repo entry and key at the same paths used here.
# Upgrades keep config files the base modified (e.g. openbox's rc.xml) instead of prompting.
#
# Hardening of the base, kept to edits that do not fork its service scripts:
# - sudo is purged and the base's known account passwords (abc:abc, kasm-user:kasm) are locked,
#   so code running as the browser user cannot become root. No base init or service uses sudo.
# - xterm, the only terminal, is purged: the base's openbox menu (persisted in /config by older
#   images) launched it, giving anyone who drives the desktop a shell.
# - cron is purged and its two s6 services leave the boot graph: the cell schedules nothing, and
#   the base's init-crontab-config imported crontabs from /config and /defaults (both writable
#   by abc) into root's crontab.
# - KasmVNC's websocket backend (6901) listens on loopback only; nginx on 3000/3001 is the one
#   way in. This sed and the next must hit exactly the expected lines, so a changed base fails
#   the build instead of silently staying exposed.
# - nginx's TLS pair moves from /config/ssl (abc's) to a root-only directory that
#   init-chrome-cell-harden fills.
# - /defaults moves to a root-owned copy; init-chrome-cell-harden rebuilds /defaults from it on
#   every start, before the base's root init reads it, because the base hands /defaults to abc.
RUN set -eux; \
    export DEBIAN_FRONTEND=noninteractive; \
    rm -f /etc/apt/sources.list.d/docker.list /etc/apt/sources.list.d/nodesource.list \
      /usr/share/keyrings/docker.asc /usr/share/keyrings/nodesource.gpg; \
    case "${TARGETARCH}" in \
      amd64) \
        export GNUPGHOME="$(mktemp -d)"; \
        curl -fsSL https://dl.google.com/linux/linux_signing_key.pub -o "${GNUPGHOME}/google.asc"; \
        primary_keys="$(gpg --show-keys --with-colons "${GNUPGHOME}/google.asc" \
          | awk -F: '$1 == "pub" { want = 1; next } want && $1 == "fpr" { print $10; want = 0 }')"; \
        [ "${primary_keys}" = EB4C1BFD4F042F6DDDCCEC917721F63BD38B4796 ] \
          || { echo "unexpected Google signing key(s): ${primary_keys}" >&2; exit 1; }; \
        gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg "${GNUPGHOME}/google.asc"; \
        rm -rf "${GNUPGHOME}"; \
        unset GNUPGHOME; \
        echo 'deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main' \
          > /etc/apt/sources.list.d/google-chrome.list; \
        browser='google-chrome-stable'; \
        browser_bin=/usr/bin/google-chrome-stable; \
        ;; \
      arm64) \
        browser='chromium chromium-sandbox'; \
        browser_bin=/usr/bin/chromium; \
        mkdir -p /etc/chromium/policies/managed; \
        ln -s /etc/opt/chrome/policies/managed/chrome-cell.json /etc/chromium/policies/managed/; \
        ;; \
      *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    apt-get update; \
    apt-get upgrade -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold; \
    apt-get install -y --no-install-recommends \
      ${browser} \
      fonts-liberation \
      fonts-noto-cjk \
      fonts-noto-color-emoji \
      fonts-noto-core \
      socat; \
    SUDO_FORCE_REMOVE=yes apt-get purge -y sudo xterm cron; \
    passwd -l abc; \
    passwd -l kasm-user; \
    s6=/etc/s6-overlay/s6-rc.d; \
    rm -r "${s6}/svc-cron" "${s6}/init-crontab-config" \
      "${s6}/user/contents.d/svc-cron" "${s6}/user/contents.d/init-crontab-config" \
      "${s6}/init-config-end/dependencies.d/init-crontab-config"; \
    [ "$(grep -c -- '-interface 0.0.0.0' "${s6}/svc-kasmvnc/run")" = 1 ]; \
    sed -i 's/-interface 0\.0\.0\.0/-interface 127.0.0.1/' "${s6}/svc-kasmvnc/run"; \
    [ "$(grep -c '/config/ssl/cert\.' /defaults/default.conf)" = 2 ]; \
    sed -i 's|/config/ssl/cert\.|/etc/chrome-cell/tls/cert.|' /defaults/default.conf; \
    mkdir -p /usr/local/share/chrome-cell; \
    mv /defaults /usr/local/share/chrome-cell/defaults; \
    ln -s "${browser_bin}" /usr/local/bin/chrome-bin; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/* /var/log/apt /var/log/dpkg.log

COPY root/ /

# Defaults for the knobs the cell reads, for `docker inspect` readers. The scripts apply the same
# defaults themselves because s6 drops empty variables. CHROME_FLAGS defaults to empty.
ENV TITLE=chrome-cell \
    CHROME_PROFILE_DIR=/config/chrome \
    CHROME_EPHEMERAL_PROFILE=0 \
    CDP_PORT=9222 \
    CDP_PROXY_PORT=9223 \
    LAUNCH_URL=about:blank \
    CHROME_SANDBOX=0

# On stop, s6 first brings every service down (svc-chrome gets SIGINT, which makes Chrome flush
# cookies and release its profile locks; SIGTERM would take Chrome's fast session-end path and do
# neither). Whatever is left afterwards is unsupervised debris, e.g. the session's dbus-launch,
# which ignores SIGTERM; don't wait the default 3 s for it.
ENV S6_KILL_GRACETIME=500

# 3000/3001 (KasmVNC http/https) come from the base image.
EXPOSE 9223

# Healthy means exactly 200, the same criterion as Kubernetes readiness and the gateway.
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --start-interval=1s \
  CMD [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:${CDP_PROXY_PORT:-9223}/json/version")" = 200 ]
