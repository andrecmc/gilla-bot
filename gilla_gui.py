"""
GILLA // Broadcast Console — Desktop GUI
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

import base64
import io
import os
import shutil
import subprocess
import threading
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np
import pygame
import sounddevice as sd
import webview

from gilla_bot import (
    BASE_DIR,
    DEFAULT_AUDIO,
    DEFAULT_KEEPAWAKE_INTERVAL_SECONDS,
    DEFAULT_PAUSE_SECONDS,
    DEFAULT_RESTART_INTERVAL_SECONDS,
    GILLA_PACKAGE,
    RESOURCE_DIR,
    apply_never_sleep_settings,
    count_connected_udp_sockets,
    detect_gilla_package,
    find_adb,
    get_app_pid_and_uid,
    get_connected_device,
    is_app_focused,
    is_app_mic_active,
    launch_gilla,
    restart_gilla,
    run_adb,
)

UI_HTML = RESOURCE_DIR / "ui" / "index.html"
RECORDINGS_DIR = Path.home() / "Downloads" / "gilla_recordings"


def list_input_devices() -> list[dict]:
    """Return available Windows audio input devices for recording player responses."""
    out: list[dict] = []
    seen: set[str] = set()
    try:
        devices = sd.query_devices()
        for i, d in enumerate(devices):
            if d["max_input_channels"] <= 0:
                continue
            api = sd.query_hostapis(d["hostapi"])["name"]
            if api not in ("MME", "Windows WASAPI"):
                continue
            name = str(d["name"]).strip()
            if name.lower().startswith("microsoft sound mapper"):
                continue
            key = f"{name.lower()}|{api}"
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "index": i,
                "name": name,
                "api": api,
                "channels": int(min(2, d["max_input_channels"])),
                "samplerate": int(round(d["default_samplerate"])),
            })
    except Exception:
        pass
    return out


def get_battery_info(adb_path: str, serial: str) -> tuple[int | None, bool]:
    res = run_adb(adb_path, "-s", serial, "shell", "dumpsys", "battery")
    if res.returncode != 0:
        return None, False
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
    return level, weak


def find_scrcpy() -> str | None:
    """Locate scrcpy (bundled inside EXE, PATH, or WinGet package dir)."""
    bundled = RESOURCE_DIR / "scrcpy" / "scrcpy.exe"
    if bundled.is_file():
        return str(bundled)
    found = shutil.which("scrcpy")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        pkg_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if pkg_root.is_dir():
            for match in pkg_root.rglob("scrcpy.exe"):
                return str(match)
    return None


def find_ffmpeg() -> str | None:
    """Locate ffmpeg (bundled inside EXE, via imageio_ffmpeg, or in PATH)."""
    bundled = RESOURCE_DIR / "ffmpeg" / "ffmpeg.exe"
    if bundled.is_file():
        return str(bundled)
    try:
        import imageio_ffmpeg
        path = imageio_ffmpeg.get_ffmpeg_exe()
        if path and Path(path).is_file():
            return path
    except Exception:
        pass
    return shutil.which("ffmpeg")


class BotController:
    """Python API exposed to the pywebview frontend."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._adb_thread: threading.Thread | None = None
        self._audio_path: Path = DEFAULT_AUDIO
        self._audio_duration: float = 23.93
        self._sound: pygame.mixer.Sound | None = None

        # Config
        self.volume = 1.0
        self.pause_seconds = float(DEFAULT_PAUSE_SECONDS)
        self.lobby_stay_seconds = float(DEFAULT_RESTART_INTERVAL_SECONDS)  # Default 300s (5m)
        self.wireless_target = "192.168.68.81:5555"
        self.package = GILLA_PACKAGE or "com.playgilla.gilla"
        self.audio_only = False

        # Mirror state
        self.mirror_enabled = True
        self.mirror_mode = "left"  # "left" | "stereo"
        self._mirror_lock = threading.Lock()
        self._mirror_restart = threading.Event()
        self._mirror_frame: str | None = None
        self._mirror_seq = 0
        self._mirror_fps = 0.0
        self._mirror_status = "waiting"
        self._mirror_serial: str | None = None

        # Auto lobby recording state (saved on PC)
        self.record_enabled = True
        self.record_input_device: str | int | None = "quest_output"  # Default: Quest internal audio via scrcpy
        self.recording_active = False
        self.recordings_count = 0
        self._rec_lock = threading.Lock()
        self._rec_h264_file = None
        self._rec_h264_path: Path | None = None
        self._rec_audio_path: Path | None = None
        self._rec_out_path: Path | None = None
        self._rec_audio_stop = threading.Event()
        self._rec_audio_thread: threading.Thread | None = None
        self._rec_scrcpy_proc: subprocess.Popen | None = None
        self._rec_start_time: float | None = None
        self._input_devices = list_input_devices()
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)

        # Live telemetry
        self.running = False
        self.phase = "idle"
        self.serial: str | None = None
        self.in_lobby = False
        self.udp_count = 0
        self.mic_active = False
        self.battery: int | None = None
        self.weak_charger = False
        self.play_count = 0
        self.hop_count = 0
        self.audio_ring_label = "Next Play"
        self.audio_ring_text = "--s"
        self.audio_ring_progress = 0.0
        self.stay_remaining: float | None = None
        self.stay_progress = 0.0
        self._manual_hop_requested = False
        self._lobby_deadline: float | None = None
        self._logs: deque[dict] = deque(maxlen=250)

        pygame.mixer.init()
        try:
            if self._audio_path.is_file():
                self._sound = pygame.mixer.Sound(str(self._audio_path))
                self._audio_duration = float(self._sound.get_length())
        except Exception as exc:
            self.log(f"[Audio] Failed to preload audio: {exc}")

        # Start mirror & 60s battery threads so preview + battery work even before pressing Start!
        self._battery_wake = threading.Event()
        self._mirror_thread = threading.Thread(target=self._mirror_loop, daemon=True)
        self._mirror_thread.start()
        self._battery_thread = threading.Thread(target=self._battery_loop, daemon=True)
        self._battery_thread.start()

        self.log("[System] Console initialized. Ready to broadcast.")

    def log(self, msg: str) -> None:
        with self._lock:
            self._logs.append({"ts": time.strftime("%H:%M:%S"), "msg": msg})

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()

    def update_config(self, cfg: dict) -> dict:
        with self._lock:
            if "volume" in cfg:
                self.volume = max(0.0, min(1.0, float(cfg["volume"])))
                if self._sound is not None:
                    self._sound.set_volume(self.volume)
            if "pause_seconds" in cfg:
                self.pause_seconds = max(1.0, float(cfg["pause_seconds"]))
            if "lobby_stay_seconds" in cfg:
                new_stay = max(30.0, min(900.0, float(cfg["lobby_stay_seconds"])))
                if new_stay != self.lobby_stay_seconds:
                    self.lobby_stay_seconds = new_stay
                    # Live-adjust active lobby deadline if currently inside a lobby.
                    if self.in_lobby and self._lobby_deadline is not None:
                        self._lobby_deadline = min(self._lobby_deadline, time.monotonic() + new_stay)
            elif "restart_minutes" in cfg:
                self.lobby_stay_seconds = max(30.0, float(cfg["restart_minutes"]) * 60.0)
            if "wireless_target" in cfg:
                self.wireless_target = str(cfg["wireless_target"]).strip()
            if "package" in cfg:
                self.package = str(cfg["package"]).strip() or "com.playgilla.gilla"
            if "audio_only" in cfg:
                self.audio_only = bool(cfg["audio_only"])
            if "record_enabled" in cfg:
                self.record_enabled = bool(cfg["record_enabled"])
                if not self.record_enabled and self.recording_active:
                    self._stop_lobby_recording()
            if "record_input_device" in cfg:
                val = cfg["record_input_device"]
                if val == "quest_output":
                    self.record_input_device = "quest_output"
                elif val in (None, "", "none", -1, "-1"):
                    self.record_input_device = None
                else:
                    self.record_input_device = int(val)
        return {"ok": True}

    def get_input_devices(self) -> list[dict]:
        self._input_devices = list_input_devices()
        return self._input_devices

    def open_recordings_folder(self) -> dict:
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(RECORDINGS_DIR))
        except Exception as exc:
            self.log(f"[Rec] Could not open recordings folder: {exc}")
        return {"ok": True}

    def _start_lobby_recording(self) -> None:
        if not self.record_enabled:
            return
        with self._rec_lock:
            if self.recording_active:
                return
            RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y-%m-%d_%H-%M-%S")
            stem = f"lobby_{ts}_hop{self.hop_count}"
            self._rec_h264_path = RECORDINGS_DIR / f".tmp_{stem}.h264"
            self._rec_out_path = RECORDINGS_DIR / f"{stem}.mp4"
            try:
                self._rec_h264_file = open(self._rec_h264_path, "wb")
            except Exception as exc:
                self.log(f"[Rec] Failed to open video file: {exc}")
                return
            self.recording_active = True
            self._rec_start_time = time.monotonic()
            self._rec_audio_stop.clear()
            if self.mirror_enabled:
                self._mirror_restart.set()

            if self.record_input_device == "quest_output":
                self._rec_audio_path = RECORDINGS_DIR / f".tmp_{stem}.mka"
                started = self._start_scrcpy_audio(self._rec_audio_path)
                if started:
                    self.log(f"[Rec] Recording Quest video + internal VR audio -> {self._rec_out_path.name}")
                else:
                    self._rec_audio_path = None
                    self.log(f"[Rec] Recording Quest video only (scrcpy audio unavailable) -> {self._rec_out_path.name}")
            elif isinstance(self.record_input_device, int):
                self._rec_audio_path = RECORDINGS_DIR / f".tmp_{stem}.wav"
                self._rec_audio_thread = threading.Thread(
                    target=self._record_response_audio_thread,
                    args=(self.record_input_device, self._rec_audio_path),
                    daemon=True,
                )
                self._rec_audio_thread.start()
                self.log(f"[Rec] Recording Quest video + PC mic -> {self._rec_out_path.name}")
            else:
                self._rec_audio_path = None
                self.log(f"[Rec] Recording Quest video only -> {self._rec_out_path.name}")

    def _start_scrcpy_audio(self, out_mka: Path) -> bool:
        scrcpy_path = find_scrcpy()
        adb_path = find_adb()
        serial = self.serial or self._mirror_serial
        if not scrcpy_path or not serial:
            return False
        env = os.environ.copy()
        if adb_path:
            env["ADB"] = adb_path
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self._rec_scrcpy_proc = subprocess.Popen(
                [
                    scrcpy_path,
                    "-s", serial,
                    "--audio-source=output",
                    "--audio-buffer=200",
                    "--no-video",
                    "--no-playback",
                    f"--record={out_mka}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                creationflags=creationflags,
            )
            return True
        except Exception as exc:
            self.log(f"[Rec] Failed to start scrcpy audio: {exc}")
            self._rec_scrcpy_proc = None
            return False

    def _record_response_audio_thread(self, device_index: int, wav_path: Path) -> None:
        try:
            dev_info = sd.query_devices(device_index)
            sr = int(round(dev_info["default_samplerate"]))
            ch = int(min(2, max(1, dev_info["max_input_channels"])))
            frames: list[np.ndarray] = []

            def callback(indata, frame_count, time_info, status):
                frames.append(indata.copy())

            with sd.InputStream(samplerate=sr, device=device_index, channels=ch, dtype="int16", callback=callback):
                while not self._rec_audio_stop.is_set() and not self._shutdown_event.is_set():
                    self._rec_audio_stop.wait(0.2)

            if frames:
                audio = np.concatenate(frames, axis=0)
                with wave.open(str(wav_path), "wb") as wf:
                    wf.setnchannels(ch)
                    wf.setsampwidth(2)
                    wf.setframerate(sr)
                    wf.writeframes(audio.tobytes())
        except Exception as exc:
            self.log(f"[Rec] Response audio capture error: {exc}")

    def _stop_lobby_recording(self) -> None:
        with self._rec_lock:
            if not self.recording_active:
                return
            self.recording_active = False
            self._rec_start_time = None
            h264_file = self._rec_h264_file
            self._rec_h264_file = None
            h264_path = self._rec_h264_path
            audio_path = self._rec_audio_path
            out_path = self._rec_out_path
            audio_thread = self._rec_audio_thread
            self._rec_audio_thread = None
            scrcpy_proc = self._rec_scrcpy_proc
            self._rec_scrcpy_proc = None

        self._rec_audio_stop.set()
        if h264_file is not None:
            try:
                h264_file.flush()
                h264_file.close()
            except Exception:
                pass
        if scrcpy_proc is not None:
            try:
                scrcpy_proc.terminate()
                scrcpy_proc.wait(timeout=3.0)
            except Exception:
                try:
                    scrcpy_proc.kill()
                except Exception:
                    pass
        if audio_thread is not None:
            audio_thread.join(timeout=3.0)

        if h264_path and out_path:
            threading.Thread(
                target=self._mux_recording_thread,
                args=(h264_path, audio_path, out_path),
                daemon=True,
            ).start()

    def _mux_recording_thread(self, h264_path: Path, audio_path: Path | None, out_path: Path) -> None:
        ffmpeg_path = find_ffmpeg()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            has_video = h264_path.is_file() and h264_path.stat().st_size > 1024
            has_audio = audio_path is not None and audio_path.is_file() and audio_path.stat().st_size > 256

            if not ffmpeg_path or (not has_video and not has_audio):
                if has_audio and audio_path is not None:
                    fallback = out_path.with_suffix(audio_path.suffix)
                    audio_path.replace(fallback)
                    self.recordings_count += 1
                    self.log(f"[Rec] Saved response audio only: {fallback.name}")
                else:
                    self.log("[Rec] Recording skipped (empty capture).")
                return

            if has_video and has_audio and audio_path is not None:
                cmd = [
                    ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "h264", "-i", str(h264_path),
                    "-i", str(audio_path),
                    "-vf", "crop=iw/2:ih:0:0",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                    "-c:a", "aac", "-b:a", "128k",
                    "-shortest",
                    "-movflags", "+faststart",
                    str(out_path),
                ]
            elif has_video:
                cmd = [
                    ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "h264", "-i", str(h264_path),
                    "-vf", "crop=iw/2:ih:0:0",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                    "-movflags", "+faststart",
                    str(out_path),
                ]
            else:
                fallback = out_path.with_suffix(audio_path.suffix)
                audio_path.replace(fallback)
                self.recordings_count += 1
                self.log(f"[Rec] Saved response audio: {fallback.name}")
                return

            res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, creationflags=creationflags)
            if res.returncode == 0 and out_path.is_file():
                self.recordings_count += 1
                size_mb = out_path.stat().st_size / (1024 * 1024)
                self.log(f"[Rec] Saved lobby clip: {out_path.name} ({size_mb:.1f} MB)")
            else:
                self.log(f"[Rec] Mux failed: {(res.stderr or '').strip()[:160]}")
        except Exception as exc:
            self.log(f"[Rec] Save error: {exc}")
        finally:
            for tmp in (h264_path, audio_path):
                if tmp is not None and tmp.is_file():
                    try:
                        tmp.unlink()
                    except Exception:
                        pass

    def connect_vr(self) -> dict:
        """Actively try to connect to the Quest (Wireless ADB + USB) and refresh battery."""
        threading.Thread(target=self._connect_vr_thread, daemon=True).start()
        return {"ok": True}

    def _connect_vr_thread(self) -> None:
        adb_path = find_adb()
        if not adb_path:
            self.log("[ADB] ERROR: adb.exe not found.")
            return
        target = self.wireless_target.strip()
        if target:
            self.log(f"[ADB] Trying Wireless ADB connect to {target}...")
            try:
                res = run_adb(adb_path, "connect", target, timeout=6)
                out = (res.stdout or res.stderr).strip()
                if out:
                    self.log(f"[ADB] {out}")
            except Exception as exc:
                self.log(f"[ADB] Connect attempt error: {exc}")

        serial = get_connected_device(adb_path, target or None)
        if not serial:
            self.serial = None
            self.log("[ADB] Could not find an authorized Quest. Check USB cable, Wi-Fi IP, or headset prompt.")
            return

        self.serial = serial
        self._mirror_serial = serial
        self._mirror_restart.set()
        level, weak = get_battery_info(adb_path, serial)
        self.battery = level
        self.weak_charger = weak
        batt_str = f"{level}%{' (Weak Charger)' if weak else ''}" if level is not None else "unknown"
        self.log(f"[ADB] Connected to Quest: {serial} · Battery: {batt_str}")
        self._battery_wake.set()

    def _battery_loop(self) -> None:
        """Refresh Quest battery status every 60 seconds, even when broadcast is stopped."""
        adb_path = find_adb()
        if not adb_path:
            return
        while not self._shutdown_event.is_set():
            try:
                serial = self.serial or self._mirror_serial
                if not serial:
                    serial = get_connected_device(adb_path, self.wireless_target or None)
                    if serial:
                        self.serial = serial
                if serial:
                    level, weak = get_battery_info(adb_path, serial)
                    if level is not None:
                        self.battery = level
                        self.weak_charger = weak
                        if level <= 20:
                            self.log(f"[Battery] WARNING: Quest battery low ({level}%).")
            except Exception:
                pass
            self._battery_wake.wait(60.0)
            self._battery_wake.clear()

    def set_mirror_options(self, enabled: bool, mode: str = "left") -> dict:
        new_enabled = bool(enabled)
        new_mode = "stereo" if mode == "stereo" else "left"
        changed = (new_enabled != self.mirror_enabled) or (new_mode != self.mirror_mode)
        self.mirror_enabled = new_enabled
        self.mirror_mode = new_mode
        if not self.mirror_enabled:
            with self._mirror_lock:
                self._mirror_status = "paused"
                self._mirror_fps = 0.0
        if changed:
            self._mirror_restart.set()
        return {"ok": True}

    def get_mirror_frame(self, last_seq: int = 0) -> dict:
        with self._mirror_lock:
            payload = {
                "seq": self._mirror_seq,
                "fps": round(self._mirror_fps, 1),
                "status": self._mirror_status,
                "enabled": self.mirror_enabled,
                "mode": self.mirror_mode,
            }
            if self._mirror_seq != last_seq and self._mirror_frame is not None:
                payload["frame"] = self._mirror_frame
            return payload

    def _mirror_loop(self) -> None:
        """Stream Quest 2 display via hardware H.264 screenrecord piped into ffmpeg MJPEG."""
        adb_path = find_adb()
        ffmpeg_path = find_ffmpeg()
        if not adb_path:
            with self._mirror_lock:
                self._mirror_status = "no_adb"
            return
        if not ffmpeg_path:
            with self._mirror_lock:
                self._mirror_status = "no_adb"
            self.log("[Mirror] ERROR: ffmpeg not found for H.264 decoding.")
            return

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        cached_serial: str | None = None
        last_device_check = 0.0

        while not self._shutdown_event.is_set():
            if not self.mirror_enabled:
                self._mirror_restart.clear()
                self._shutdown_event.wait(0.25)
                continue

            now = time.monotonic()
            serial = self.serial
            if not serial and (now - last_device_check >= 3.0):
                last_device_check = now
                try:
                    cached_serial = get_connected_device(adb_path, self.wireless_target or None)
                except Exception:
                    cached_serial = None
            serial = serial or cached_serial
            self._mirror_serial = serial

            if not serial:
                with self._mirror_lock:
                    self._mirror_status = "offline"
                    self._mirror_fps = 0.0
                self._shutdown_event.wait(1.0)
                continue

            self._mirror_restart.clear()
            mode = self.mirror_mode
            vf = (
                "fps=15,crop=iw/2:ih:0:0,scale=640:-2"
                if mode == "left"
                else "fps=15,scale=820:-2"
            )

            adb_proc: subprocess.Popen | None = None
            ff_proc: subprocess.Popen | None = None
            tee_thread: threading.Thread | None = None
            try:
                adb_proc = subprocess.Popen(
                    [
                        adb_path, "-s", serial, "exec-out",
                        "screenrecord", "--output-format=h264",
                        "--size", "1280x720",
                        "--bit-rate", "2500000",
                        "--time-limit", "180",
                        "-",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )
                ff_proc = subprocess.Popen(
                    [
                        ffmpeg_path, "-hide_banner", "-loglevel", "error",
                        "-f", "h264", "-i", "pipe:0",
                        "-vf", vf,
                        "-strict", "-1",
                        "-q:v", "6",
                        "-f", "image2pipe", "-vcodec", "mjpeg",
                        "pipe:1",
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )

                # Tee raw H.264 bytes into both ffmpeg (for live preview) and active lobby recording file.
                def tee_h264() -> None:
                    try:
                        while not self._shutdown_event.is_set() and not self._mirror_restart.is_set():
                            if adb_proc is None or adb_proc.stdout is None:
                                break
                            raw = adb_proc.stdout.read1(16384)
                            if not raw:
                                break
                            with self._rec_lock:
                                rf = self._rec_h264_file
                                if rf is not None:
                                    try:
                                        rf.write(raw)
                                    except Exception:
                                        pass
                            if ff_proc is not None and ff_proc.stdin is not None:
                                try:
                                    ff_proc.stdin.write(raw)
                                except Exception:
                                    break
                    finally:
                        if ff_proc is not None and ff_proc.stdin is not None:
                            try:
                                ff_proc.stdin.close()
                            except Exception:
                                pass

                tee_thread = threading.Thread(target=tee_h264, daemon=True)
                tee_thread.start()

                buf = bytearray()
                frame_times: deque[float] = deque(maxlen=20)
                while not self._shutdown_event.is_set() and not self._mirror_restart.is_set():
                    if ff_proc.stdout is None:
                        break
                    chunk = ff_proc.stdout.read1(16384)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    latest_jpeg: bytes | None = None
                    while True:
                        start = buf.find(b"\xff\xd8")
                        if start == -1:
                            break
                        end = buf.find(b"\xff\xd9", start + 2)
                        if end == -1:
                            break
                        latest_jpeg = bytes(buf[start:end + 2])
                        del buf[:end + 2]
                    if latest_jpeg is not None:
                        now_f = time.monotonic()
                        frame_times.append(now_f)
                        fps = 0.0
                        if len(frame_times) >= 2:
                            span = frame_times[-1] - frame_times[0]
                            if span > 0:
                                fps = (len(frame_times) - 1) / span
                        b64 = base64.b64encode(latest_jpeg).decode("ascii")
                        with self._mirror_lock:
                            self._mirror_frame = f"data:image/jpeg;base64,{b64}"
                            self._mirror_seq += 1
                            self._mirror_fps = fps
                            self._mirror_status = "live"
            except Exception:
                with self._mirror_lock:
                    self._mirror_status = "offline"
                    self._mirror_fps = 0.0
                cached_serial = None
            finally:
                for p in (adb_proc, ff_proc):
                    if p is not None:
                        try:
                            p.kill()
                        except Exception:
                            pass

            if not self._shutdown_event.is_set() and not self._mirror_restart.is_set():
                self._shutdown_event.wait(0.35)

    def start(self) -> dict:
        if self.running:
            return {"ok": True}
        self.running = True
        self._stop_event.clear()
        self.play_count = 0
        self.hop_count = 0
        self._manual_hop_requested = False
        self._lobby_deadline = None
        stay_s = int(round(self.lobby_stay_seconds))
        self.log(
            "[Mode] Started in Audio-Only mode."
            if self.audio_only
            else f"[Mode] Started (lobby stay={stay_s}s, auto-hop enabled)."
        )
        if not self.audio_only:
            self._adb_thread = threading.Thread(target=self._adb_loop, daemon=True)
            self._adb_thread.start()
        self._worker_thread = threading.Thread(target=self._audio_loop, daemon=True)
        self._worker_thread.start()
        return {"ok": True}

    def stop(self) -> dict:
        if not self.running:
            return {"ok": True}
        self.running = False
        self._stop_event.set()
        pygame.mixer.stop()
        self.phase = "idle"
        self.in_lobby = False
        self._lobby_deadline = None
        self.audio_ring_label = "Next Play"
        self.audio_ring_text = "--s"
        self.audio_ring_progress = 0.0
        self.stay_remaining = None
        self.stay_progress = 0.0
        if self.recording_active:
            self._stop_lobby_recording()
        self.log("[System] Broadcast stopped.")
        return {"ok": True}

    def play_once(self) -> dict:
        if self._sound is None:
            self.log(f"[Audio] ERROR: Missing audio file {self._audio_path}")
            return {"ok": False}
        threading.Thread(target=self._play_test_thread, daemon=True).start()
        return {"ok": True}

    def _play_test_thread(self) -> None:
        self._sound.set_volume(self.volume)
        self.log(f"[Audio] Test play started ({self._audio_duration:.1f}s).")
        ch = self._sound.play()
        prev_phase = self.phase
        if not self.running:
            self.phase = "playing"
            start_t = time.monotonic()
            while ch is not None and ch.get_busy() and not self.running:
                elapsed = time.monotonic() - start_t
                self.audio_ring_label = "Test Play"
                self.audio_ring_text = f"{max(0, self._audio_duration - elapsed):.0f}s"
                self.audio_ring_progress = min(1.0, elapsed / max(0.1, self._audio_duration))
                time.sleep(0.1)
            self.phase = prev_phase
            self.audio_ring_label = "Next Play"
            self.audio_ring_text = "--s"
            self.audio_ring_progress = 0.0
        self.log("[Audio] Test play finished.")

    def restart_now(self) -> dict:
        if not self.running or self.audio_only:
            adb_path = find_adb()
            if not adb_path:
                self.log("[ADB] ERROR: adb not found.")
                return {"ok": False}
            threading.Thread(target=self._one_shot_hop, args=(adb_path,), daemon=True).start()
        else:
            self._manual_hop_requested = True
            self.log("[Lobby] Manual lobby hop queued...")
        return {"ok": True}

    def leave_game(self) -> dict:
        """Stop broadcasting (so it won't relaunch) and force-stop GILLA on the Quest."""
        if self.running:
            self.stop()
        adb_path = find_adb()
        if not adb_path:
            self.log("[ADB] ERROR: adb not found.")
            return {"ok": False}
        threading.Thread(target=self._leave_game_thread, args=(adb_path,), daemon=True).start()
        return {"ok": True}

    def _leave_game_thread(self, adb_path: str) -> None:
        serial = self.serial or get_connected_device(adb_path, self.wireless_target or None)
        if not serial:
            self.log("[ADB] No Quest connected to leave game.")
            return
        pkg = self.package or "com.playgilla.gilla"
        self.log(f"[ADB] Leaving {pkg} on {serial}...")
        run_adb(adb_path, "-s", serial, "shell", "am", "force-stop", pkg)
        run_adb(adb_path, "-s", serial, "shell", "input", "keyevent", "KEYCODE_HOME")
        self.in_lobby = False
        self.udp_count = 0
        self.mic_active = False
        self._lobby_deadline = None
        self.stay_remaining = None
        self.stay_progress = 0.0
        self.log(f"[ADB] Left {pkg} and returned to Quest Home.")

    def _one_shot_hop(self, adb_path: str) -> None:
        serial = get_connected_device(adb_path, self.wireless_target or None)
        if not serial:
            self.log("[ADB] No Quest connected for lobby hop.")
            return
        self.hop_count += 1
        self.log(f"[Lobby] Hop #{self.hop_count}: restarting {self.package} on {serial}...")
        restart_gilla(adb_path, serial, self.package)
        self.log(f"[ADB] Relaunched {self.package}.")

    def _adb_loop(self) -> None:
        adb_path = find_adb()
        if not adb_path:
            self.log("[ADB] ERROR: adb.exe not found.")
            return

        last_serial: str | None = None
        last_in_lobby: bool | None = None
        ensured_open = False
        next_keepawake = 0.0
        next_poll = 0.0
        self._lobby_deadline = None

        while not self._stop_event.is_set():
            now = time.monotonic()
            try:
                serial = get_connected_device(adb_path, self.wireless_target or None)
            except Exception as exc:
                self.log(f"[ADB] Device check error: {exc}")
                self._stop_event.wait(4)
                continue

            if not serial:
                self.serial = None
                self.in_lobby = False
                self._lobby_deadline = None
                self.udp_count = 0
                self.mic_active = False
                self.stay_remaining = None
                self.stay_progress = 0.0
                ensured_open = False
                if last_serial is not None:
                    self.log("[ADB] Quest disconnected. Waiting...")
                    last_serial = None
                if self.phase != "idle":
                    self.phase = "searching"
                self._stop_event.wait(4)
                continue

            if serial != last_serial:
                self.serial = serial
                last_serial = serial
                last_in_lobby = None
                ensured_open = False
                self._lobby_deadline = None
                next_keepawake = 0.0
                next_poll = 0.0
                self.log(f"[ADB] Connected to Quest: {serial}")
                try:
                    apply_never_sleep_settings(adb_path, serial)
                    self.log("[ADB] Never-sleep settings enforced.")
                except Exception as exc:
                    self.log(f"[ADB] Never-sleep warning: {exc}")

            if now >= next_keepawake:
                try:
                    run_adb(adb_path, "-s", serial, "shell", "svc", "power", "stayon", "true")
                    run_adb(adb_path, "-s", serial, "shell", "am", "broadcast", "-a", "com.oculus.vrpowermanager.prox_close")
                    run_adb(adb_path, "-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
                    level, weak = get_battery_info(adb_path, serial)
                    self.battery = level
                    self.weak_charger = weak
                    if level is not None and level <= 20:
                        self.log(f"[Battery] WARNING: Quest battery low ({level}%).")
                    elif weak and level is not None:
                        self.log(f"[Battery] Notice: Quest at {level}% (Weak Charger).")
                except Exception as exc:
                    self.log(f"[ADB] Keep-awake error: {exc}")
                next_keepawake = time.monotonic() + DEFAULT_KEEPAWAKE_INTERVAL_SECONDS

            pkg = self.package
            if not pkg:
                pkg = detect_gilla_package(adb_path, serial) or ""
                if pkg:
                    self.package = pkg
                    self.log(f"[ADB] Auto-detected package: {pkg}")

            if pkg and now >= next_poll:
                try:
                    # Always confirm we are actually inside GILLA before checking for a lobby.
                    if not is_app_focused(adb_path, serial, pkg):
                        if self.in_lobby or last_in_lobby is not False:
                            self.log(f"[ADB] Not in {pkg} — opening/focusing it first...")
                        self.in_lobby = False
                        self._lobby_deadline = None
                        self.udp_count = 0
                        self.mic_active = False
                        self.stay_remaining = None
                        self.stay_progress = 0.0
                        last_in_lobby = False
                        run_adb(adb_path, "-s", serial, "shell", "am", "broadcast", "-a", "com.oculus.vrpowermanager.prox_close")
                        launch_gilla(adb_path, serial, pkg)
                        next_poll = time.monotonic() + 4.0
                        self._stop_event.wait(0.5)
                        continue

                    pid, uid = get_app_pid_and_uid(adb_path, serial, pkg)
                    if not pid or not uid:
                        self.udp_count = 0
                        self.mic_active = False
                        in_lobby = False
                    else:
                        self.udp_count = count_connected_udp_sockets(adb_path, serial, uid)
                        self.mic_active = is_app_mic_active(adb_path, serial, pkg)
                        in_lobby = self.udp_count >= 2 or (self.udp_count >= 1 and self.mic_active)

                    if in_lobby != last_in_lobby:
                        if in_lobby:
                            self._lobby_deadline = time.monotonic() + self.lobby_stay_seconds
                            self.log(
                                f"[Lobby] IN LOBBY (udp={self.udp_count}, mic={'on' if self.mic_active else 'off'}). "
                                f"Staying {int(round(self.lobby_stay_seconds))}s before hopping."
                            )
                            self._start_lobby_recording()
                        else:
                            self._lobby_deadline = None
                            if self.recording_active:
                                self._stop_lobby_recording()
                            self.log(f"[Lobby] Waiting for lobby (udp={self.udp_count}, mic={'on' if self.mic_active else 'off'})...")
                    last_in_lobby = in_lobby
                    self.in_lobby = in_lobby
                except Exception as exc:
                    self.log(f"[Lobby] Poll error: {exc}")
                next_poll = time.monotonic() + 2.0

            # Update lobby stay countdown only while in a lobby.
            if self._lobby_deadline is not None and self.in_lobby:
                rem = max(0.0, self._lobby_deadline - time.monotonic())
                self.stay_remaining = rem
                self.stay_progress = 1.0 - (rem / max(1.0, self.lobby_stay_seconds))
                due_hop = rem <= 0.0
            else:
                self.stay_remaining = None
                self.stay_progress = 0.0
                due_hop = False

            if pkg and (due_hop or self._manual_hop_requested):
                self._manual_hop_requested = False
                self._lobby_deadline = None
                self.in_lobby = False
                if self.recording_active:
                    self._stop_lobby_recording()
                self.hop_count += 1
                self.phase = "restarting"
                last_in_lobby = False
                self.log(f"[Lobby] Hop #{self.hop_count}: restarting {pkg} to join a fresh lobby...")
                try:
                    restart_gilla(adb_path, serial, pkg)
                    self.log(f"[ADB] Relaunched {pkg}. Waiting for next lobby...")
                except Exception as exc:
                    self.log(f"[ADB] Hop error: {exc}")
                next_poll = time.monotonic() + 4

            self._stop_event.wait(0.5)

    def _audio_loop(self) -> None:
        if self._sound is None:
            self.log(f"[Audio] ERROR: Audio file not found: {self._audio_path}")
            self.stop()
            return

        while not self._stop_event.is_set():
            allowed = self.audio_only or self.in_lobby
            if not allowed:
                if self.phase != "restarting":
                    self.phase = "searching"
                self.audio_ring_label = "Next Play"
                self.audio_ring_text = "WAIT"
                self.audio_ring_progress = 0.0
                self._stop_event.wait(0.25)
                continue

            self.play_count += 1
            self.phase = "playing"
            self._sound.set_volume(self.volume)
            self.log(f"[Audio] Play #{self.play_count} started ({self._audio_duration:.1f}s).")
            ch = self._sound.play()
            start_t = time.monotonic()

            while ch is not None and ch.get_busy() and not self._stop_event.is_set():
                if not (self.audio_only or self.in_lobby):
                    ch.stop()
                    self.log(f"[Audio] Play #{self.play_count} interrupted (hopping lobby).")
                    break
                elapsed = time.monotonic() - start_t
                self.audio_ring_label = "Playing"
                self.audio_ring_text = f"{max(0, self._audio_duration - elapsed):.0f}s"
                self.audio_ring_progress = min(1.0, elapsed / max(0.1, self._audio_duration))
                self._stop_event.wait(0.1)

            if self._stop_event.is_set():
                break
            if not (self.audio_only or self.in_lobby):
                continue

            self.log(f"[Audio] Play #{self.play_count} finished.")
            self.phase = "pause"
            pause_total = self.pause_seconds
            deadline = time.monotonic() + pause_total
            while not self._stop_event.is_set():
                if not (self.audio_only or self.in_lobby):
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self.audio_ring_label = "Cooldown"
                self.audio_ring_text = f"{rem:.0f}s"
                self.audio_ring_progress = 1.0 - (rem / max(0.1, pause_total))
                self._stop_event.wait(0.1)

    def get_state(self) -> dict:
        if not self.running:
            eyebrow, headline = "System Ready", "Standing By"
            subtext = "Connect your Meta Quest 2 via USB or Wireless ADB, then press Start to auto-launch GILLA, broadcast in lobbies, and hop automatically."
            mode_label = "AUDIO ONLY" if self.audio_only else "STANDBY"
        elif self.phase == "playing":
            eyebrow = "On Air · Transmitting"
            headline = "Broadcasting Warning"
            subtext = f"Playing {self._audio_path.name} (Play #{self.play_count}) at {int(round(self.volume * 100))}% output gain."
            mode_label = "LIVE"
        elif self.phase == "pause":
            eyebrow = "Lobby Active · Armed"
            headline = "Cooldown Pause"
            subtext = f"Waiting {int(self.pause_seconds)}s before the next warning broadcast."
            mode_label = "AUDIO ONLY" if self.audio_only else "ARMED"
        elif self.phase == "restarting":
            eyebrow = f"Lobby Hop #{self.hop_count}"
            headline = "Hopping to New Lobby"
            subtext = "Force-stopping and relaunching GILLA to enter a fresh lobby. Audio resumes automatically once connected."
            mode_label = "HOPPING"
        else:
            eyebrow = "Quest Telemetry"
            headline = "Waiting for Lobby"
            subtext = "Monitoring Photon UDP sockets and Quest microphone state. The lobby stay timer starts once GILLA joins a room."
            mode_label = "MONITORING"

        with self._lock:
            logs_copy = list(self._logs)

        return {
            "running": self.running,
            "phase": self.phase,
            "mode_label": mode_label,
            "eyebrow": eyebrow,
            "headline": headline,
            "subtext": subtext,
            "audio_name": self._audio_path.name,
            "audio_duration": self._audio_duration,
            "serial": self.serial or self._mirror_serial,
            "in_lobby": self.in_lobby,
            "udp_count": self.udp_count,
            "mic_active": self.mic_active,
            "battery": self.battery,
            "weak_charger": self.weak_charger,
            "play_count": self.play_count,
            "hop_count": self.hop_count,
            "audio_ring_label": self.audio_ring_label,
            "audio_ring_text": self.audio_ring_text,
            "audio_ring_progress": self.audio_ring_progress,
            "stay_remaining": self.stay_remaining,
            "stay_progress": self.stay_progress,
            "recording_active": self.recording_active,
            "record_enabled": self.record_enabled,
            "recordings_count": self.recordings_count,
            "logs": logs_copy,
        }

    def shutdown(self) -> None:
        if self.recording_active:
            self._stop_lobby_recording()
        self._stop_event.set()
        self._shutdown_event.set()
        self._battery_wake.set()
        try:
            pygame.mixer.stop()
            pygame.mixer.quit()
        except Exception:
            pass


def main() -> None:
    controller = BotController()
    window = webview.create_window(
        title="GILLA // Broadcast Console",
        url=str(UI_HTML),
        js_api=controller,
        width=1320,
        height=820,
        min_size=(1060, 680),
        background_color="#060709",
    )
    window.events.closed += controller.shutdown
    webview.start(debug=False)


if __name__ == "__main__":
    main()
