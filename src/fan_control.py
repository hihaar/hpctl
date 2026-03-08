"""
Fan profile loading and temperature-to-fan-speed interpolation.

Profile file format (CSV, matches OmenSuperHub):
  CPU,Fan1,Fan2,GPU,Fan1,Fan2
  30,0,0,20,0,0
  50,1600,1900,40,1600,1900
  60,2000,2300,50,2000,2300
  85,4000,4300,75,4000,4300
  100,6100,6400,90,6100,6400

Fan1/Fan2 values are RPM.
"""

import logging
from typing import Optional
from pathlib import Path

log = logging.getLogger(__name__)

# { temp_float: [fan1_rpm, fan2_rpm] }
FanMap = dict[float, list[int]]

DEFAULT_CPU_MAP: FanMap = {
    30:  [0,    0],
    50:  [1600, 1900],
    60:  [2000, 2300],
    85:  [4000, 4300],
    100: [6100, 6400],
}

DEFAULT_GPU_MAP: FanMap = {t - 10: speeds for t, speeds in DEFAULT_CPU_MAP.items()}


def load_profile(path: str | Path) -> tuple[FanMap, FanMap]:
    """
    Load a fan profile CSV and return (cpu_map, gpu_map).
    Falls back to defaults if file is missing or malformed.
    """
    p = Path(path)
    if not p.exists():
        log.warning('Fan profile %s not found, using defaults.', p)
        return dict(DEFAULT_CPU_MAP), dict(DEFAULT_GPU_MAP)

    cpu_map: FanMap = {}
    gpu_map: FanMap = {}
    try:
        lines = p.read_text().splitlines()
        for line in lines[1:]:          # skip header
            parts = line.strip().split(',')
            if len(parts) != 6:
                continue
            c_temp  = float(parts[0])
            c_fan1  = int(parts[1])
            c_fan2  = int(parts[2])
            g_temp  = float(parts[3])
            g_fan1  = int(parts[4])
            g_fan2  = int(parts[5])
            cpu_map[c_temp] = [c_fan1, c_fan2]
            gpu_map[g_temp] = [g_fan1, g_fan2]
    except Exception as e:
        log.error('Error reading fan profile %s: %s', p, e)
        return dict(DEFAULT_CPU_MAP), dict(DEFAULT_GPU_MAP)

    if not cpu_map:
        return dict(DEFAULT_CPU_MAP), dict(DEFAULT_GPU_MAP)
    return cpu_map, gpu_map


def interpolate(temperature: float, fan_map: FanMap, fan_index: int) -> int:
    """
    Return fan speed (RPM) for a given temperature via linear interpolation.
    fan_index: 0 = fan1, 1 = fan2
    """
    keys = sorted(fan_map.keys())
    if not keys:
        return 0

    if temperature <= keys[0]:
        return fan_map[keys[0]][fan_index]
    if temperature >= keys[-1]:
        return fan_map[keys[-1]][fan_index]

    lo = max(k for k in keys if k <= temperature)
    hi = min(k for k in keys if k > temperature)

    if lo == hi:
        return fan_map[lo][fan_index]

    lo_spd = fan_map[lo][fan_index]
    hi_spd = fan_map[hi][fan_index]
    frac = (temperature - lo) / (hi - lo)
    return int(lo_spd + frac * (hi_spd - lo_spd))


def get_target_speeds(cpu_temp: float, gpu_temp: float,
                      cpu_map: FanMap, gpu_map: FanMap,
                      use_gpu: bool = True) -> tuple[int, int]:
    """
    Return (fan1_rpm, fan2_rpm) as the maximum of CPU- and GPU-driven targets.
    GPU temperature is adjusted +10°C to account for the lower GPU temperature
    wall (87°C GPU ≈ 97°C CPU).
    """
    cpu_f1 = interpolate(cpu_temp, cpu_map, 0)
    cpu_f2 = interpolate(cpu_temp, cpu_map, 1)

    if use_gpu:
        # GPU map already has the -10 offset baked in during profile load;
        # query at raw GPU temp.
        gpu_f1 = interpolate(gpu_temp, gpu_map, 0)
        gpu_f2 = interpolate(gpu_temp, gpu_map, 1)
        return max(cpu_f1, gpu_f1), max(cpu_f2, gpu_f2)

    return cpu_f1, cpu_f2
