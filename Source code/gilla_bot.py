"""
GILLA // Broadcast Console — Core Engine
Copyright (c) 2026 andrecmc. All Rights Reserved.
Canonical Repository: https://github.com/andrecmc/gilla-bot
License: Proprietary (see LICENSE)
Project ID: GILLA-BOT-ACMC-2026-V2.1
"""

__author__ = "andrecmc"
__copyright__ = "Copyright (c) 2026 andrecmc. All Rights Reserved."
__license__ = "All Rights Reserved"
__repo__ = "https://github.com/andrecmc/gilla-bot"
__project_id__ = "GILLA-BOT-ACMC-2026-V2.1"
__version__ = "2.1.0"

import argparse
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pygame

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
else:
    BASE_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = BASE_DIR

_external_audio = BASE_DIR / "gilla_warning_bot_v2.wav"
DEFAULT_AUDIO = _external_audio if _external_audio.is_file() else (RESOURCE_DIR / "gilla_warning_bot_v2.wav")
DEFAULT_PAUSE_SECONDS = 25
DEFAULT_RESTART_INTERVAL_SECONDS = 5 * 60  # 5 minutes
DEFAULT_KEEPAWAKE_INTERVAL_SECONDS = 60
GILLA_PACKAGE: str | None = "com.playgilla.gilla"  # Set to None to auto-detect.
GILLA_ACTIVITY: str | None = "com.gilla.guard.GillaGameActivity"
WIRELESS_ADB_TARGET: str | None = "192.168.68.81:5555"


def find_adb() -> str | None:
    """Return the adb executable path (bundled, PATH, or default Android SDK location)."""
    bundled = RESOURCE_DIR / "platform-tools" / "adb.exe"
    if bundled.is_file():
        return str(bundled)
    adb = shutil.which("adb")
    if adb:
        return adb
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidate = Path(local_app_data) / "Android" / "Sdk" / "platform-tools" / "adb.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def run_adb(adb_path: str, *args: str, timeout: int = 15) -> subprocess.CompletedProcess:
    cmd = [adb_path, *args]
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kwargs)


def get_usb_serial(adb_path: str) -> str | None:
    """Return the USB-connected Quest serial (no ':') if plugged in, ignoring wireless entries."""
    res = run_adb(adb_path, "devices")
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "device" and ":" not in parts[0]:
            return parts[0]
    return None


def get_quest_wifi_ip(adb_path: str, serial: str) -> str | None:
    """Return the Quest's current wlan0 IPv4 address if connected to Wi-Fi."""
    import re
    res = run_adb(adb_path, "-s", serial, "shell", "ip", "-f", "inet", "addr", "show", "wlan0", timeout=6)
    if res.returncode == 0:
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", res.stdout or "")
        if m:
            return m.group(1)
    # Fallback: parse 'ip route'
    res2 = run_adb(adb_path, "-s", serial, "shell", "ip", "route", timeout=6)
    if res2.returncode == 0:
        m2 = re.search(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)", res2.stdout or "")
        if m2:
            return m2.group(1)
    return None


def ensure_wireless_adb_ready(adb_path: str, usb_serial: str, old_target: str | None = None) -> tuple[str | None, bool]:
    """Check the Quest's live Wi-Fi IP over USB, enable tcpip 5555, and connect wirelessly.

    Returns (target_ip_port, ip_changed).
    """
    if ":" in usb_serial:
        return usb_serial, False
    ip = get_quest_wifi_ip(adb_path, usb_serial)
    if not ip:
        return None, False
    target = f"{ip}:5555"
    old_clean = (old_target or "").strip()
    changed = bool(old_clean != target)
    if changed and old_clean and ":" in old_clean:
        try:
            run_adb(adb_path, "disconnect", old_clean, timeout=4)
        except Exception:
            pass
    # Always verify the wireless endpoint is connected and listening.
    res = run_adb(adb_path, "devices")
    if res.returncode == 0 and f"{target}\tdevice" in res.stdout:
        return target, changed
    run_adb(adb_path, "-s", usb_serial, "tcpip", "5555", timeout=8)
    time.sleep(1.5)
    run_adb(adb_path, "connect", target, timeout=6)
    return target, changed


