#!/bin/bash
# fan-setup.sh - Install case fan and front LED control for the UGREEN DXP4800 GT.
#
# Downloads the pinned ugreen-nas tool (MIT, no kernel module), checks it
# against a fixed SHA-256, and installs the nazman-fan systemd service. Run by
# build.sh on this model; on an existing install run it once after deploy.sh.
#
# Usage: sudo ./fan-setup.sh          install or update
#        sudo ./fan-setup.sh remove   remove; both fans go to automatic

set -euo pipefail

DEST="/opt/nazman"
TOOL_DIR="/usr/local/lib/nazman"
TOOL="$TOOL_DIR/ugreen-nas"
UNIT="/etc/systemd/system/nazman-fan.service"
VERSION="6.1.0"
ARCHIVE="ugreen-nas-control-$VERSION.tar.xz"
ARCHIVE_SHA256="7e7371885d1c072c7934c88a751e2c0b8f779f70ff5d2a64e6611be5440bbd72"
TOOL_SHA256="483ef3da4761d2b339405a25c98a70f8bce9eac83d7b805ecbbdc895cf922eaa"
URL="https://github.com/ugreen-nas-control/ugreen-nas-control/releases/download/v$VERSION/$ARCHIVE"

if [[ $EUID -ne 0 ]]; then
    echo "ERROR: This script must be run as root (sudo)." >&2
    exit 1
fi

if [[ "${1:-}" == "remove" ]]; then
    systemctl disable --now nazman-fan.service 2>/dev/null || true
    rm -f "$UNIT"
    systemctl daemon-reload
    if [[ -x "$TOOL" ]]; then
        "$TOOL" fan restore
        "$TOOL" led-i2c set disk1,disk2,disk3,disk4 off || true
        "$TOOL" led-i2c apply power 255 255 255 180 on || true
    fi
    rm -f "$TOOL"
    echo "Fan control removed; both fans are on the controller's automatic setting."
    exit 0
fi

if [[ "$(cat /sys/class/dmi/id/product_name 2>/dev/null)" != "DXP4800 GT" ]]; then
    echo "ERROR: fan control supports only the UGREEN DXP4800 GT." >&2
    exit 1
fi
if [[ ! -f "$DEST/nazman/fan_service.py" ]]; then
    echo "ERROR: $DEST/nazman/fan_service.py not found. Run deploy.sh (or build.sh) first." >&2
    exit 1
fi

tool_ok() { echo "$TOOL_SHA256  $1" | sha256sum --check --status >/dev/null 2>&1; }

if ! tool_ok "$TOOL"; then
    echo "Downloading ugreen-nas $VERSION..."
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    curl -fsSL --retry 3 -o "$tmp/$ARCHIVE" "$URL"
    echo "$ARCHIVE_SHA256  $tmp/$ARCHIVE" | sha256sum --check --quiet
    tar -xJf "$tmp/$ARCHIVE" -C "$tmp" --no-same-owner backend/ugreen-nas
    tool_ok "$tmp/backend/ugreen-nas" || { echo "ERROR: ugreen-nas checksum mismatch." >&2; exit 1; }
    install -D -o root -g root -m 755 "$tmp/backend/ugreen-nas" "$TOOL"
fi

cat > "$UNIT" << 'EOF'
[Unit]
Description=NAZMan case fan and front LED control (UGREEN DXP4800 GT)
StartLimitIntervalSec=0

[Service]
Type=notify
WorkingDirectory=/opt/nazman
ExecStart=/opt/nazman/venv/bin/python -m nazman.fan_service
# However the service ends, leave the case fan at full speed.
ExecStopPost=/usr/local/lib/nazman/ugreen-nas fan set case 100
# Amber power light: nothing is watching the disks.
ExecStopPost=-/usr/local/lib/nazman/ugreen-nas led-i2c apply power 255 100 0 180 on
Restart=always
RestartSec=5
WatchdogSec=150
TimeoutStartSec=90
TimeoutStopSec=30
RuntimeDirectory=nazman-fan
NoNewPrivileges=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable nazman-fan.service
systemctl restart nazman-fan.service
echo "Fan control is running. Follow it with: journalctl -u nazman-fan -f"
