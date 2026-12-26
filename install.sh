#!/bin/bash
# Voltaire install script — sets up systemd service, desktop entry, and icons.
# Run from the voltaire repo directory.

set -e

VOLTAIRE_DIR="$(cd "$(dirname "$0")" && pwd)"
VOLTAIRE_PYTHON="python3"

echo "Installing Voltaire from $VOLTAIRE_DIR"

# 0. Compile translations (optional: without gettext the app is in English)
if command -v msgfmt > /dev/null 2>&1; then
    for po in "$VOLTAIRE_DIR"/po/*.po; do
        lang="$(basename "$po" .po)"
        mkdir -p "$VOLTAIRE_DIR/locale/$lang/LC_MESSAGES"
        msgfmt -o "$VOLTAIRE_DIR/locale/$lang/LC_MESSAGES/voltaire.mo" "$po"
    done
    echo "Compiled translations"
else
    echo "gettext not installed, skipping translations"
fi

# 1. Create launcher script
cat > "$VOLTAIRE_DIR/voltaire.sh" << EOF
#!/bin/bash
export PYTHONPATH="$VOLTAIRE_DIR"
$VOLTAIRE_PYTHON -m voltaire.app "\$@"
EOF
chmod +x "$VOLTAIRE_DIR/voltaire.sh"
echo "Created launcher: $VOLTAIRE_DIR/voltaire.sh"

# 2. Install systemd user service
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/voltaire-daemon.service" << EOF
[Unit]
Description=Voltaire battery monitoring daemon
After=graphical-session.target

[Service]
Type=simple
Environment=PYTHONPATH=$VOLTAIRE_DIR
ExecStart=/usr/bin/python3 -m voltaire.daemon
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now voltaire-daemon.service
echo "Installed and started systemd user service"

# 3. Install desktop entry
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/voltaire.desktop" << EOF
[Desktop Entry]
Name=Voltaire
Comment=Lightweight battery hub for Linux
Exec=$VOLTAIRE_DIR/voltaire.sh
Icon=voltaire
Terminal=false
Type=Application
StartupNotify=true
StartupWMClass=ca.lightinextension.voltaire
Categories=Utility;
Keywords=battery;power;monitor;health;
EOF
update-desktop-database "$HOME/.local/share/applications/" 2>/dev/null || true
echo "Installed desktop entry"

# 4. Install icons
ICON_SRC="$VOLTAIRE_DIR/data/icons/voltaire.png"
if [ -f "$ICON_SRC" ]; then
    $VOLTAIRE_PYTHON -c "
import gi
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import GdkPixbuf
import os
src = '$ICON_SRC'
pixbuf = GdkPixbuf.Pixbuf.new_from_file(src)
for size in [16, 24, 32, 48, 64, 128, 256, 512]:
    d = os.path.expanduser(f'~/.local/share/icons/hicolor/{size}x{size}/apps')
    os.makedirs(d, exist_ok=True)
    scaled = pixbuf.scale_simple(size, size, GdkPixbuf.InterpType.BILINEAR)
    scaled.savev(f'{d}/voltaire.png', 'png', [], [])
print('Installed icons at all sizes')
"
    gtk-update-icon-cache "$HOME/.local/share/icons/hicolor/" 2>/dev/null || true
else
    echo "Warning: Icon source not found at $ICON_SRC, skipping icon install"
fi

echo ""
echo "Voltaire installed successfully!"
echo "Launch from GNOME app list, or run: $VOLTAIRE_DIR/voltaire.sh"
echo "To add a 'voltaire' command, add this to your ~/.bashrc:"
echo "  alias voltaire=\"PYTHONPATH=$VOLTAIRE_DIR python3 -m voltaire.app\""

# 5. Optional: install pre-sleep charge-check hook (requires sudo)
if [ -f "$VOLTAIRE_DIR/debian/voltaire-charge-check" ]; then
    echo ""
    echo "Optional: install the pre-sleep 'charger not charging' warning?"
    echo "This requires root (sudo) and installs a hook at"
    echo "  /usr/lib/systemd/system-sleep/voltaire-charge-check"
    echo "which warns you if you try to suspend while plugged in but not charging."
    read -p "Install it now? [y/N] " -n 1 -r
    echo ""
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        sudo install -m 755 "$VOLTAIRE_DIR/debian/voltaire-charge-check" \
            /usr/lib/systemd/system-sleep/voltaire-charge-check
        echo "Pre-sleep hook installed."
    else
        echo "Skipped. Install later with:"
        echo "  sudo install -m 755 $VOLTAIRE_DIR/debian/voltaire-charge-check /usr/lib/systemd/system-sleep/"
    fi
fi