def get_connected_device(adb_path: str, wireless_target: str | None = None) -> str | None:
    res = run_adb(adb_path, "devices")
    if res.returncode != 0:
        return None
    devices = []
    for line in res.stdout.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    # Prefer wireless TCP/IP device so unplugging USB doesn't interrupt the session.
    for d in devices:
        if ":" in d:
            return d
    if devices:
        return devices[0]
    # Attempt to reconnect to saved wireless target if nothing is attached.
    if wireless_target:
        try:
            run_adb(adb_path, "connect", wireless_target, timeout=3)
        except Exception:
            pass
        res2 = run_adb(adb_path, "devices")
        if res2.returncode == 0:
            for line in res2.stdout.splitlines()[1:]:
                parts = line.strip().split()
                if len(parts) >= 2 and parts[1] == "device" and parts[0] == wireless_target:
                    return parts[0]
    return None


def detect_gilla_package(adb_path: str, serial: str) -> str | None:
    res = run_adb(adb_path, "-s", serial, "shell", "pm", "list", "packages")
    if res.returncode != 0:
        return None
    matches = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            pkg = line.removeprefix("package:").strip()
            if "gilla" in pkg.lower():
                matches.append(pkg)
    if not matches:
        return None
    if len(matches) > 1:
        print(f"[ADB] Multiple GILLA packages found: {matches}. Using '{matches[0]}'. "
              "Pass --package to override.")
    return matches[0]


def apply_never_sleep_settings(adb_path: str, serial: str) -> None:
    """Configure Android / Horizon OS settings so the Quest 2 won't sleep on its own."""
    commands = [
        ("shell", "svc", "power", "stayon", "true"),
        ("shell", "settings", "put", "system", "screen_off_timeout", "2147483647"),
        ("shell", "settings", "put", "global", "stay_on_while_plugged_in", "15"),
        ("shell", "settings", "put", "secure", "sleep_timeout", "-1"),
        ("shell", "settings", "put", "global", "wifi_sleep_policy", "2"),
        ("shell", "settings", "put", "secure", "screensaver_enabled", "0"),
        ("shell", "dumpsys", "deviceidle", "disable"),
    ]
    for cmd in commands:
        run_adb(adb_path, "-s", serial, *cmd)
    print(f"[ADB] Applied never-sleep settings to {serial}.", flush=True)


