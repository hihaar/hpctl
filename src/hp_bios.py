"""
HP BIOS WMI interface for Linux.

Uses /proc/acpi/call (acpi_call kernel module) to send commands to the
HP BIOS via the WMI GUID 5FB7F034-2C63-45E9-BE91-3D44E2C707E4 (object_id=AA).

The BIOS command structure mirrors what OmenSuperHub uses on Windows:
  struct bios_args {
    uint32_t signature;    // 0x55434553 ('SECU')
    uint32_t command;      // 0x20008 (BIOS) or 0x20009 (lighting)
    uint32_t commandtype;  // BIOS function code
    uint32_t datasize;     // size of data payload
    uint8_t  data[128];    // input data
  };

The WMI ACPI method is called as: WMAA(instance=0, method_id=3, buffer=bios_args)
All calls use method_id=3 (hpqBIOSInt128) with 128-byte output.
"""

import os
import struct
import logging
from typing import Optional

log = logging.getLogger(__name__)

SECU = 0x55434553          # Signature bytes 'SECU' as little-endian uint32
BIOS_CMD  = 0x20008        # Standard BIOS command
LIGHT_CMD = 0x20009        # Lighting/backlight command

# Command type constants (mirror OmenSuperHub OmenHardware.cs)
CMD_GET_FAN_COUNT   = 0x10
CMD_SET_FAN_MODE    = 0x1A  # data[0]=0xFF, data[1]=0x31(turbo)/0x30(balanced)
CMD_SET_GPU_POWER   = 0x22  # data=[ctgp_en, db_en, 0x01, 0x00]
CMD_SET_MAX_FAN     = 0x27  # data[0]=0x01(on)/0x00(off)
CMD_SET_CPU_POWER   = 0x29  # data=[pl1,pl2,pl4,0xFF] (0xFF=unchanged)
CMD_GET_FAN_LEVEL   = 0x2D  # returns fan1, fan2 in data[0], data[1] (×100 RPM)
CMD_SET_FAN_LEVEL   = 0x2E  # data=[fan1, fan2] (×100 RPM)
CMD_GET_FAN_TABLE   = 0x2F

# ACPI paths for HP BIOS WMI. object_id=AA → method WMAA.
# On this Victus/OMEN: WMI container is \_SB.WMID (PNP0C14:03).
# Older OMEN laptops use \_SB.AMW0; listed as fallback.
ACPI_PATHS = [
    r'\_SB.WMID.WMAA',
    r'\_SB.AMW0.WMAA',
    r'\_SB.PCI0.AMW0.WMAA',
    r'\_SB.PCI0.LPCB.AMW0.WMAA',
]

_acpi_path: Optional[str] = None
ACPI_CALL_NODE = '/proc/acpi/call'


def _build_bios_args(command_type: int, data: bytes, command: int = BIOS_CMD) -> bytes:
    """
    Pack the bios_args struct.
    We send only the header (16 bytes) + actual data bytes — no trailing zeros.
    ACPI buffer assignment fills any unspecified bytes with 0x00, so the BIOS
    sees the same values as if we sent the full 144-byte struct.
    Keeping the payload short avoids hitting acpi_call's write-buffer limit.
    """
    header = struct.pack('<IIII', SECU, command, command_type, len(data))
    return header + data


def _call_acpi_raw(path: str, instance: int, method_id: int, buf: bytes
                   ) -> tuple[bool, Optional[bytes]]:
    """
    Write one WMI method call to /proc/acpi/call and read back the result.
    Returns (path_found, data):
      path_found=False → ACPI method doesn't exist at this path
      path_found=True  → method was called; data is the raw output buffer
                         (may be None for write-only commands)
    """
    hex_str = ','.join(f'0x{b:02x}' for b in buf)
    call_str = f'{path} 0x{instance:08x} 0x{method_id:08x} {{{hex_str}}}\n'
    call_bytes = call_str.encode()
    try:
        # Use O_WRONLY (not 'w') to avoid O_TRUNC on the proc file, which
        # causes ENOSPC in the acpi_call kernel module's write handler.
        fd = os.open(ACPI_CALL_NODE, os.O_WRONLY)
        try:
            os.write(fd, call_bytes)
        finally:
            os.close(fd)
        fd = os.open(ACPI_CALL_NODE, os.O_RDONLY)
        try:
            # Strip null bytes (\x00) that pad the proc buffer, then whitespace.
            raw = os.read(fd, 4096).rstrip(b'\x00').decode('ascii', errors='replace').strip()
        finally:
            os.close(fd)
    except OSError as e:
        raise RuntimeError(f'acpi_call unavailable: {e}') from e

    log.debug('acpi_call %s → %s', path, raw[:120])

    # Path/method not found
    if 'not found' in raw.lower() or 'AE_NOT_FOUND' in raw:
        return False, None

    # Other ACPI error — method exists but something failed
    if raw.startswith('Error'):
        return True, None

    # Buffer result: "{0x00, 0x01, ...}"
    if raw.startswith('{'):
        vals = raw.strip('{}').split(',')
        data = bytes(int(v.strip(), 16) for v in vals if v.strip())
        return True, data

    # Scalar integer (shouldn't happen for HP BIOS WMI)
    if raw.startswith('0x') or raw.lstrip('-').isdigit():
        return True, None

    log.debug('acpi_call unexpected result: %s', raw)
    return False, None


