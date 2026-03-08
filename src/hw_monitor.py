"""
Hardware monitoring: CPU/GPU temperatures, fan speeds, GPU power.
All reads are non-privileged (hwmon sysfs + nvidia-smi).
"""

import os
import subprocess
import logging
from typing import Optional

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# CPU temperature (coretemp via sysfs)
# ---------------------------------------------------------------------------

def _find_coretemp_package() -> Optional[str]:
    """Return the sysfs path to 'Package id 0' temperature input."""
    base = '/sys/class/hwmon'
    for hw in os.listdir(base):
        hw_path = os.path.join(base, hw)
        name_file = os.path.join(hw_path, 'name')
        try:
            with open(name_file) as f:
                if f.read().strip() != 'coretemp':
                    continue
        except OSError:
            continue
        for i in range(1, 32):
            label_file = os.path.join(hw_path, f'temp{i}_label')
            input_file = os.path.join(hw_path, f'temp{i}_input')
            try:
                with open(label_file) as f:
                    label = f.read().strip()
                if 'Package id 0' in label:
                    return input_file
            except OSError:
                continue
    return None


_cpu_temp_path: Optional[str] = None


def get_cpu_temp() -> float:
    """Return CPU Package temperature in °C."""
    global _cpu_temp_path
    if _cpu_temp_path is None:
        _cpu_temp_path = _find_coretemp_package()
    if _cpu_temp_path is None:
        return 50.0
    try:
        with open(_cpu_temp_path) as f:
            return int(f.read().strip()) / 1000.0
    except OSError:
        return 50.0


# ---------------------------------------------------------------------------
# GPU temperature and power (nvidia-smi)
# ---------------------------------------------------------------------------

def get_gpu_info() -> dict:
    """
    Return {'temp': float, 'power': float, 'available': bool}.
    'power' is current draw in Watts; 0 if GPU idle/unavailable.
    """
    try:
        out = subprocess.check_output(
            ['nvidia-smi',
             '--query-gpu=temperature.gpu,power.draw',
             '--format=csv,noheader,nounits'],
            stderr=subprocess.DEVNULL,
            timeout=2
        ).decode().strip()
        parts = out.split(',')
        if len(parts) >= 2:
            temp  = float(parts[0].strip())
            power = float(parts[1].strip())
            return {'temp': temp, 'power': power, 'available': True}
    except (subprocess.SubprocessError, ValueError, FileNotFoundError):
        pass
    return {'temp': 40.0, 'power': 0.0, 'available': False}


def get_gpu_power_limits() -> dict:
    """
    Return {'current': float, 'max': float, 'at_max': bool}.
    Useful for checking if DB unlock succeeded.
    """
    try:
        out = subprocess.check_output(
            ['nvidia-smi', '-q', '-d', 'POWER'],
            stderr=subprocess.DEVNULL, timeout=3
        ).decode()
        cur = max_lim = None
        for line in out.splitlines():
            if 'Current Power Limit' in line:
                cur = float(line.split(':')[1].split('W')[0].strip())
            elif 'Max Power Limit' in line:
                max_lim = float(line.split(':')[1].split('W')[0].strip())
        if cur is not None and max_lim is not None:
            return {'current': cur, 'max': max_lim,
                    'at_max': abs(cur - max_lim) < 1.0}
    except (subprocess.SubprocessError, ValueError, FileNotFoundError, IndexError):
        pass
    return {'current': 0.0, 'max': 0.0, 'at_max': False}


def set_gpu_power_limit(watts: int) -> bool:
    """Set GPU TDP via nvidia-smi (requires nvidia-persistenced or root)."""
    try:
        subprocess.check_call(
            ['nvidia-smi', '-pl', str(watts)],
            stderr=subprocess.DEVNULL)
        return True
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def get_gpu_max_power_limit() -> float:
    """Return the Max Power Limit reported by the NVIDIA driver (Watts)."""
    try:
        out = subprocess.check_output(
            ['nvidia-smi', '-q', '-d', 'POWER'],
            stderr=subprocess.DEVNULL, timeout=3
        ).decode()
        for line in out.splitlines():
            if 'Max Power Limit' in line:
                return float(line.split(':')[1].split('W')[0].strip())
    except (subprocess.SubprocessError, ValueError, FileNotFoundError, IndexError):
        pass
    return 0.0


def set_gpu_clock_limit(max_mhz: int) -> bool:
    """Lock GPU clock to [0, max_mhz] via nvidia-smi. 0 = reset."""
    try:
        if max_mhz <= 0:
            subprocess.check_call(['nvidia-smi', '--reset-gpu-clocks'],
                                   stderr=subprocess.DEVNULL)
        else:
            subprocess.check_call(
                ['nvidia-smi', f'--lock-gpu-clocks=0,{max_mhz}'],
                stderr=subprocess.DEVNULL)
        return True
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


# ---------------------------------------------------------------------------
# Fan speeds (hp_wmi hwmon sysfs) — read-only, no root needed
# ---------------------------------------------------------------------------

def _find_hp_hwmon() -> Optional[str]:
    """Return the base path of the hp_wmi hwmon device (e.g. /sys/class/hwmon/hwmon5)."""
    base = '/sys/class/hwmon'
    for hw in os.listdir(base):
        hw_path = os.path.join(base, hw)
        try:
            with open(os.path.join(hw_path, 'name')) as f:
                if f.read().strip() == 'hp':
                    return hw_path
        except OSError:
            continue
    return None


_hp_hwmon_path: Optional[str] = None


def get_fan_speeds_sysfs() -> tuple[int, int]:
    """
    Read fan RPM from hp_wmi hwmon sysfs (fan1_input, fan2_input).
    Returns (fan1_rpm, fan2_rpm). Values may be 0 if fans are stopped.
    """
    global _hp_hwmon_path
    if _hp_hwmon_path is None:
        _hp_hwmon_path = _find_hp_hwmon()
    if _hp_hwmon_path is None:
        return 0, 0
    try:
        with open(os.path.join(_hp_hwmon_path, 'fan1_input')) as f:
            f1 = int(f.read().strip())
        with open(os.path.join(_hp_hwmon_path, 'fan2_input')) as f:
            f2 = int(f.read().strip())
        return f1, f2
    except OSError:
        return 0, 0
