#!/usr/bin/env python3
"""
hpctld - HP Control Daemon for Linux (HP OMEN series)

Provides fan scheduling (profile-based or fixed RPM) and performance control
(fan mode, GPU power unlock, CPU TDP) via a Unix domain socket.

Must run as root (for acpi_call / WMI BIOS access).
"""

import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

# Allow running directly from project root or as an installed script
_HERE = Path(__file__).parent
sys.path.insert(0, str(_HERE / 'src'))

import hp_bios
import hw_monitor
import fan_control

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SOCKET_PATH   = '/run/hpctld.sock'
CONFIG_PATH   = Path('/etc/hpctld.conf')
PROFILES_DIR  = _HERE / 'profiles'
LOG_FILE      = '/var/log/hpctld.log'

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = '%(asctime)s [%(levelname)s] %(name)s: %(message)s'
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        handlers.append(logging.FileHandler(LOG_FILE))
    except OSError:
        pass
    logging.basicConfig(level=level, format=fmt, handlers=handlers)

log = logging.getLogger('hpctld')

# ---------------------------------------------------------------------------
# Daemon state
# ---------------------------------------------------------------------------
class DaemonState:
    def __init__(self):
        # Fan control mode: 'auto' | 'max' | <rpm_int>
        self.fan_control:    str | int = 'auto'
        # Fan profile name: 'cool' | 'silent' (used in auto mode)
        self.fan_profile:    str = 'cool'
        # Performance/fan mode: 'performance' | 'balanced'
        self.perf_mode:      str = 'performance'
        # GPU power: 'max' (CTGP+DB) | 'med' (CTGP only) | 'min'
        self.gpu_power:      str = 'max'
        # CPU TDP watts (1–254, 254 = unlimited)
        self.cpu_power:      int = 254
        # GPU clock limit in MHz (0 = no limit)
        self.gpu_clock:      int = 0
        # Temperature smoothing factor (0–1, higher = more responsive)
        self.temp_smoothing: float = 0.4
        # Use GPU temp for fan scheduling
        self.use_gpu_temp:   bool = True

        # Live readings (updated by monitor loop)
        self.cpu_temp:  float = 50.0
        self.gpu_temp:  float = 40.0
        self.gpu_power_draw: float = 0.0
        self.fan1_rpm:  int = 0
        self.fan2_rpm:  int = 0
        self.bios_ok:   bool = False

        # Fan maps (loaded from profile)
        self.cpu_map: fan_control.FanMap = dict(fan_control.DEFAULT_CPU_MAP)
        self.gpu_map: fan_control.FanMap = dict(fan_control.DEFAULT_GPU_MAP)

        # Control
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def to_status(self) -> dict:
        with self._lock:
            return {
                'cpu_temp':      round(self.cpu_temp, 1),
                'gpu_temp':      round(self.gpu_temp, 1),
                'gpu_power_draw': round(self.gpu_power_draw, 1),
                'fan1_rpm':      self.fan1_rpm,
                'fan2_rpm':      self.fan2_rpm,
                'fan_control':   self.fan_control,
                'fan_profile':   self.fan_profile,
                'perf_mode':     self.perf_mode,
                'gpu_power':     self.gpu_power,
                'cpu_power':     self.cpu_power,
                'gpu_clock':     self.gpu_clock,
                'temp_smoothing': self.temp_smoothing,
                'use_gpu_temp':  self.use_gpu_temp,
                'bios_ok':       self.bios_ok,
            }


state = DaemonState()

# ---------------------------------------------------------------------------
# Config persistence
# ---------------------------------------------------------------------------
def load_config() -> None:
    if not CONFIG_PATH.exists():
        return
    try:
        cfg = json.loads(CONFIG_PATH.read_text())
        with state._lock:
            state.fan_control    = cfg.get('fan_control', state.fan_control)
            state.fan_profile    = cfg.get('fan_profile', state.fan_profile)
            state.perf_mode      = cfg.get('perf_mode', state.perf_mode)
            state.gpu_power      = cfg.get('gpu_power', state.gpu_power)
            state.cpu_power      = int(cfg.get('cpu_power', state.cpu_power))
            state.gpu_clock      = int(cfg.get('gpu_clock', state.gpu_clock))
            state.temp_smoothing = float(cfg.get('temp_smoothing', state.temp_smoothing))
            state.use_gpu_temp   = bool(cfg.get('use_gpu_temp', state.use_gpu_temp))
        _reload_profile()
        log.info('Config loaded from %s', CONFIG_PATH)
    except Exception as e:
        log.error('Failed to load config: %s', e)