def _parse_bios_return(buf: Optional[bytes], write_only: bool = False) -> Optional[bytes]:
    """
    Parse bios_return:
      uint32 sigpass
      uint32 return_code  (0 = success)
      uint8  data[...]    (only present for read ops / method_id=3)
    Returns data slice (may be empty for write ops) on success, None on error.
    """
    if buf is None:
        # write-only method (id=1) may return nothing — treat as success
        return b'' if write_only else None
    if len(buf) < 8:
        return b'' if write_only else None
    _sigpass, ret_code = struct.unpack_from('<II', buf, 0)
    if ret_code != 0:
        log.warning('BIOS returned error code 0x%x', ret_code)
        return None
    return buf[8:]


def find_acpi_path() -> bool:
    """
    Probe each known ACPI path by calling GetFanCount (0x10).
    Sets the global _acpi_path as soon as the ACPI method is found
    (even if the BIOS command returns a non-zero error code, the path is valid).
    """
    global _acpi_path
    probe_buf = _build_bios_args(CMD_GET_FAN_COUNT, b'\x00\x00\x00\x00')
    for path in ACPI_PATHS:
        log.debug('Probing ACPI path: %s', path)
        found, _raw = _call_acpi_raw(path, 0, 3, probe_buf)
        if found:
            _acpi_path = path
            log.info('HP BIOS WMI found at %s', path)
            return True
    log.error('No working ACPI path found. Tried: %s', ACPI_PATHS)
    return False


def call_bios(command_type: int, data: bytes = b'\x00\x00\x00\x00',
              command: int = BIOS_CMD, out_size: int = 128) -> Optional[bytes]:
    """
    Send one BIOS command.  out_size controls which WMI method ID is used,
    matching the Linux kernel hp_wmi logic:
      out_size == 0  → method_id 1  (hpqBIOSInt0,   write-only)
      out_size <= 4  → method_id 2  (hpqBIOSInt4,   small read)
      out_size <= 128→ method_id 3  (hpqBIOSInt128, large read)
    Returns data payload bytes on success, None on failure.
    Write-only calls return b'' on success.
    """
    global _acpi_path
    if _acpi_path is None:
        if not find_acpi_path():
            return None

    if out_size == 0:
        method_id = 1
    elif out_size <= 4:
        method_id = 2
    else:
        method_id = 3

    buf = _build_bios_args(command_type, data, command)
    _found, raw = _call_acpi_raw(_acpi_path, 0, method_id, buf)
    return _parse_bios_return(raw, write_only=(out_size == 0))


# ---------------------------------------------------------------------------
# High-level hardware control API
# ---------------------------------------------------------------------------

def get_fan_level() -> tuple[int, int]:
    """Return (fan1_rpm, fan2_rpm)."""
    data = call_bios(CMD_GET_FAN_LEVEL, out_size=128)
    if data and len(data) >= 2:
        return data[0] * 100, data[1] * 100
    return 0, 0


def set_fan_level(fan1_rpm: int, fan2_rpm: int) -> bool:
    """Set fan speeds (multiples of 100, 0–6400 RPM)."""
    f1 = max(0, min(64, fan1_rpm // 100))
    f2 = max(0, min(64, fan2_rpm // 100))
    return call_bios(CMD_SET_FAN_LEVEL, bytes([f1, f2]), out_size=0) is not None


def set_max_fan(on: bool) -> bool:
    """Enable or disable BIOS max-fan mode."""
    return call_bios(CMD_SET_MAX_FAN, bytes([0x01 if on else 0x00]),
                     out_size=0) is not None


def set_fan_mode(turbo: bool) -> bool:
    """
    Set fan/performance mode.
    turbo=True  → 0x31 (performance/turbo, 狂暴模式)
    turbo=False → 0x30 (balanced,          平衡模式)
    """
    mode = 0x31 if turbo else 0x30
    return call_bios(CMD_SET_FAN_MODE, bytes([0xFF, mode]), out_size=0) is not None


def set_gpu_power(ctgp: bool, db: bool) -> bool:
    """
    Set GPU CTGP/DB (Dynamic Boost) power unlocking.
    max  → ctgp=True,  db=True   (0x01,0x01,0x01,0x00)
    med  → ctgp=True,  db=False  (0x01,0x00,0x01,0x00)
    min  → ctgp=False, db=False  (0x00,0x00,0x01,0x00)
    """
    return call_bios(CMD_SET_GPU_POWER,
                     bytes([0x01 if ctgp else 0x00,
                            0x01 if db   else 0x00,
                            0x01, 0x00]),
                     out_size=0) is not None


def set_cpu_power(pl_watts: int) -> bool:
    """Set CPU PL1+PL2 power limit (1–254 W). 254 = unlimited."""
    v = max(1, min(254, pl_watts))
    return call_bios(CMD_SET_CPU_POWER, bytes([v, v, 0xFF, 0xFF]),
                     out_size=0) is not None


def get_fan_table() -> Optional[bytes]:
    """Return raw BIOS fan table bytes."""
    return call_bios(CMD_GET_FAN_TABLE, out_size=128)


def get_fan_count() -> Optional[int]:
    """Return number of fans (typically 2)."""
    data = call_bios(CMD_GET_FAN_COUNT, out_size=4)
    if data and len(data) >= 1:
        return data[0]
    return None
