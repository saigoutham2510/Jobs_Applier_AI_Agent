#!/usr/bin/env bash
export DISPLAY=:1
pgrep -x Xvfb >/dev/null || (Xvfb :1 -screen 0 1440x900x24 >/tmp/xvfb.log 2>&1 &)
sleep 1
pgrep -x fluxbox >/dev/null || (fluxbox >/tmp/fluxbox.log 2>&1 &)
pgrep -x x11vnc >/dev/null || (x11vnc -display :1 -nopw -forever -shared -rfbport 5900 >/tmp/x11vnc.log 2>&1 &)
pgrep -f websockify >/dev/null || (websockify --web=/usr/share/novnc/ 6080 localhost:5900 >/tmp/novnc.log 2>&1 &)
grep -q 'DISPLAY=:1' ~/.bashrc || echo 'export DISPLAY=:1' >> ~/.bashrc
echo "Desktop ready: Ports tab -> 6080 -> /vnc.html. Then run: bash my_profile/run_aihawk.sh"