def save_config() -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        cfg = {
            'fan_control':    state.fan_control,
            'fan_profile':    state.fan_profile,
            'perf_mode':      state.perf_mode,
            'gpu_power':      state.gpu_power,
            'cpu_power':      state.cpu_power,
            'gpu_clock':      state.gpu_clock,
            'temp_smoothing': state.temp_smoothing,
            'use_gpu_temp':   state.use_gpu_temp,
        }
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    except Exception as e:
        log.error('Failed to save config: %s', e)


def _reload_profile() -> None:
    """Load fan profile from disk into state.cpu_map / gpu_map."""
    profile_file = PROFILES_DIR / f'{state.fan_profile}.txt'
    cpu_m, gpu_m = fan_control.load_profile(profile_file)
    with state._lock:
        state.cpu_map = cpu_m
        state.gpu_map = gpu_m


# ---------------------------------------------------------------------------
# Hardware monitor loop (runs every 1 s in a thread)
# ---------------------------------------------------------------------------
def monitor_loop() -> None:
    gpu_available = True
    while not state._stop.is_set():
        t0 = time.monotonic()

        # --- CPU temperature ---
        raw_cpu = hw_monitor.get_cpu_temp()
        s = state.temp_smoothing
        with state._lock:
            state.cpu_temp = raw_cpu * s + state.cpu_temp * (1.0 - s)

        # --- GPU ---
        if gpu_available or state.use_gpu_temp:
            ginfo = hw_monitor.get_gpu_info()
            gpu_available = ginfo['available']
            with state._lock:
                if gpu_available:
                    state.gpu_temp = (ginfo['temp'] * s +
                                      state.gpu_temp * (1.0 - s))
                state.gpu_power_draw = ginfo['power']

        # --- Fan speeds via BIOS WMI (accurate) ---
        # hp_wmi sysfs fan readings are unreliable on this hardware;
        # the direct BIOS call always returns the actual RPM.
        if state.bios_ok:
            f1, f2 = hp_bios.get_fan_level()
            with state._lock:
                state.fan1_rpm = f1
                state.fan2_rpm = f2
        else:
            f1, f2 = hw_monitor.get_fan_speeds_sysfs()
            with state._lock:
                state.fan1_rpm = f1
                state.fan2_rpm = f2

        elapsed = time.monotonic() - t0
        state._stop.wait(max(0, 1.0 - elapsed))


# ---------------------------------------------------------------------------
# Fan control loop (runs every 1 s in a thread, requires root/BIOS)
# ---------------------------------------------------------------------------
def fan_loop() -> None:
    while not state._stop.is_set():
        t0 = time.monotonic()
        try:
            _do_fan_tick()
        except Exception as e:
            log.debug('Fan loop error: %s', e)
        elapsed = time.monotonic() - t0
        state._stop.wait(max(0, 1.0 - elapsed))


_keepalive_tick = 0  # incremented every second; every 30s → send keep-alive


