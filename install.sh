#!/bin/bash
# Install hpctld + hpctl on this system.
# Must run as root.
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -u)" != "0" ]; then
    echo "Please run as root (sudo $0)"
    exit 1
fi

# --- acpi_call module ---
echo "[1] Checking acpi_call module..."
if ! lsmod | grep -q acpi_call; then
    echo "    acpi_call not loaded, attempting to load..."
    modprobe acpi_call 2>/dev/null || {
        echo "    WARNING: acpi_call not available. Trying to install..."
        apt-get install -y acpi-call-dkms 2>/dev/null || \
        apt-get install -y acpi-call-modules 2>/dev/null || \
        echo "    ERROR: Could not install acpi_call. Fan/perf BIOS control won't work."
    }
    modprobe acpi_call 2>/dev/null && echo "    acpi_call loaded OK."
else
    echo "    acpi_call already loaded."
fi

# --- symlinks for CLI ---
echo "[2] Creating /usr/local/bin symlinks..."
ln -sf "$SCRIPT_DIR/hpctld.py" /usr/local/bin/hpctld
ln -sf "$SCRIPT_DIR/hpctl.py"  /usr/local/bin/hpctl
chmod +x "$SCRIPT_DIR/hpctld.py" "$SCRIPT_DIR/hpctl.py"

# --- D-Bus policy for nvidia-powerd ---
echo "[3a] Installing nvidia-powerd D-Bus policy..."
cp "$SCRIPT_DIR/nvidia-powerd-dbus.conf" /etc/dbus-1/system.d/nvidia-powerd.conf
systemctl reload dbus 2>/dev/null || true

# --- systemd services ---
echo "[3b] Installing systemd services..."
cp "$SCRIPT_DIR/hpctld.service" /etc/systemd/system/hpctld.service
cp "$SCRIPT_DIR/nvidia-powerd.service" /etc/systemd/system/nvidia-powerd.service
mkdir -p /var/log/nvtopps
systemctl daemon-reload
systemctl enable nvidia-powerd.service hpctld.service
echo "    Services enabled. Start with: sudo systemctl start nvidia-powerd hpctld"

# --- profiles directory ---
echo "[4] Ensuring profiles directory exists..."
mkdir -p "$SCRIPT_DIR/profiles"

# --- acpi_call persistent load ---
echo "[5] Ensuring acpi_call loads at boot..."
if ! grep -q "^acpi_call" /etc/modules-load.d/acpi_call.conf 2>/dev/null; then
    echo "acpi_call" > /etc/modules-load.d/acpi_call.conf
    echo "    Created /etc/modules-load.d/acpi_call.conf"
fi

echo ""
echo "Installation complete!"
echo "  Start now:    sudo systemctl start hpctld"
echo "  Check status: hpctl status"
echo "  Test BIOS:    hpctl bios-probe"
