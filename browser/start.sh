#!/usr/bin/env bash
set -euo pipefail
: "${VNC_PASSWORD:?set VNC_PASSWORD}"
mkdir -p ~/.vnc && x11vnc -storepasswd "$VNC_PASSWORD" ~/.vnc/passwd >/dev/null

# Left behind by an unclean stop; this container is the only user of both.
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 /profile/Singleton{Lock,Socket,Cookie}

Xvfb :99 -screen 0 1366x900x24 -nolisten tcp &
sleep 1
fluxbox >/dev/null 2>&1 &
# Chromium only binds CDP to 127.0.0.1, so socat republishes it on the container network.
chromium --user-data-dir=/profile --remote-debugging-port=9223 --remote-allow-origins='*' \
         --no-first-run --no-default-browser-check --start-maximized about:blank &   # errors go to `docker compose logs browser`
chromium_pid=$!
socat TCP-LISTEN:9222,fork,reuseaddr TCP:127.0.0.1:9223 &
x11vnc -display :99 -forever -shared -rfbauth ~/.vnc/passwd -rfbport 5900 -localhost -quiet &
websockify --web /usr/share/novnc 6080 localhost:5900 &

# Close Chromium cleanly on `docker stop`, so it saves its session.
trap 'kill "$chromium_pid" 2>/dev/null || true; wait "$chromium_pid" || true; exit 0' TERM INT
# If Chromium or noVNC dies, stop: Docker restarts the container instead of leaving an empty desktop.
status=0; wait -n "$chromium_pid" "$!" || status=$?
echo "Chromium or noVNC exited (status $status); stopping the browser container" >&2
exit 1
