#!/usr/bin/env bash
# ZeeScope installer for the current user.
#
#   ./install.sh               install the app (no root needed)
#   ./install.sh --deps        also install the system packages it needs (uses sudo)
#   ./install.sh --udev        also install a udev rule giving you access to the scope's USB port (uses sudo)
#   ./install.sh --uninstall   remove the app (your captures and settings are kept)
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APPDIR="$DATA/zeescope"
DESKTOP="$DATA/applications/io.github.zeescope.desktop"
ICON="$DATA/icons/hicolor/scalable/apps/io.github.zeescope.svg"
BIN="$HOME/.local/bin/zeescope"
RULE="/etc/udev/rules.d/60-zeescope.rules"

say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m  %s\n' "$*" >&2; }
die()  { printf '\033[1;31mxx\033[0m  %s\n' "$*" >&2; exit 1; }

WANT_DEPS=0 WANT_UDEV=0 UNINSTALL=0
for arg in "$@"; do
    case "$arg" in
        --deps) WANT_DEPS=1 ;;
        --udev) WANT_UDEV=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help) sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown option: $arg (try --help)" ;;
    esac
done

refresh_caches() {
    update-desktop-database "$DATA/applications" 2>/dev/null || true
    gtk-update-icon-cache -q -t "$DATA/icons/hicolor" 2>/dev/null || true
}

if [ "$UNINSTALL" = 1 ]; then
    rm -rf "$APPDIR"
    rm -f "$DESKTOP" "$ICON" "$BIN"
    refresh_caches
    say "ZeeScope removed."
    [ -e "$RULE" ] && echo "    The udev rule is still there; remove it with: sudo rm $RULE"
    echo "    Captures (Pictures/ZeeScope, Documents/ZeeScope) and settings (~/.config/zeescope) were kept."
    exit 0
fi

install_deps() {
    if command -v pacman >/dev/null; then
        sudo pacman -S --needed gtk4 libadwaita python-gobject python-cairo python-numpy python-matplotlib \
            python-pillow python-pyserial python-pyusb libusb
    elif command -v apt-get >/dev/null; then
        sudo apt-get install -y python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 python3-numpy \
            python3-matplotlib python3-pil python3-serial python3-usb libusb-1.0-0
    elif command -v dnf >/dev/null; then
        sudo dnf install -y gtk4 libadwaita python3-gobject python3-cairo python3-numpy python3-matplotlib \
            python3-pillow python3-pyserial python3-pyusb libusb1
    elif command -v zypper >/dev/null; then
        sudo zypper install -y python3-gobject python3-gobject-Gdk python3-pycairo typelib-1_0-Gtk-4_0 \
            typelib-1_0-Adw-1 python3-numpy python3-matplotlib python3-Pillow python3-pyserial python3-usb libusb-1_0-0
    else
        die "no supported package manager found (pacman, apt, dnf, zypper) - install the dependencies from the README by hand"
    fi
}

command -v python3 >/dev/null || die "python3 is not installed"
for f in zeescope/zeescope.py zeescope/lang_en.py zeescope/ch340usb.py zeetweak.py; do
    [ -f "$SRC/$f" ] || die "$f is missing - run this script from a complete copy of the repository"
done

if [ "$WANT_DEPS" = 1 ]; then
    say "Installing system packages"
    install_deps
fi

say "Installing ZeeScope to $APPDIR"
mkdir -p "$APPDIR" "$(dirname "$DESKTOP")" "$(dirname "$ICON")" "$(dirname "$BIN")"
cp "$SRC/zeescope/zeescope.py" "$SRC/zeescope/lang_en.py" "$SRC/zeescope/ch340usb.py" \
   "$SRC/zeescope/io.github.zeescope.svg" "$SRC/zeetweak.py" "$APPDIR/"
cp "$SRC/zeescope/io.github.zeescope.svg" "$ICON"
sed "s|@APPDIR@|$APPDIR|" "$SRC/zeescope/io.github.zeescope.desktop" > "$DESKTOP"
printf '#!/bin/sh\nexec python3 "%s/zeescope.py" "$@"\n' "$APPDIR" > "$BIN"
chmod +x "$BIN"
refresh_caches

if [ "$WANT_UDEV" = 1 ]; then
    say "Installing the udev rule ($RULE)"
    sudo install -m 644 "$SRC/zeescope/60-zeescope.rules" "$RULE"
    sudo udevadm control --reload-rules
    sudo udevadm trigger --subsystem-match=usb --subsystem-match=tty || true
    echo "    Re-plug the scope's USB cable for the rule to take effect."
fi

# ---- sanity checks (warnings only)
MISSING="$(python3 - <<'PY' 2>/dev/null || echo "python check failed"
import importlib
missing = []
for mod, name in (("gi", "PyGObject"), ("cairo", "pycairo"), ("numpy", "numpy"), ("matplotlib", "matplotlib"),
                  ("PIL", "Pillow"), ("serial", "pyserial"), ("usb", "pyusb")):
    try:
        importlib.import_module(mod)
    except Exception:
        missing.append(name)
if "PyGObject" not in missing:
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw
        if (Adw.MAJOR_VERSION, Adw.MINOR_VERSION) < (1, 8):
            missing.append("libadwaita >= 1.8 (found %d.%d)" % (Adw.MAJOR_VERSION, Adw.MINOR_VERSION))
    except Exception:
        missing.append("GTK 4 / libadwaita introspection data")
print(", ".join(missing))
PY
)"
if [ -n "$MISSING" ]; then
    warn "Missing dependencies: $MISSING"
    warn "Run './install.sh --deps' or install them with your package manager."
fi
if ! grep -rqs '1a86' /etc/udev/rules.d /usr/lib/udev/rules.d /lib/udev/rules.d 2>/dev/null; then
    warn "No udev rule for the scope's CH340 adapter (1a86:7523) was found."
    warn "If ZeeScope cannot open the USB device, run './install.sh --udev'."
fi

say "Done. Start ZeeScope from the application menu, or run: zeescope"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "    ($HOME/.local/bin is not in your PATH; use the menu entry or add it.)" ;; esac