def _do_fan_tick() -> None:
    global _keepalive_tick
    with state._lock:
        ctrl       = state.fan_control
        cpu_temp   = state.cpu_temp
        gpu_temp   = state.gpu_temp
        use_gpu    = state.use_gpu_temp
        cpu_map    = state.cpu_map
        gpu_map    = state.gpu_map

    if ctrl == 'max':
        # BIOS max fan – re-arm every tick so BIOS doesn't revert
        hp_bios.set_max_fan(True)
    elif ctrl == 'auto':
        f1, f2 = fan_control.get_target_speeds(cpu_temp, gpu_temp,
                                                cpu_map, gpu_map, use_gpu)
        ok = hp_bios.set_fan_level(f1, f2)
        with state._lock:
            state.bios_ok = ok
    elif isinstance(ctrl, int):
        hp_bios.set_fan_level(ctrl, ctrl)

    # Every 30 s: keep-alive + re-apply performance/power settings so the BIOS
    # doesn't revert them.  (Mirrors OmenSuperHub's optimiseSchedule which calls
    # GetFanCount() periodically with the comment "定时通信避免功耗锁定".)
    _keepalive_tick += 1
    if _keepalive_tick >= 30:
        _keepalive_tick = 0
        hp_bios.get_fan_count()       # keep-alive ping
        _reapply_power_settings()


def _reapply_power_settings() -> None:
    """Re-send performance/GPU/CPU settings to prevent BIOS from reverting."""
    with state._lock:
        perf = state.perf_mode
        gp   = state.gpu_power
        cp   = state.cpu_power
    # CTGP requires performance mode (OGHM bit0=1) for NVPCF DSM to report it
    ctgp = gp in ('max', 'med')
    db   = gp == 'max'
    hp_bios.set_fan_mode(ctgp or perf == 'performance')
    hp_bios.set_gpu_power(ctgp, db)
    if cp < 254:
        hp_bios.set_cpu_power(cp)


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def _apply_perf_mode() -> None:
    ok = hp_bios.set_fan_mode(state.perf_mode == 'performance')
    log.info('Set perf_mode=%s ok=%s', state.perf_mode, ok)


def _restart_nvidia_powerd() -> None:
    """Restart nvidia-powerd so it re-reads BIOS CTGP/DB state immediately."""
    try:
        subprocess.run(['systemctl', 'restart', 'nvidia-powerd'],
                       check=False, timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log.info('Restarted nvidia-powerd to pick up new GPU power policy')
    except Exception as e:
        log.debug('nvidia-powerd restart skipped: %s', e)


def _apply_gpu_power() -> None:
    gp = state.gpu_power
    ctgp = gp in ('max', 'med')
    db   = gp == 'max'
    # NVPCF DSM func2 only returns non-zero TGPA when OGHM bit0=1 (performance
    # mode).  OmenSuperHub always calls SetFanMode(0x31) before SetGpuPower.
    # Force performance mode when CTGP is requested, regardless of perf_mode.
    if ctgp:
        hp_bios.set_fan_mode(True)
        time.sleep(0.3)
    ok = hp_bios.set_gpu_power(ctgp, db)
    log.info('Set gpu_power=%s (CTGP=%s DB=%s) bios_ok=%s', gp, ctgp, db, ok)


def _apply_cpu_power() -> None:
    ok = hp_bios.set_cpu_power(state.cpu_power)
    log.info('Set cpu_power=%dW ok=%s', state.cpu_power, ok)


def _apply_gpu_clock() -> None:
    ok = hw_monitor.set_gpu_clock_limit(state.gpu_clock)
    log.info('Set gpu_clock=%dMHz ok=%s', state.gpu_clock, ok)


HANDLERS: dict = {}


def handle_cmd(cmd: dict) -> dict:
    action = cmd.get('action', '')
    handler = HANDLERS.get(action)
    if handler is None:
        return {'ok': False, 'error': f'Unknown action: {action}'}
    try:
        return handler(cmd)
    except Exception as e:
        log.exception('Handler %s raised', action)
        return {'ok': False, 'error': str(e)}


def _h_status(_cmd: dict) -> dict:
    return {'ok': True, 'status': state.to_status()}


def _h_set_fan_control(cmd: dict) -> dict:
    mode = cmd.get('mode', 'auto')
    with state._lock:
        if mode == 'auto':
            state.fan_control = 'auto'
            hp_bios.set_max_fan(False)
        elif mode == 'max':
            state.fan_control = 'max'
            hp_bios.set_max_fan(True)
        elif isinstance(mode, int) and 0 <= mode <= 6400:
            state.fan_control = mode
            hp_bios.set_max_fan(False)
            hp_bios.set_fan_level(mode, mode)
        else:
            return {'ok': False, 'error': f'Invalid mode: {mode!r}'}
    save_config()
    return {'ok': True}


def _h_set_fan_profile(cmd: dict) -> dict:
    name = cmd.get('profile', 'cool')
    available = [p.stem for p in PROFILES_DIR.glob('*.txt')]
    if name not in available:
        return {'ok': False, 'error': f'Unknown profile {name!r}. Available: {available}'}
    with state._lock:
        state.fan_profile = name
    _reload_profile()
    save_config()
    return {'ok': True}


def _h_set_perf_mode(cmd: dict) -> dict:
    mode = cmd.get('mode', 'performance')
    if mode not in ('performance', 'balanced'):
        return {'ok': False, 'error': 'mode must be performance or balanced'}
    with state._lock:
        state.perf_mode = mode
    _apply_perf_mode()
    save_config()
    return {'ok': True}


def _h_set_gpu_power(cmd: dict) -> dict:
    level = cmd.get('level', 'max')
    if level not in ('max', 'med', 'min'):
        return {'ok': False, 'error': 'level must be max, med, or min'}
    with state._lock:
        state.gpu_power = level
    # Performance mode must be active before CTGP/DB unlock takes effect
    _apply_perf_mode()
    time.sleep(0.3)
    _apply_gpu_power()
    save_config()
    return {'ok': True}


def _h_set_cpu_power(cmd: dict) -> dict:
    try:
        watts = int(cmd.get('watts', 254))
        if not (1 <= watts <= 254):
            raise ValueError()
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'watts must be 1–254'}
    with state._lock:
        state.cpu_power = watts
    _apply_cpu_power()
    save_config()
    return {'ok': True}