def check_battery_warning(adb_path: str, serial: str) -> None:
    res = run_adb(adb_path, "-s", serial, "shell", "dumpsys", "battery")
    if res.returncode != 0:
        return
    level = None
    weak = False
    for line in res.stdout.splitlines():
        s = line.strip()
        if s.startswith("level:"):
            try:
                level = int(s.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif s.startswith("Weak Charger:") and "true" in s.lower():
            weak = True
    if level is not None and level <= 20:
        print(f"[Battery] WARNING: Quest battery is low ({level}%). Plug into a stronger charger!", flush=True)
    elif weak and level is not None:
        print(f"[Battery] Notice: Quest at {level}% (Weak Charger detected — may slowly drain).", flush=True)


def keep_quest_awake(adb_path: str, serial: str) -> None:
    # Keep screen on while powered, simulate headset worn (prox_close) so Horizon OS / VR apps
    # stay focused instead of pausing or sleeping, and send a wake keyevent.
    run_adb(adb_path, "-s", serial, "shell", "svc", "power", "stayon", "true")
    run_adb(adb_path, "-s", serial, "shell", "am", "broadcast", "-a", "com.oculus.vrpowermanager.prox_close")
    res = run_adb(adb_path, "-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
    if res.returncode == 0:
        print(f"[ADB] Keep-awake ping sent to {serial}.", flush=True)
    else:
        print(f"[ADB] Keep-awake warning: {res.stderr.strip() or res.stdout.strip()}", flush=True)
    check_battery_warning(adb_path, serial)


def launch_gilla(adb_path: str, serial: str, package: str) -> bool:
    print(f"[ADB] Opening {package} on {serial}...", flush=True)
    if package == GILLA_PACKAGE and GILLA_ACTIVITY:
        res = run_adb(
            adb_path, "-s", serial, "shell",
            "am", "start", "-n", f"{package}/{GILLA_ACTIVITY}",
        )
    else:
        res = run_adb(
            adb_path, "-s", serial, "shell",
            "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1",
        )
    if res.returncode == 0:
        print(f"[ADB] Launched {package}.", flush=True)
        return True
    print(f"[ADB] Failed to launch {package}: {res.stderr.strip() or res.stdout.strip()}", flush=True)
    return False


def restart_gilla(adb_path: str, serial: str, package: str) -> bool:
    print(f"[ADB] Restarting {package} on {serial}...", flush=True)
    run_adb(adb_path, "-s", serial, "shell", "am", "force-stop", package)
    time.sleep(2)
    run_adb(adb_path, "-s", serial, "shell", "am", "broadcast", "-a", "com.oculus.vrpowermanager.prox_close")
    return launch_gilla(adb_path, serial, package)


def get_app_pid_and_uid(adb_path: str, serial: str, package: str) -> tuple[str | None, str | None]:
    res = run_adb(adb_path, "-s", serial, "shell", "pidof", package)
    if res.returncode != 0 or not res.stdout.strip():
        return None, None
    pid = res.stdout.strip().split()[0]
    uid_res = run_adb(adb_path, "-s", serial, "shell", "stat", "-c", "%u", f"/proc/{pid}")
    uid = uid_res.stdout.strip() if uid_res.returncode == 0 and uid_res.stdout.strip().isdigit() else None
    return pid, uid


def is_app_focused(adb_path: str, serial: str, package: str) -> bool:
    res = run_adb(adb_path, "-s", serial, "shell", "dumpsys", "window")
    if res.returncode != 0:
        return False
    for line in res.stdout.splitlines():
        if "mCurrentFocus=" in line and package in line:
            return True
    return False


def count_connected_udp_sockets(adb_path: str, serial: str, uid: str) -> int:
    """Count connected (state 01) UDP sockets owned by uid (IPv4 + IPv6)."""
    count = 0
    for table in ("/proc/net/udp", "/proc/net/udp6"):
        res = run_adb(adb_path, "-s", serial, "shell", "cat", table)
        if res.returncode != 0:
            continue
        for line in res.stdout.splitlines()[1:]:
            parts = line.split()
            # Columns: sl, local_address, rem_address, st, ..., uid (index 7)
            if len(parts) >= 8 and parts[3] == "01" and parts[7] == uid:
                count += 1
    return count


def is_app_mic_active(adb_path: str, serial: str, package: str) -> bool:
    """Return True if dumpsys audio shows an active, unsilenced AudioRecord session for package."""
    res = run_adb(adb_path, "-s", serial, "shell", "dumpsys", "audio")
    if res.returncode != 0:
        return False
    for line in res.stdout.splitlines():
        if f"pack:{package}" in line and "source client=" in line and "silenced:false" in line:
            return True
    return False


def check_gilla_lobby_status(adb_path: str, serial: str, package: str) -> tuple[bool, str]:
    """Check whether GILLA is currently open and inside a multiplayer lobby.

    Empirically on GILLA v95 (com.playgilla.gilla):
    - While logging in / loading: 0 connected UDP sockets, no AudioRecord session.
    - While connecting to a room: 1 connected UDP socket (Photon port 27002), no AudioRecord yet.
    - Inside a lobby: >= 2 connected UDP sockets (game + voice) and/or active unsilenced AudioRecord.
    """
    pid, uid = get_app_pid_and_uid(adb_path, serial, package)
    if not pid or not uid:
        return False, "not running"

    udp_count = count_connected_udp_sockets(adb_path, serial, uid)
    mic_active = is_app_mic_active(adb_path, serial, package)

    in_lobby = udp_count >= 2 or (udp_count >= 1 and mic_active)
    detail = f"pid={pid}, udp={udp_count}, mic={'on' if mic_active else 'off'}"
    return in_lobby, detail


def adb_worker(
    stop_event: threading.Event,
    in_lobby_event: threading.Event,
    configured_package: str | None,
    restart_interval: float,
    keepawake_interval: float,
    lobby_poll_interval: float,
    wireless_target: str | None = WIRELESS_ADB_TARGET,
) -> None:
    adb_path = find_adb()
    if not adb_path:
        print("[ADB] ERROR: 'adb' not found. Install Android Platform Tools and add it to PATH.", flush=True)
        return

    next_keepawake = 0.0
    next_restart = time.monotonic() + restart_interval
    next_lobby_check = 0.0
    package = configured_package
    last_serial: str | None = None
    last_in_lobby: bool | None = None
    last_detail: str = ""
    ensured_open = False

    while not stop_event.is_set():
        now = time.monotonic()
        try:
            serial = get_connected_device(adb_path, wireless_target)
        except Exception as exc:
            print(f"[ADB] Error checking devices: {exc}", flush=True)
            in_lobby_event.clear()
            stop_event.wait(5)
            continue

        if not serial:
            in_lobby_event.clear()
            ensured_open = False
            if last_serial is not None:
                print("[ADB] Quest disconnected. Waiting for device...", flush=True)
                last_serial = None
            else:
                print("[ADB] No Quest connected/authorized. Waiting...", flush=True)
            stop_event.wait(10)
            continue

        if serial != last_serial:
            print(f"[ADB] Connected to Quest: {serial}", flush=True)
            last_serial = serial
            last_in_lobby = None
            ensured_open = False
            next_keepawake = 0.0
            next_lobby_check = 0.0
            next_restart = time.monotonic() + restart_interval
            try:
                apply_never_sleep_settings(adb_path, serial)
            except Exception as exc:
                print(f"[ADB] Error applying never-sleep settings: {exc}", flush=True)
            if not package:
                package = detect_gilla_package(adb_path, serial)
                if package:
                    print(f"[ADB] Auto-detected GILLA package: {package}", flush=True)
                else:
                    print("[ADB] Could not auto-detect a package containing 'gilla'. "
                          "Pass --package <name> or set GILLA_PACKAGE in gilla_bot.py.", flush=True)

        if now >= next_keepawake:
            try:
                keep_quest_awake(adb_path, serial)
            except Exception as exc:
                print(f"[ADB] Keep-awake error: {exc}", flush=True)
            next_keepawake = time.monotonic() + keepawake_interval

        # Periodic 5-minute restart.
        if package and now >= next_restart:
            in_lobby_event.clear()
            last_in_lobby = False
            try:
                restart_gilla(adb_path, serial, package)
            except Exception as exc:
                print(f"[ADB] Restart error: {exc}", flush=True)
            next_restart = time.monotonic() + restart_interval
            next_lobby_check = time.monotonic() + 5

        # Before checking for a lobby, always ensure GILLA is actually open and focused.
        if package and now >= next_lobby_check:
            try:
                if not is_app_focused(adb_path, serial, package):
                    in_lobby_event.clear()
                    if last_in_lobby is not False or last_detail != "not in GILLA":
                        print(f"[ADB] Not in {package} — opening/focusing it first...", flush=True)
                    last_in_lobby = False
                    last_detail = "not in GILLA"
                    run_adb(adb_path, "-s", serial, "shell", "am", "broadcast", "-a", "com.oculus.vrpowermanager.prox_close")
                    launch_gilla(adb_path, serial, package)
                    next_lobby_check = time.monotonic() + 4
                    stop_event.wait(1)
                    continue

                in_lobby, detail = check_gilla_lobby_status(adb_path, serial, package)
                if in_lobby != last_in_lobby or (not in_lobby and detail != last_detail):
                    if in_lobby:
                        print(f"[Lobby] GILLA is IN A LOBBY ({detail}). Audio enabled!", flush=True)
                    else:
                        print(f"[Lobby] Waiting for GILLA lobby ({detail})...", flush=True)
                last_in_lobby = in_lobby
                last_detail = detail
                if in_lobby:
                    in_lobby_event.set()
                else:
                    in_lobby_event.clear()
            except Exception as exc:
                print(f"[Lobby] Check error: {exc}", flush=True)
            next_lobby_check = time.monotonic() + lobby_poll_interval

        stop_event.wait(1)


def wait_while_in_lobby(
    duration: float,
    stop_event: threading.Event,
    in_lobby_event: threading.Event,
) -> bool:
    """Sleep up to duration seconds; return False early if stopping or lobby is left."""
    deadline = time.monotonic() + duration
    while not stop_event.is_set():
        if not in_lobby_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        stop_event.wait(min(0.5, remaining))
    return False


def play_audio_loop(
    audio_path: Path,
    pause_seconds: float,
    stop_event: threading.Event,
    in_lobby_event: threading.Event,
    max_loops: int = 0,
) -> None:
    if not audio_path.is_file():
        print(f"[Audio] ERROR: File not found: {audio_path}", file=sys.stderr, flush=True)
        sys.exit(1)

    pygame.mixer.init()
    try:
        sound = pygame.mixer.Sound(str(audio_path))
        duration = sound.get_length()
        print(f"[Audio] Loaded {audio_path.name} ({duration:.2f}s). Pause between plays: {pause_seconds:.0f}s.", flush=True)

        play_count = 0
        while not stop_event.is_set():
            if not in_lobby_event.is_set():
                stop_event.wait(0.5)
                continue

            play_count += 1
            print(f"[Audio] Play #{play_count} started ({time.strftime('%H:%M:%S')})...", flush=True)
            channel = sound.play()
            while channel is not None and channel.get_busy() and not stop_event.is_set():
                if not in_lobby_event.is_set():
                    channel.stop()
                    print(f"[Audio] Play #{play_count} paused (left lobby / restarting).", flush=True)
                    break
                stop_event.wait(0.25)

            if stop_event.is_set():
                break
            if not in_lobby_event.is_set():
                continue

            print(f"[Audio] Play #{play_count} finished ({time.strftime('%H:%M:%S')}).", flush=True)
            if max_loops > 0 and play_count >= max_loops:
                break

            print(f"[Audio] Waiting {pause_seconds:.0f}s before next play...", flush=True)
            wait_while_in_lobby(pause_seconds, stop_event, in_lobby_event)
    finally:
        pygame.mixer.stop()
        pygame.mixer.quit()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="GILLA Warning Bot")
    parser.add_argument(
        "--audio-only",
        action="store_true",
        help="Play the warning audio loop without running any ADB commands or lobby checks.",
    )
    parser.add_argument(
        "--audio",
        type=Path,
        default=DEFAULT_AUDIO,
        help=f"Path to audio file (default: {DEFAULT_AUDIO.name}).",
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=DEFAULT_PAUSE_SECONDS,
        help=f"Seconds to pause between plays (default: {DEFAULT_PAUSE_SECONDS}).",
    )
    parser.add_argument(
        "--restart-interval",
        type=float,
        default=DEFAULT_RESTART_INTERVAL_SECONDS,
        help=f"Seconds between GILLA restarts via ADB (default: {DEFAULT_RESTART_INTERVAL_SECONDS}).",
    )
    parser.add_argument(
        "--keepawake-interval",
        type=float,
        default=DEFAULT_KEEPAWAKE_INTERVAL_SECONDS,
        help=f"Seconds between Quest keep-awake pings (default: {DEFAULT_KEEPAWAKE_INTERVAL_SECONDS}).",
    )
    parser.add_argument(
        "--lobby-poll-interval",
        type=float,
        default=2.0,
        help="Seconds between ADB lobby detection checks (default: 2.0).",
    )
    parser.add_argument(
        "--package",
        type=str,
        default=GILLA_PACKAGE,
        help="Android package name for GILLA (auto-detected if omitted).",
    )
    parser.add_argument(
        "--wireless-target",
        type=str,
        default=WIRELESS_ADB_TARGET,
        help="Optional Quest Wireless ADB target (ip:port) to reconnect to.",
    )
    parser.add_argument(
        "--loops",
        type=int,
        default=0,
        help="Number of times to play audio (0 = loop forever).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    stop_event = threading.Event()
    in_lobby_event = threading.Event()
    adb_thread: threading.Thread | None = None

    print("=== GILLA Warning Bot ===", flush=True)
    if args.audio_only:
        print("[Mode] Audio-only (ADB & lobby check disabled).", flush=True)
        in_lobby_event.set()
    else:
        print(
            f"[Mode] Full (open GILLA, play only in lobby, keep-awake every {args.keepawake_interval:.0f}s, "
            f"restart every {args.restart_interval:.0f}s).",
            flush=True,
        )
        adb_thread = threading.Thread(
            target=adb_worker,
            args=(
                stop_event,
                in_lobby_event,
                args.package,
                args.restart_interval,
                args.keepawake_interval,
                args.lobby_poll_interval,
                args.wireless_target,
            ),
            daemon=True,
        )
        adb_thread.start()

    try:
        play_audio_loop(args.audio, args.pause, stop_event, in_lobby_event, max_loops=args.loops)
    except KeyboardInterrupt:
        print("\n[Bot] Stopping...", flush=True)
        stop_event.set()
        if adb_thread is not None:
            adb_thread.join(timeout=3)
    print("[Bot] Exited cleanly.", flush=True)


if __name__ == "__main__":
    main()
