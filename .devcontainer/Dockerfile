FROM mcr.microsoft.com/devcontainers/python:1-3.12-bookworm
# Remove expired Yarn apt repo (fixes NO_PUBKEY 62D54FD4003F6525), add desktop + Firefox libs AIHawk needs
RUN rm -f /etc/apt/sources.list.d/yarn.list \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       xvfb fluxbox x11vnc novnc websockify dbus-x11 xterm \
       libgtk-3-0 libasound2 libx11-xcb1 libdbus-glib-1-2 libxtst6 \
    && rm -rf /var/lib/apt/lists/*