def _h_set_gpu_clock(cmd: dict) -> dict:
    try:
        mhz = int(cmd.get('mhz', 0))
        if mhz < 0:
            raise ValueError()
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'mhz must be >= 0 (0 = reset)'}
    with state._lock:
        state.gpu_clock = mhz
    _apply_gpu_clock()
    save_config()
    return {'ok': True}


def _h_set_smoothing(cmd: dict) -> dict:
    presets = {'realtime': 1.0, 'high': 0.4, 'medium': 0.1, 'low': 0.04}
    name = cmd.get('level', 'high')
    if name not in presets:
        return {'ok': False, 'error': f'level must be one of {list(presets)}'}
    with state._lock:
        state.temp_smoothing = presets[name]
    save_config()
    return {'ok': True}


def _h_reload_config(_cmd: dict) -> dict:
    load_config()
    _apply_perf_mode()
    _apply_gpu_power()
    _apply_cpu_power()
    _apply_gpu_clock()
    return {'ok': True}


def _h_list_profiles(_cmd: dict) -> dict:
    profiles = [p.stem for p in sorted(PROFILES_DIR.glob('*.txt'))]
    return {'ok': True, 'profiles': profiles}


def _h_bios_probe(_cmd: dict) -> dict:
    ok = hp_bios.find_acpi_path()
    path = hp_bios._acpi_path
    fan_count = hp_bios.get_fan_count() if ok else None
    return {'ok': ok, 'acpi_path': path, 'fan_count': fan_count}


HANDLERS = {
    'status':          _h_status,
    'set_fan_control': _h_set_fan_control,
    'set_fan_profile': _h_set_fan_profile,
    'set_perf_mode':   _h_set_perf_mode,
    'set_gpu_power':   _h_set_gpu_power,
    'set_cpu_power':   _h_set_cpu_power,
    'set_gpu_clock':   _h_set_gpu_clock,
    'set_smoothing':   _h_set_smoothing,
    'reload_config':   _h_reload_config,
    'list_profiles':   _h_list_profiles,
    'bios_probe':      _h_bios_probe,
}

# ---------------------------------------------------------------------------
# Socket server
# ---------------------------------------------------------------------------
def serve_client(conn: socket.socket) -> None:
    try:
        data = b''
        conn.settimeout(5.0)
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
            if b'\n' in data:
                break
        if not data:
            return
        msg = json.loads(data.decode().strip())
        reply = handle_cmd(msg)
        conn.sendall((json.dumps(reply) + '\n').encode())
    except (json.JSONDecodeError, OSError) as e:
        log.debug('Client error: %s', e)
    finally:
        conn.close()


