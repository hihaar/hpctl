#!/usr/bin/env python3
"""
hpctl - HP OMEN Hardware Control

Usage examples:
  hpctl status
  hpctl fan auto
  hpctl fan max
  hpctl fan 3200          # fixed RPM (multiple of 100, 0–6400)
  hpctl profile cool
  hpctl profile silent
  hpctl perf performance
  hpctl perf balanced
  hpctl gpu-power max     # CTGP+DB (full unlock)
  hpctl gpu-power med     # CTGP only
  hpctl gpu-power min     # base power only
  hpctl cpu-power 80      # set CPU TDP to 80W
  hpctl cpu-power max     # remove CPU TDP limit
  hpctl gpu-clock 0       # reset GPU clock limit
  hpctl gpu-clock 2000    # cap GPU at 2000 MHz
  hpctl smoothing high    # temp smoothing: realtime|high|medium|low
  hpctl profiles          # list available fan profiles
  hpctl bios-probe        # test BIOS WMI connection
"""

import json
import os
import socket
import sys

SOCKET_PATH = '/run/hpctld.sock'


def send_cmd(cmd: dict) -> dict:
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10.0)
        sock.connect(SOCKET_PATH)
        sock.sendall((json.dumps(cmd) + '\n').encode())
        data = b''
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
            if b'\n' in data:
                break
        sock.close()
        return json.loads(data.decode().strip())
    except FileNotFoundError:
        print('Error: hpctld is not running (socket not found).', file=sys.stderr)
        sys.exit(1)
    except (ConnectionRefusedError, OSError) as e:
        print(f'Error connecting to hpctld: {e}', file=sys.stderr)
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f'Invalid response from hpctld: {e}', file=sys.stderr)
        sys.exit(1)


def fmt_status(s: dict) -> str:
    bios = 'OK' if s.get('bios_ok') else 'NOT CONNECTED'
    fan_ctrl = s['fan_control']
    if isinstance(fan_ctrl, int):
        fan_str = f'fixed {fan_ctrl} RPM'
    else:
        fan_str = fan_ctrl
    gpu_temp = s['gpu_temp']
    gpu_info = f'{gpu_temp:.0f}°C  {s["gpu_power_draw"]:.1f}W'

    lines = [
        f'─── hpctl status ───────────────────────────',
        f'  BIOS WMI        : {bios}',
        f'  CPU temp        : {s["cpu_temp"]:.1f}°C',
        f'  GPU temp/power  : {gpu_info}',
        f'  Fan 1           : {s["fan1_rpm"]:>5} RPM',
        f'  Fan 2           : {s["fan2_rpm"]:>5} RPM',
        f'─── Fan control ────────────────────────────',
        f'  Mode            : {fan_str}',
        f'  Profile         : {s["fan_profile"]}',
        f'  Temp smoothing  : {s["temp_smoothing"]:.2f}',
        f'  Use GPU temp    : {s["use_gpu_temp"]}',
        f'─── Performance ────────────────────────────',
        f'  Perf mode       : {s["perf_mode"]}',
        f'  GPU power       : {s["gpu_power"]}',
        f'  CPU TDP         : {s["cpu_power"]} W',
        f'  GPU clock limit : {s["gpu_clock"] if s["gpu_clock"] else "none"} MHz',
        f'────────────────────────────────────────────',
    ]
    return '\n'.join(lines)


def die(msg: str) -> None:
    print(f'Error: {msg}', file=sys.stderr)
    sys.exit(1)


def check_ok(resp: dict) -> None:
    if not resp.get('ok'):
        die(resp.get('error', 'Unknown error from hpctld'))


