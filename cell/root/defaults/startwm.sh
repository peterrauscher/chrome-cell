#!/bin/bash
# The base image's session runs openbox-session, which executes /config/.config/openbox/autostart:
# a file copied from the image only on first boot and then persisted with the profile volume.
# The browser is an s6 service (svc-chrome), so the session needs a window manager and nothing
# else; plain openbox skips the autostart, and a stale persisted copy cannot start a second
# browser on the same profile.
exec /usr/bin/openbox