def server_loop(sock: socket.socket) -> None:
    while not state._stop.is_set():
        try:
            sock.settimeout(1.0)
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            t = threading.Thread(target=serve_client, args=(conn,), daemon=True)
            t.start()
        except OSError as e:
            if not state._stop.is_set():
                log.error('Socket error: %s', e)
            break


# ---------------------------------------------------------------------------
# Startup / shutdown
# ---------------------------------------------------------------------------
def apply_all_settings() -> None:
    """Push all configured settings to hardware on startup."""
    log.info('Probing BIOS WMI interface...')
    if not hp_bios.find_acpi_path():
        log.error('BIOS WMI not found! Fan/perf control unavailable.')
        return
    with state._lock:
        state.bios_ok = True
    log.info('Applying startup settings...')
    _apply_perf_mode()
    time.sleep(0.3)   # BIOS needs a moment after fan mode change before GPU power takes effect
    _apply_gpu_power()
    _apply_cpu_power()
    _apply_gpu_clock()
    # Re-arm fan control mode
    if state.fan_control == 'max':
        hp_bios.set_max_fan(True)
    elif state.fan_control != 'auto':
        hp_bios.set_max_fan(False)
        rpm = state.fan_control if isinstance(state.fan_control, int) else 0
        if rpm:
            hp_bios.set_fan_level(rpm, rpm)


def main() -> None:
    verbose = '--verbose' in sys.argv or '-v' in sys.argv
    setup_logging(verbose)
    log.info('hpctld starting...')

    if os.geteuid() != 0:
        log.error('hpctld must run as root (for BIOS WMI / acpi_call access).')
        sys.exit(1)

    # Ensure profiles directory exists with defaults
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    _write_default_profiles()

    load_config()
    _reload_profile()

    # Remove stale socket
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(SOCKET_PATH)
    os.chmod(SOCKET_PATH, 0o666)   # allow non-root hpctl clients
    sock.listen(8)
    log.info('Listening on %s', SOCKET_PATH)

    def _shutdown(signum, frame):
        log.info('Caught signal %d, shutting down...', signum)
        state._stop.set()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT,  _shutdown)

    # Start background threads
    threading.Thread(target=monitor_loop, daemon=True, name='monitor').start()
    # Small delay so monitor gets a first reading before fan loop starts
    time.sleep(0.5)

    apply_all_settings()

    threading.Thread(target=fan_loop, daemon=True, name='fanctl').start()
    server_loop(sock)

    log.info('hpctld stopped.')
    sock.close()
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)


# ---------------------------------------------------------------------------
# Default profile files
# ---------------------------------------------------------------------------
def _write_default_profiles() -> None:
    cool = PROFILES_DIR / 'cool.txt'
    silent = PROFILES_DIR / 'silent.txt'

    if not cool.exists():
        cool.write_text(
            'CPU,Fan1,Fan2,GPU,Fan1,Fan2\n'
            '30,0,0,20,0,0\n'
            '50,1600,1900,40,1600,1900\n'
            '60,2200,2500,50,2200,2500\n'
            '70,3000,3300,60,3000,3300\n'
            '80,4000,4300,70,4000,4300\n'
            '90,5200,5500,80,5200,5500\n'
            '100,6100,6400,90,6100,6400\n'
        )
        log.info('Created default cool.txt profile')

    if not silent.exists():
        silent.write_text(
            'CPU,Fan1,Fan2,GPU,Fan1,Fan2\n'
            '30,0,0,20,0,0\n'
            '55,0,0,45,0,0\n'
            '60,1600,1900,50,1600,1900\n'
            '70,2400,2700,60,2400,2700\n'
            '80,3200,3500,70,3200,3500\n'
            '90,4400,4700,80,4400,4700\n'
            '100,5600,5900,90,5600,5900\n'
        )
        log.info('Created default silent.txt profile')


if __name__ == '__main__':
    main()
