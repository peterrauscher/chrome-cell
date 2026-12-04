# syntax=docker/dockerfile:1
# chrome-cell: headed Chrome in a KasmVNC desktop, persistent profile under /config, CDP bound to
# loopback and forwarded to the network on 9223.
#
# Debian is the base because it ships a real, security-maintained Chromium deb for arm64 (Ubuntu
# only has a snap) and Google's Chrome deb installs on it for amd64. The tag is LinuxServer's
# immutable version tag: the kasmvnc base family is no longer rebuilt upstream, so this image
# applies Debian's security updates itself.
FROM ghcr.io/linuxserver/baseimage-kasmvnc:debianbookworm-876361b9-ls121

ARG TARGETARCH

# The base's docker and nodesource apt repos are dropped: nothing here installs from them, and a
# third-party repo going away must not break `apt-get update` (the jammy base failed exactly so).
# The Chrome deb's postinst rewrites its own repo entry and key at the same paths used here.
# Upgrades keep config files the base modified (e.g. openbox's rc.xml) instead of prompting.
RUN set -eux; \
    export DEBIAN_FRONTEND=noninteractive; \
    rm -f /etc/apt/sources.list.d/docker.list /etc/apt/sources.list.d/nodesource.list \
      /usr/share/keyrings/docker.asc /usr/share/keyrings/nodesource.gpg; \
    case "${TARGETARCH}" in \
      amd64) \
        curl -fsSL https://dl.google.com/linux/linux_signing_key.pub \
          | gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg; \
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
    ln -s "${browser_bin}" /usr/local/bin/chrome-bin; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/* /var/log/apt /var/log/dpkg.log

COPY root/ /

# Defaults for the knobs the cell reads. CHROME_FLAGS (extra Chrome switches) defaults to empty:
# s6 drops empty variables anyway, so it is not declared here.
ENV TITLE=chrome-cell \
    CHROME_PROFILE_DIR=/config/chrome \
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

HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --start-interval=1s \
  CMD curl -fsS -o /dev/null "http://127.0.0.1:${CDP_PROXY_PORT}/json/version" || exit 1
