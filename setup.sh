#!/usr/bin/env bash
# Install this midscroll fork on Arch/CachyOS (run with sudo).
set -euo pipefail
cd "$(dirname "$0")"
[ "$EUID" -eq 0 ] || exec sudo "$0" "$@"

install -Dm755 midscroll.py /usr/bin/midscroll
install -Dm755 midscroll-overlay.py /usr/bin/midscroll-overlay
install -Dm755 midscroll-settings.py /usr/bin/midscroll-settings
install -Dm755 midscroll-apply.py /usr/bin/midscroll-apply
install -Dm644 io.github.gnhen.midscroll.Settings.desktop \
    /usr/share/applications/io.github.gnhen.midscroll.Settings.desktop
install -Dm644 io.github.gnhen.midscroll.policy \
    /usr/share/polkit-1/actions/io.github.gnhen.midscroll.policy
install -Dm644 systemd/midscroll.service /etc/systemd/system/midscroll.service
install -Dm644 systemd/midscroll-overlay.service \
    /usr/lib/systemd/user/midscroll-overlay.service
install -Dm644 icons/move-vertical.svg /usr/share/midscroll/move-vertical.svg
install -Dm644 icons/move-vertical.svg \
    /usr/share/icons/hicolor/scalable/apps/midscroll.svg
[ -f /etc/midscroll.conf ] || install -Dm644 midscroll.conf /etc/midscroll.conf

systemctl daemon-reload
systemctl enable --now midscroll.service
systemctl --global enable midscroll-overlay.service

if [ -n "${SUDO_USER:-}" ]; then
    runuser -u "$SUDO_USER" -- python3 "$(pwd)/make-blank-theme.py" || true
    uid=$(id -u "$SUDO_USER")
    runuser -u "$SUDO_USER" -- env XDG_RUNTIME_DIR="/run/user/$uid" \
        systemctl --user daemon-reload || true
    runuser -u "$SUDO_USER" -- env XDG_RUNTIME_DIR="/run/user/$uid" \
        systemctl --user restart midscroll-overlay.service || true
fi

echo "midscroll installed. Edit /etc/midscroll.conf, then:"
echo "  sudo systemctl restart midscroll"
echo
echo "Dependencies (Arch): python-evdev python-gobject python-cairo gtk4"
echo "  gtk4-layer-shell librsvg polkit kdotool (AUR)"