def main() -> None:
    args = sys.argv[1:]

    if not args or args[0] in ('-h', '--help', 'help'):
        print(__doc__)
        sys.exit(0)

    cmd = args[0]

    # --- status ---
    if cmd == 'status':
        resp = send_cmd({'action': 'status'})
        check_ok(resp)
        print(fmt_status(resp['status']))

    # --- fan <mode|rpm> ---
    elif cmd == 'fan':
        if len(args) < 2:
            die('Usage: hpctl fan auto|max|<rpm>')
        mode = args[1]
        if mode in ('auto', 'max'):
            resp = send_cmd({'action': 'set_fan_control', 'mode': mode})
        else:
            try:
                rpm = int(mode)
                if rpm % 100 != 0 or not (0 <= rpm <= 6400):
                    die('RPM must be a multiple of 100 between 0 and 6400')
                resp = send_cmd({'action': 'set_fan_control', 'mode': rpm})
            except ValueError:
                die(f'Unknown fan mode: {mode!r}')
        check_ok(resp)
        print(f'Fan control set to: {mode}')

    # --- profile <name> ---
    elif cmd == 'profile':
        if len(args) < 2:
            die('Usage: hpctl profile <name>')
        resp = send_cmd({'action': 'set_fan_profile', 'profile': args[1]})
        check_ok(resp)
        print(f'Fan profile set to: {args[1]}')

    # --- profiles ---
    elif cmd == 'profiles':
        resp = send_cmd({'action': 'list_profiles'})
        check_ok(resp)
        print('Available fan profiles:')
        for p in resp['profiles']:
            print(f'  {p}')

    # --- perf <performance|balanced> ---
    elif cmd == 'perf':
        if len(args) < 2:
            die('Usage: hpctl perf performance|balanced')
        mode = args[1]
        resp = send_cmd({'action': 'set_perf_mode', 'mode': mode})
        check_ok(resp)
        print(f'Performance mode set to: {mode}')

    # --- gpu-power <max|med|min> ---
    elif cmd == 'gpu-power':
        if len(args) < 2:
            die('Usage: hpctl gpu-power max|med|min')
        level = args[1]
        resp = send_cmd({'action': 'set_gpu_power', 'level': level})
        check_ok(resp)
        labels = {'max': 'CTGP+DB (maximum)', 'med': 'CTGP only', 'min': 'base only'}
        print(f'GPU power set to: {labels.get(level, level)}')

    # --- cpu-power <watts|max> ---
    elif cmd == 'cpu-power':
        if len(args) < 2:
            die('Usage: hpctl cpu-power <watts|max>')
        val = args[1]
        watts = 254 if val == 'max' else int(val)
        resp = send_cmd({'action': 'set_cpu_power', 'watts': watts})
        check_ok(resp)
        print(f'CPU TDP set to: {watts} W')

    # --- gpu-clock <mhz|0> ---
    elif cmd == 'gpu-clock':
        if len(args) < 2:
            die('Usage: hpctl gpu-clock <mhz>  (0 = reset)')
        mhz = int(args[1])
        resp = send_cmd({'action': 'set_gpu_clock', 'mhz': mhz})
        check_ok(resp)
        print(f'GPU clock limit set to: {mhz} MHz' if mhz else 'GPU clock limit reset')

    # --- smoothing <realtime|high|medium|low> ---
    elif cmd == 'smoothing':
        if len(args) < 2:
            die('Usage: hpctl smoothing realtime|high|medium|low')
        resp = send_cmd({'action': 'set_smoothing', 'level': args[1]})
        check_ok(resp)
        print(f'Temperature smoothing set to: {args[1]}')

    # --- bios-probe ---
    elif cmd == 'bios-probe':
        resp = send_cmd({'action': 'bios_probe'})
        if resp.get('ok'):
            print(f'BIOS WMI found at: {resp["acpi_path"]}')
            fc = resp.get('fan_count')
            if fc is not None:
                print(f'Fan count: {fc}')
        else:
            print('BIOS WMI NOT found. Check:')
            print('  - acpi_call module is loaded:  lsmod | grep acpi_call')
            print('  - hpctld runs as root')
            print('  - ACPI path is one of: \\_SB.AMW0.WMAA (most common)')

    else:
        die(f'Unknown command: {cmd!r}\nRun "hpctl help" for usage.')


if __name__ == '__main__':
    main()
