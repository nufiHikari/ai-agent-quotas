#!/usr/bin/env bash
set -euo pipefail

APP_NAME="AI Agent Quotas"
SCRIPT_NAME="ai-quotas-tray.py"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/.local/share/ai-agent-quotas"
CACHE="$HOME/.cache/ai-agent-quotas"
AUTOSTART="$HOME/.config/autostart/ai-agent-quotas.desktop"
APPLICATIONS="$HOME/.local/share/applications/ai-agent-quotas.desktop"

if [[ "${1:-}" == "--uninstall" ]]; then
    pkill -f "$SCRIPT_NAME" 2>/dev/null || true
    rm -rf "$DEST" "$CACHE" "$AUTOSTART" "$APPLICATIONS"
    echo "Uninstalled $APP_NAME"
    exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is required" >&2
    exit 1
fi

if ! python3 - <<'PY'
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk
PY
then
    echo "python3-gi and gir1.2-gtk-3.0 are required" >&2
    exit 1
fi

if ! python3 - <<'PY'
import ctypes
ctypes.CDLL("libayatana-appindicator3.so.1")
PY
then
    echo "libayatana-appindicator3-1 is required: sudo apt install libayatana-appindicator3-1" >&2
    exit 1
fi

mkdir -p "$DEST" "$CACHE" "$(dirname "$AUTOSTART")" "$(dirname "$APPLICATIONS")"
install -m 0644 "$SRC_DIR/ai_quotas.py" "$DEST/ai_quotas.py"
install -m 0755 "$SRC_DIR/$SCRIPT_NAME" "$DEST/$SCRIPT_NAME"

cat > "$AUTOSTART" <<EOF
[Desktop Entry]
Type=Application
Name=$APP_NAME
Comment=Antigravity, Codex and OpenCode Go quota indicator
Exec=/usr/bin/python3 "$DEST/$SCRIPT_NAME"
Icon=utilities-system-monitor
Terminal=false
X-GNOME-Autostart-enabled=true
X-GNOME-Autostart-Delay=3
StartupNotify=false
EOF

cat > "$APPLICATIONS" <<EOF
[Desktop Entry]
Type=Application
Name=$APP_NAME
Comment=Antigravity, Codex and OpenCode Go quota indicator
Exec=/usr/bin/python3 "$DEST/$SCRIPT_NAME"
Icon=utilities-system-monitor
Terminal=false
Categories=Utility;
StartupNotify=false
EOF

chmod 0644 "$AUTOSTART" "$APPLICATIONS"
pkill -f "$SCRIPT_NAME" 2>/dev/null || true
sleep 0.5
setsid -f env PYTHONUNBUFFERED=1 /usr/bin/python3 "$DEST/$SCRIPT_NAME" \
    >"$CACHE/tray.log" 2>&1 </dev/null
sleep 1

if pgrep -f "python3 $DEST/$SCRIPT_NAME" >/dev/null 2>&1; then
    echo "$APP_NAME installed and running."
    echo "Log:      $CACHE/tray.log"
    echo "Report:   /usr/bin/python3 \"$DEST/$SCRIPT_NAME\" --dump"
    echo "Remove:   \"$SRC_DIR/install.sh\" --uninstall"
else
    echo "$APP_NAME failed to start; see $CACHE/tray.log" >&2
    exit 1
fi
