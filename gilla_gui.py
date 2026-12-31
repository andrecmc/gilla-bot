"""
GILLA // Broadcast Console — Desktop GUI (v3.0)
Copyright (c) 2026 andrecmc. All Rights Reserved.
Canonical Repository: https://github.com/andrecmc/gilla-bot
License: Proprietary (see LICENSE)
Project ID: GILLA-BOT-ACMC-2026-V3.0
"""

__author__ = "andrecmc"
__copyright__ = "Copyright (c) 2026 andrecmc. All Rights Reserved."
__license__ = "All Rights Reserved"
__repo__ = "https://github.com/andrecmc/gilla-bot"
__project_id__ = "GILLA-BOT-ACMC-2026-V3.3"
__version__ = "3.3.1"

import base64
import io
import os
import random
import re
import shutil
import signal
import subprocess
import threading
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np
import pygame
import pystray
import sounddevice as sd
import webview

from features import (
    APP_VERSION,
    GlobalHotkeyManager,
    analyze_audio_levels,
    apply_audio_fx,
    check_for_updates,
    create_tray_image,
    decode_audio_to_pcm,
    download_and_launch_updater,
    extract_room_info_from_jpeg,
    is_within_schedule,
    load_clip_meta,
    load_config,
    save_clip_meta,
    save_config,
    scan_subnet_for_adb,
    send_discord_webhook,
    verify_self_integrity,
    write_wav_bytes,
)
from gilla_bot import (
    BASE_DIR,
    DEFAULT_AUDIO,
    DEFAULT_KEEPAWAKE_INTERVAL_SECONDS,
    GILLA_PACKAGE,
    RESOURCE_DIR,
    apply_never_sleep_settings,
    count_connected_udp_sockets,
    detect_gilla_package,
    ensure_wireless_adb_ready,
    find_adb,
    get_app_pid_and_uid,
    get_connected_device,
    get_usb_serial,
    is_app_focused,
    is_app_mic_active,
    launch_gilla,
    restart_gilla,
    run_adb,
)

UI_HTML = RESOURCE_DIR / "ui" / "index.html"
DEFAULT_RECORDINGS_DIR = Path.home() / "Downloads" / "gilla_recordings"


def find_scrcpy() -> str | None:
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


def list_input_devices() -> list[dict]:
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


def list_output_devices() -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    try:
        devices = sd.query_devices()
        for i, d in enumerate(devices):
            if d["max_output_channels"] <= 0:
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
                "channels": int(min(2, d["max_output_channels"])),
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


class BotController:
    """Full v3.0 Python API bridge exposed to pywebview."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._battery_wake = threading.Event()
        self._mirror_restart = threading.Event()
        self._window: webview.Window | None = None
        self._tray_icon: pystray.Icon | None = None

        # Load persisted config & clip metadata
        self.cfg = load_config()
        self.clip_meta = load_clip_meta()

        # Core settings synced from cfg
        self.volume = float(self.cfg.get("volume", 1.0))
        self.pause_seconds = float(self.cfg.get("pause_seconds", 25.0))
        self.lobby_stay_seconds = float(self.cfg.get("lobby_stay_seconds", 300.0))
        self.wireless_target = str(self.cfg.get("wireless_target", "192.168.68.81:5555"))
        self.package = str(self.cfg.get("package", GILLA_PACKAGE or "com.playgilla.gilla"))
        self.audio_only = bool(self.cfg.get("audio_only", False))
        raw_out_mode = str(self.cfg.get("output_mode", "speaker")).strip().lower()
        self.output_mode = raw_out_mode if raw_out_mode in ("speaker", "cable") else "speaker"
        self.cable_output_device = str(self.cfg.get("cable_output_device", "")).strip()
        self.record_enabled = bool(self.cfg.get("record_enabled", True))
        self.record_input_device: str | int | None = self.cfg.get("record_input_device", "quest_output")

        # Normalize any stale PyInstaller _MEI temp path for the bundled default audio.
        cleaned_pl = []
        changed_pl = False
        for p in self.cfg.get("playlist", []):
            pp = Path(p)
            if "_MEI" in str(pp) and pp.name == DEFAULT_AUDIO.name:
                if str(DEFAULT_AUDIO) not in cleaned_pl:
                    cleaned_pl.append(str(DEFAULT_AUDIO))
                changed_pl = True
            else:
                cleaned_pl.append(p)
        if not cleaned_pl:
            cleaned_pl = [str(DEFAULT_AUDIO)]
            changed_pl = True
        if changed_pl:
            self.cfg["playlist"] = cleaned_pl
            save_config(self.cfg)
        self._sound_cache: dict[str, tuple[np.ndarray, int]] = {}
        self._active_sound: pygame.mixer.Sound | None = None
        self._active_pcm: np.ndarray | None = None
        self._active_sr: int = 44100
        self._audio_path: Path = DEFAULT_AUDIO
        self._audio_duration: float = 23.93

        # Mirror & OCR state
        self.mirror_enabled = True
        self.mirror_mode = "left"
        self._mirror_lock = threading.Lock()
        self._mirror_frame: str | None = None
        self._mirror_jpeg_bytes: bytes | None = None
        self._mirror_seq = 0
        self._mirror_fps = 0.0
        self._mirror_status = "waiting"
        self._mirror_serial: str | None = None
        self.room_code: str = ""
        self.room_players: int | None = None

        # Recording state
        self.recording_active = False
        self.recordings_count = 0
        self._rec_lock = threading.Lock()
        self._rec_h264_file = None
        self._rec_h264_path: Path | None = None
        self._rec_audio_path: Path | None = None
        self._rec_out_path: Path | None = None
        self._rec_room_code: str = ""
        self._rec_start_time: float = 0.0
        self._rec_audio_stop = threading.Event()
        self._rec_audio_thread: threading.Thread | None = None
        self._rec_scrcpy_proc: subprocess.Popen | None = None

        # Self-update state
        self._update_state: dict = {
            "phase": "idle",
            "percent": 0,
            "downloaded_mb": 0.0,
            "total_mb": 0.0,
            "message": "",
            "restarting": False,
        }

        # Telemetry
        self.running = False
        self.phase = "idle"
        self.serial: str | None = None
        self.in_lobby = False
        self.udp_count = 0
        self.mic_active = False
        self.battery: int | None = None
        self.weak_charger = False
        self._last_batt_alert_level: int | None = None
        self.play_count = 0
        self.hop_count = 0
        self._session_start: float | None = None
        self.audio_ring_label = "Next Play"
        self.audio_ring_text = "--s"
        self.audio_ring_progress = 0.0
        self.stay_remaining: float | None = None
        self.stay_progress = 0.0
        self._manual_hop_requested = False
        self._lobby_deadline: float | None = None
        self._worker_thread: threading.Thread | None = None
        self._adb_thread: threading.Thread | None = None
        self._audio_cancel = threading.Event()
        self._logs: deque[dict] = deque(maxlen=300)

        # Init audio engine
        pygame.mixer.init(frequency=44100, size=-16, channels=2)
        self._rebuild_active_sound()
        self.get_recordings_dir().mkdir(parents=True, exist_ok=True)

        # Hotkeys (#9)
        self._hotkeys = GlobalHotkeyManager({
            "toggle": self._hotkey_toggle,
            "hop": self.restart_now,
            "leave": self.leave_game,
        })
        if self.cfg.get("hotkeys_enabled", True):
            self._hotkeys.start()

        # Background threads
        threading.Thread(target=self._mirror_loop, daemon=True).start()
        threading.Thread(target=self._battery_loop, daemon=True).start()
        threading.Thread(target=self._ocr_loop, daemon=True).start()
        threading.Thread(target=self._schedule_loop, daemon=True).start()
        threading.Thread(target=self._tray_loop, daemon=True).start()

        self.log(f"[System] GILLA // Broadcast Console v{APP_VERSION} initialized.")

    def set_window(self, window: webview.Window) -> None:
        self._window = window

    def log(self, msg: str) -> None:
        with self._lock:
            self._logs.append({"ts": time.strftime("%H:%M:%S"), "msg": msg})

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()

    def _notify_discord(self, title: str, desc: str, color: int = 0x10F48B, file_path: Path | None = None) -> None:
        url = str(self.cfg.get("discord_webhook_url", "")).strip()
        if not url:
            return

        def _send():
            ok, _, _ = send_discord_webhook(url, title, desc, color, file_path)
            if ok:
                with self._lock:
                    self.cfg["stats_total_webhooks"] = int(self.cfg.get("stats_total_webhooks", 0)) + 1
                    save_config(self.cfg)

        threading.Thread(target=_send, daemon=True).start()

    @staticmethod
    def _fmt_duration(seconds: float) -> str:
        s = max(0, int(round(seconds)))
        h, rem = divmod(s, 3600)
        m, sec = divmod(rem, 60)
        if h > 0:
            return f"{h}h {m}m {sec}s"
        if m > 0:
            return f"{m}m {sec}s"
        return f"{sec}s"

    def _get_stats_snapshot(self) -> dict:
        session_sec = (time.monotonic() - self._session_start) if (self.running and self._session_start) else 0.0
        total_sec = float(self.cfg.get("stats_total_seconds", 0.0)) + session_sec
        return {
            "session_seconds": round(session_sec, 1),
            "session_time_str": self._fmt_duration(session_sec),
            "total_seconds": round(total_sec, 1),
            "total_time_str": self._fmt_duration(total_sec),
            "session_hops": self.hop_count,
            "total_hops": int(self.cfg.get("stats_total_hops", 0)),
            "session_clips": self.recordings_count,
            "total_clips": int(self.cfg.get("stats_total_clips", 0)),
            "session_plays": self.play_count,
            "total_plays": int(self.cfg.get("stats_total_plays", 0)),
            "total_webhooks": int(self.cfg.get("stats_total_webhooks", 0)),
        }

    def send_discord_status(self, edit_existing: bool = False) -> dict:
        """Send (or update) a live Discord status embed with time spent, hops, clips, and webhook count."""
        url = str(self.cfg.get("discord_webhook_url", "")).strip()
        if not url:
            self.log("[Discord] Set a Webhook URL in Automation first.")
            return {"ok": False, "detail": "No webhook URL configured."}
        snap = self._get_stats_snapshot()
        quest_str = self.serial or "Disconnected"
        if self.battery is not None:
            quest_str += f" ({self.battery}%)"
        lobby_str = f"In Lobby ({self.room_code})" if (self.in_lobby and self.room_code) else ("In Lobby" if self.in_lobby else ("Waiting" if self.running else "Standby"))
        fields = [
            {"name": "Session Time", "value": snap["session_time_str"], "inline": True},
            {"name": "Total Time Spent", "value": snap["total_time_str"], "inline": True},
            {"name": "Quest / Lobby", "value": f"{quest_str} · {lobby_str}", "inline": True},
            {"name": "Lobbies Hopped", "value": f"{snap['session_hops']} session / {snap['total_hops']} total", "inline": True},
            {"name": "Videos Recorded", "value": f"{snap['session_clips']} session / {snap['total_clips']} total", "inline": True},
            {"name": "Alerts & Webhooks", "value": f"{snap['total_plays']} plays · {snap['total_webhooks']} msgs", "inline": True},
        ]
        edit_id = str(self.cfg.get("discord_status_message_id", "")).strip() if edit_existing else None
        ok, detail, msg_id = send_discord_webhook(
            url,
            f"GILLA Bot // Live Status ({'RUNNING' if self.running else 'STANDBY'})",
            "Live session & cumulative broadcast report from the same webhook.",
            color=0x10F48B if self.in_lobby else (0xF5A623 if self.running else 0x58A6FF),
            fields=fields,
            edit_message_id=edit_id or None,
        )
        if not ok and edit_id and "404" in detail:
            ok, detail, msg_id = send_discord_webhook(
                url,
                f"GILLA Bot // Live Status ({'RUNNING' if self.running else 'STANDBY'})",
                "Live session & cumulative broadcast report from the same webhook.",
                color=0x10F48B if self.in_lobby else (0xF5A623 if self.running else 0x58A6FF),
                fields=fields,
            )
        if ok:
            with self._lock:
                self.cfg["stats_total_webhooks"] = int(self.cfg.get("stats_total_webhooks", 0)) + 1
                if msg_id:
                    self.cfg["discord_status_message_id"] = msg_id
                save_config(self.cfg)
        self.log(f"[Discord] Status report: {detail}")
        return {"ok": ok, "detail": detail, "stats": self._get_stats_snapshot()}

    def open_url(self, url: str) -> dict:
        import webbrowser
        if url and url.startswith("https://"):
            webbrowser.open(url)
            return {"ok": True}
        return {"ok": False}

    # ------------------------------------------------------------------
    # Config API
    # ------------------------------------------------------------------

    def get_config(self) -> dict:
        with self._lock:
            return dict(self.cfg)

    def update_config(self, updates: dict) -> dict:
        rebuild_audio = False
        pending_logs: list[str] = []
        with self._lock:
            for k, v in updates.items():
                if k == "volume":
                    self.volume = max(0.0, min(1.0, float(v)))
                    self.cfg["volume"] = self.volume
                    if self._active_sound is not None:
                        self._active_sound.set_volume(self.volume)
                elif k == "pause_seconds":
                    self.pause_seconds = max(1.0, float(v))
                    self.cfg["pause_seconds"] = self.pause_seconds
                elif k == "lobby_stay_seconds":
                    new_stay = max(30.0, min(900.0, float(v)))
                    if new_stay != self.lobby_stay_seconds:
                        self.lobby_stay_seconds = new_stay
                        if self.in_lobby and self._lobby_deadline is not None:
                            self._lobby_deadline = min(self._lobby_deadline, time.monotonic() + new_stay)
                    self.cfg["lobby_stay_seconds"] = new_stay
                elif k == "wireless_target":
                    self.wireless_target = str(v).strip()
                    self.cfg["wireless_target"] = self.wireless_target
                elif k == "package":
                    self.package = str(v).strip() or "com.playgilla.gilla"
                    self.cfg["package"] = self.package
                elif k == "audio_only":
                    self.audio_only = bool(v)
                    self.cfg["audio_only"] = self.audio_only
                elif k == "output_mode":
                    new_mode = str(v).strip().lower()
                    if new_mode not in ("speaker", "cable"):
                        new_mode = "speaker"
                    if new_mode != self.output_mode:
                        self.output_mode = new_mode
                        label = "CABLE (AUX / USB Audio)" if new_mode == "cable" else "SPEAKER (PC Default)"
                        pending_logs.append(f"[Audio] Output mode -> {label}")
                    self.cfg["output_mode"] = self.output_mode
                elif k == "cable_output_device":
                    self.cable_output_device = "" if v in (None, "", "default") else str(v).strip()
                    self.cfg["cable_output_device"] = self.cable_output_device
                elif k == "record_enabled":
                    self.record_enabled = bool(v)
                    self.cfg["record_enabled"] = self.record_enabled
                    if not self.record_enabled and self.recording_active:
                        threading.Thread(target=self._stop_lobby_recording, daemon=True).start()
                elif k == "record_input_device":
                    if v == "quest_output":
                        self.record_input_device = "quest_output"
                    elif v in (None, "", "none", -1, "-1"):
                        self.record_input_device = None
                    else:
                        self.record_input_device = int(v)
                    self.cfg["record_input_device"] = self.record_input_device
                elif k in ("fx_pitch", "fx_speed", "fx_distortion", "fx_static", "fx_robot_hz"):
                    self.cfg[k] = float(v)
                    rebuild_audio = True
                elif k == "hotkeys_enabled":
                    self.cfg[k] = bool(v)
                    if self.cfg[k]:
                        self._hotkeys.start()
                    else:
                        self._hotkeys.stop()
                else:
                    self.cfg[k] = v
            save_config(self.cfg)
        for msg in pending_logs:
            self.log(msg)
        if rebuild_audio:
            threading.Thread(target=self._rebuild_active_sound, daemon=True).start()
        return {"ok": True}

    # ------------------------------------------------------------------
    # #1 Multi-Clip Playlist & #8 Audio FX DSP
    # ------------------------------------------------------------------

    def get_playlist(self) -> dict:
        items = []
        raw_list = list(self.cfg.get("playlist", []))
        for idx, p in enumerate(raw_list):
            pp = Path(p)
            items.append({
                "index": idx,
                "path": p,
                "name": pp.name,
                "exists": pp.is_file(),
            })
        return {
            "items": items,
            "mode": self.cfg.get("playlist_mode", "sequential"),
            "active_index": int(self.cfg.get("active_clip_index", 0)),
        }

    def add_playlist_clip_dialog(self) -> dict:
        if not self._window:
            return {"ok": False, "error": "Window unavailable."}
        try:
            paths = self._window.create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=True,
                file_types=("Audio Files (*.wav;*.mp3;*.ogg;*.m4a)", "All files (*.*)"),
            )
            if not paths:
                return {"ok": False, "cancelled": True}
            added = []
            pl = list(self.cfg.get("playlist", []))
            for p in paths:
                if p not in pl and Path(p).is_file():
                    pl.append(p)
                    added.append(Path(p).name)
            self.cfg["playlist"] = pl
            save_config(self.cfg)
            if added:
                self.log(f"[Audio] Added {len(added)} clip(s) to playlist: {', '.join(added)}")
            return {"ok": True, "added": added, "playlist": self.get_playlist()}
        except Exception as exc:
            self.log(f"[Audio] File picker error: {exc}")
            return {"ok": False, "error": str(exc)}

    def add_playlist_path(self, path_str: str) -> dict:
        p = Path(path_str.strip().strip('"'))
        if not p.is_file():
            return {"ok": False, "error": "File not found."}
        pl = list(self.cfg.get("playlist", []))
        if str(p) not in pl:
            pl.append(str(p))
            self.cfg["playlist"] = pl
            save_config(self.cfg)
            self.log(f"[Audio] Added clip: {p.name}")
        return {"ok": True, "playlist": self.get_playlist()}

    def remove_playlist_clip(self, index: int) -> dict:
        pl = list(self.cfg.get("playlist", []))
        if 0 <= index < len(pl):
            removed = Path(pl.pop(index)).name
            if not pl:
                pl = [str(DEFAULT_AUDIO)]
            self.cfg["playlist"] = pl
            self.cfg["active_clip_index"] = min(int(self.cfg.get("active_clip_index", 0)), len(pl) - 1)
            save_config(self.cfg)
            self._rebuild_active_sound()
            self.log(f"[Audio] Removed clip: {removed}")
        return {"ok": True, "playlist": self.get_playlist()}

    def select_playlist_clip(self, index: int) -> dict:
        pl = list(self.cfg.get("playlist", []))
        if 0 <= index < len(pl):
            self.cfg["active_clip_index"] = index
            save_config(self.cfg)
            self._rebuild_active_sound()
            self.log(f"[Audio] Active clip: {Path(pl[index]).name}")
        return {"ok": True, "playlist": self.get_playlist()}

    def set_playlist_mode(self, mode: str) -> dict:
        if mode in ("sequential", "shuffle", "single"):
            self.cfg["playlist_mode"] = mode
            save_config(self.cfg)
        return {"ok": True}

    def reset_audio_fx(self) -> dict:
        self.cfg["fx_pitch"] = 1.0
        self.cfg["fx_speed"] = 1.0
        self.cfg["fx_distortion"] = 0.0
        self.cfg["fx_static"] = 0.0
        self.cfg["fx_robot_hz"] = 0.0
        save_config(self.cfg)
        self._rebuild_active_sound()
        self.log("[Audio] Voice FX reset to neutral.")
        return {"ok": True, "config": self.get_config()}

    def _advance_playlist(self) -> None:
        pl = list(self.cfg.get("playlist", []))
        if len(pl) <= 1:
            return
        mode = self.cfg.get("playlist_mode", "sequential")
        cur = int(self.cfg.get("active_clip_index", 0))
        if mode == "single":
            return
        if mode == "shuffle":
            choices = [i for i in range(len(pl)) if i != cur]
            nxt = random.choice(choices) if choices else 0
        else:
            nxt = (cur + 1) % len(pl)
        self.cfg["active_clip_index"] = nxt
        save_config(self.cfg)
        self._rebuild_active_sound()

    def _rebuild_active_sound(self) -> None:
        pl = list(self.cfg.get("playlist", [])) or [str(DEFAULT_AUDIO)]
        idx = max(0, min(int(self.cfg.get("active_clip_index", 0)), len(pl) - 1))
        path = Path(pl[idx])
        if not path.is_file():
            path = DEFAULT_AUDIO
        if not path.is_file():
            return

        try:
            key = str(path.resolve())
            if key not in self._sound_cache:
                pcm, sr = decode_audio_to_pcm(path, find_ffmpeg())
                self._sound_cache[key] = (pcm, sr)
            base_pcm, sr = self._sound_cache[key]

            fx_pcm, out_sr = apply_audio_fx(
                base_pcm, sr,
                pitch=float(self.cfg.get("fx_pitch", 1.0)),
                speed=float(self.cfg.get("fx_speed", 1.0)),
                distortion=float(self.cfg.get("fx_distortion", 0.0)),
                static_level=float(self.cfg.get("fx_static", 0.0)),
                robot_hz=float(self.cfg.get("fx_robot_hz", 0.0)),
            )
            wav_bytes = write_wav_bytes(fx_pcm, out_sr)
            snd = pygame.mixer.Sound(file=io.BytesIO(wav_bytes))
            snd.set_volume(self.volume)
            pcm_copy = np.asarray(fx_pcm, dtype=np.float32)
            if pcm_copy.ndim == 1:
                pcm_copy = pcm_copy[:, None]
            with self._lock:
                self._active_sound = snd
                self._active_pcm = pcm_copy
                self._active_sr = int(out_sr)
                self._audio_path = path
                self._audio_duration = float(len(pcm_copy)) / max(1.0, float(out_sr))
        except Exception as exc:
            self.log(f"[Audio] FX/load error ({path.name}): {exc}")

    # ------------------------------------------------------------------
    # #2 Discord Webhook
    # ------------------------------------------------------------------

    def test_discord_webhook(self) -> dict:
        url = str(self.cfg.get("discord_webhook_url", "")).strip()
        ok, detail, _ = send_discord_webhook(
            url,
            "GILLA // Broadcast Console Connected",
            f"Webhook test from v{APP_VERSION} succeeded.\nQuest: `{self.serial or 'Disconnected'}`",
            color=0x10F48B,
        )
        if ok:
            with self._lock:
                self.cfg["stats_total_webhooks"] = int(self.cfg.get("stats_total_webhooks", 0)) + 1
                save_config(self.cfg)
        self.log(f"[Discord] Test webhook: {detail}")
        return {"ok": ok, "detail": detail}

    # ------------------------------------------------------------------
    # #3 Clips Gallery & Player
    # ------------------------------------------------------------------

    def get_recordings_dir(self) -> Path:
        custom = str(self.cfg.get("recordings_dir", "")).strip()
        if custom:
            try:
                p = Path(custom).expanduser()
                p.mkdir(parents=True, exist_ok=True)
                return p
            except Exception:
                pass
        DEFAULT_RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        return DEFAULT_RECORDINGS_DIR

    def choose_recordings_dir(self) -> dict:
        if not self._window:
            return {"ok": False, "error": "Window unavailable."}
        try:
            res = self._window.create_file_dialog(
                webview.FOLDER_DIALOG,
                directory=str(self.get_recordings_dir()),
            )
            if not res:
                return {"ok": False, "cancelled": True}
            chosen = str(res[0]).strip()
            if chosen:
                Path(chosen).mkdir(parents=True, exist_ok=True)
                self.cfg["recordings_dir"] = chosen
                save_config(self.cfg)
                self.log(f"[Rec] Clips folder changed -> {chosen}")
                return {"ok": True, "path": chosen}
        except Exception as exc:
            self.log(f"[Rec] Folder picker error: {exc}")
            return {"ok": False, "error": str(exc)}
        return {"ok": False}

    def reset_recordings_dir(self) -> dict:
        self.cfg["recordings_dir"] = ""
        save_config(self.cfg)
        p = self.get_recordings_dir()
        self.log(f"[Rec] Clips folder reset -> {p}")
        return {"ok": True, "path": str(p)}

    def list_clips(self) -> dict:
        rec_dir = self.get_recordings_dir()
        clips = []
        for p in sorted(rec_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.name.startswith(".tmp_") or p.suffix.lower() not in (".mp4", ".wav", ".mka"):
                continue
            st = p.stat()
            meta = self.clip_meta.get(p.name, {})
            clips.append({
                "name": p.name,
                "size_mb": round(st.st_size / (1024 * 1024), 2),
                "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
                "starred": bool(meta.get("starred", False)),
                "room_code": meta.get("room_code", ""),
                "peak_db": meta.get("peak_db"),
                "has_reaction": bool(meta.get("has_reaction", False)),
            })
        return {"path": str(rec_dir), "clips": clips}

    def open_clip(self, name: str) -> dict:
        p = self.get_recordings_dir() / Path(name).name
        if p.is_file() and os.name == "nt":
            os.startfile(str(p))
            return {"ok": True}
        return {"ok": False}

    def toggle_clip_star(self, name: str) -> dict:
        key = Path(name).name
        meta = self.clip_meta.setdefault(key, {})
        meta["starred"] = not bool(meta.get("starred", False))
        save_clip_meta(self.clip_meta)
        return {"ok": True, "starred": meta["starred"]}

    def rename_clip(self, old_name: str, new_name: str) -> dict:
        rec_dir = self.get_recordings_dir()
        old_p = rec_dir / Path(old_name).name
        clean_new = Path(new_name.strip()).name
        if not clean_new:
            return {"ok": False, "error": "Invalid name."}
        if Path(clean_new).suffix == "":
            clean_new += old_p.suffix
        new_p = rec_dir / clean_new
        if not old_p.is_file():
            return {"ok": False, "error": "Clip not found."}
        if new_p.exists():
            return {"ok": False, "error": "A clip with that name already exists."}
        old_p.rename(new_p)
        if old_p.name in self.clip_meta:
            self.clip_meta[new_p.name] = self.clip_meta.pop(old_p.name)
            save_clip_meta(self.clip_meta)
        self.log(f"[Rec] Renamed clip -> {new_p.name}")
        return {"ok": True, "name": new_p.name}

    def delete_clip(self, name: str) -> dict:
        p = self.get_recordings_dir() / Path(name).name
        if p.is_file():
            p.unlink()
            self.clip_meta.pop(p.name, None)
            save_clip_meta(self.clip_meta)
            self.log(f"[Rec] Deleted clip: {p.name}")
            return {"ok": True}
        return {"ok": False}

    def open_recordings_folder(self) -> dict:
        rec_dir = self.get_recordings_dir()
        try:
            if os.name == "nt":
                os.startfile(str(rec_dir))
        except Exception as exc:
            self.log(f"[Rec] Could not open recordings folder: {exc}")
        return {"ok": True}

    # ------------------------------------------------------------------
    # #6 Device Profiles & Subnet Scanner
    # ------------------------------------------------------------------

    def scan_for_quests(self) -> dict:
        self.log("[ADB] Scanning local Wi-Fi subnet for port 5555...")
        found = scan_subnet_for_adb(5555)
        if found:
            self.log(f"[ADB] Found ADB device(s): {', '.join(found)}")
        else:
            self.log("[ADB] No devices with port 5555 open found on this subnet.")
        return {"ok": True, "devices": found}

    def save_device_profile(self, name: str, target: str, package: str) -> dict:
        name = name.strip()
        target = target.strip()
        package = package.strip() or "com.playgilla.gilla"
        if not name or not target:
            return {"ok": False, "error": "Name and target are required."}
        profiles = list(self.cfg.get("device_profiles", []))
        profiles = [p for p in profiles if p.get("name", "").lower() != name.lower()]
        profiles.append({"name": name, "target": target, "package": package})
        self.cfg["device_profiles"] = profiles
        save_config(self.cfg)
        self.log(f"[ADB] Saved device profile: {name} ({target})")
        return {"ok": True, "profiles": profiles}

    def delete_device_profile(self, name: str) -> dict:
        profiles = [p for p in self.cfg.get("device_profiles", []) if p.get("name") != name]
        self.cfg["device_profiles"] = profiles
        save_config(self.cfg)
        return {"ok": True, "profiles": profiles}

    # ------------------------------------------------------------------
    # #9 System Tray & Hotkeys
    # ------------------------------------------------------------------

    def _hotkey_toggle(self) -> None:
        if self.running:
            self.stop()
        else:
            self.start()

    def minimize_to_tray(self) -> dict:
        if self._window:
            self._window.hide()
            self.log("[System] Minimized to tray. Hotkeys active (Ctrl+Shift+B/H/L).")
        return {"ok": True}

    def _show_window(self, icon=None, item=None) -> None:
        if self._window:
            self._window.show()

    def _tray_quit(self, icon=None, item=None) -> None:
        self.shutdown()
        if self._window:
            try:
                self._window.destroy()
            except Exception:
                pass
        if self._tray_icon:
            self._tray_icon.stop()

    def _tray_loop(self) -> None:
        try:
            menu = pystray.Menu(
                pystray.MenuItem("Open Console", self._show_window, default=True),
                pystray.MenuItem("Start / Stop Broadcast", lambda icon, item: self._hotkey_toggle()),
                pystray.MenuItem("Hop Lobby", lambda icon, item: self.restart_now()),
                pystray.MenuItem("Leave Game", lambda icon, item: self.leave_game()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit", self._tray_quit),
            )
            self._tray_icon = pystray.Icon("gilla_bot", create_tray_image(), "GILLA // Bot", menu)
            self._tray_icon.run()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # #10 Auto-Update & SHA-256 Integrity Check
    # ------------------------------------------------------------------

    def check_updates(self) -> dict:
        res = check_for_updates()
        if res.get("ok"):
            if res.get("update_available"):
                self.log(f"[Update] New version available: v{res['latest']} (current v{res['current']})")
            else:
                self.log(f"[Update] Up to date (v{res['current']}).")
        else:
            self.log(f"[Update] Check failed: {res.get('error')}")
        return res

    def get_update_status(self) -> dict:
        return dict(self._update_state)

    def install_update(self, exe_url: str = "", latest_version: str = "", fallback_url: str = "") -> dict:
        """Download the latest EXE from GitHub, replace this binary, and relaunch."""
        if self._update_state.get("phase") in ("downloading", "installing"):
            return {"ok": False, "error": "Update already in progress."}
        threading.Thread(
            target=self._install_update_thread,
            args=(exe_url, latest_version, fallback_url),
            daemon=True,
        ).start()
        return {"ok": True, "started": True}

    def _install_update_thread(self, exe_url: str, latest_version: str, fallback_url: str) -> None:
        if not exe_url:
            check = check_for_updates()
            if not check.get("ok"):
                self._update_state = {
                    "phase": "error", "percent": 0, "downloaded_mb": 0.0, "total_mb": 0.0,
                    "message": check.get("error", "Could not reach GitHub Releases."), "restarting": False,
                }
                return
            exe_url = str(check.get("exe_url", ""))
            latest_version = str(check.get("latest", latest_version))
            fallback_url = str(check.get("url", fallback_url))

        self._update_state = {
            "phase": "downloading", "percent": 0, "downloaded_mb": 0.0, "total_mb": 0.0,
            "message": f"Downloading v{latest_version}...", "restarting": False,
        }
        self.log(f"[Update] Downloading v{latest_version} from GitHub...")

        def on_progress(downloaded: int, total: int) -> None:
            pct = int(round((downloaded / total) * 100)) if total > 0 else 0
            dl_mb = downloaded / (1024 * 1024)
            tot_mb = total / (1024 * 1024) if total > 0 else 0.0
            self._update_state = {
                "phase": "downloading",
                "percent": min(99, pct),
                "downloaded_mb": round(dl_mb, 1),
                "total_mb": round(tot_mb, 1),
                "message": (
                    f"Downloading v{latest_version}... {pct}% ({dl_mb:.1f} / {tot_mb:.1f} MB)"
                    if tot_mb > 0 else f"Downloading v{latest_version}... {dl_mb:.1f} MB"
                ),
                "restarting": False,
            }

        res = download_and_launch_updater(exe_url, latest_version, progress_cb=on_progress)
        if not res.get("ok"):
            err = str(res.get("error", "Update failed."))
            self._update_state = {
                "phase": "error", "percent": 0, "downloaded_mb": 0.0, "total_mb": 0.0,
                "message": err, "restarting": False,
            }
            self.log(f"[Update] Failed: {err}")
            return

        if res.get("source_mode"):
            url = fallback_url or "https://github.com/andrecmc/gilla-bot/releases/latest"
            self.open_url(url)
            self._update_state = {
                "phase": "done", "percent": 100, "downloaded_mb": 0.0, "total_mb": 0.0,
                "message": "Running from source — opened GitHub release page.", "restarting": False,
            }
            return

        self._update_state = {
            "phase": "installing", "percent": 100, "downloaded_mb": 0.0, "total_mb": 0.0,
            "message": f"Installing v{latest_version} and restarting...", "restarting": True,
        }
        self.log(f"[Update] Replacing EXE and restarting into v{latest_version}...")
        time.sleep(0.8)
        self.shutdown()
        os._exit(0)

    def check_integrity(self) -> dict:
        prov = BASE_DIR / "PROVENANCE.md"
        res = verify_self_integrity(prov if prov.is_file() else None)
        if res.get("verified") is True:
            self.log(f"[Integrity] SHA-256 VERIFIED ({res['source']}): {res['actual_sha256'][:16]}...")
        elif res.get("verified") is False:
            self.log("[Integrity] WARNING: SHA-256 mismatch vs PROVENANCE.md!")
        else:
            self.log(f"[Integrity] Computed SHA-256: {res['actual_sha256'][:16]}... (no baseline match)")
        return res

    # ------------------------------------------------------------------
    # ADB Connect, Battery, Mirror & OCR
    # ------------------------------------------------------------------

    def get_input_devices(self) -> list[dict]:
        return list_input_devices()

    def get_output_devices(self) -> list[dict]:
        return list_output_devices()

    def _resolve_cable_device_index(self) -> int | None:
        raw = (self.cable_output_device or "").strip()
        if not raw or raw == "default":
            return None
        try:
            idx = int(raw)
            info = sd.query_devices(idx)
            if info["max_output_channels"] > 0:
                return idx
        except Exception:
            pass
        # Fallback match by substring in case Windows renumbered devices
        low = raw.lower()
        try:
            for i, d in enumerate(sd.query_devices()):
                if d["max_output_channels"] > 0 and low in str(d["name"]).lower():
                    return i
        except Exception:
            pass
        return None

    def _play_active_audio(self, label: str, should_stop) -> bool:
        """Play active audio using Speaker Mode (pygame default) or Cable Mode (sounddevice output)."""
        with self._lock:
            snd = self._active_sound
            pcm = self._active_pcm
            sr = self._active_sr
            duration = max(0.1, self._audio_duration)
            mode = self.output_mode

        if mode == "cable" and pcm is not None and len(pcm) > 0:
            dev_idx = self._resolve_cable_device_index()
            try:
                dev_info = sd.query_devices(dev_idx) if dev_idx is not None else sd.query_devices(kind="output")
                max_ch = int(dev_info.get("max_output_channels", 2))
                ch = 2 if max_ch >= 2 else 1
                data = pcm
                if data.shape[1] == 1 and ch == 2:
                    data = np.repeat(data, 2, axis=1)
                elif data.shape[1] > ch:
                    data = data[:, :ch]
                start_t = time.monotonic()
                chunk = 2048
                with sd.OutputStream(samplerate=sr, device=dev_idx, channels=ch, dtype="float32") as stream:
                    pos = 0
                    total = len(data)
                    while pos < total:
                        if should_stop():
                            return False
                        end = min(total, pos + chunk)
                        buf = np.clip(data[pos:end] * float(self.volume), -1.0, 1.0).astype(np.float32, copy=False)
                        stream.write(buf)
                        pos = end
                        elapsed = time.monotonic() - start_t
                        self.audio_ring_label = label
                        self.audio_ring_text = f"{max(0, duration - elapsed):.0f}s"
                        self.audio_ring_progress = min(1.0, elapsed / duration)
                return True
            except Exception as exc:
                self.log(f"[Audio] Cable output error: {exc} (falling back to speaker)")

        if snd is None:
            return False
        snd.set_volume(self.volume)
        ch = snd.play()
        start_t = time.monotonic()
        while ch is not None and ch.get_busy():
            if should_stop():
                ch.stop()
                return False
            elapsed = time.monotonic() - start_t
            self.audio_ring_label = label
            self.audio_ring_text = f"{max(0, duration - elapsed):.0f}s"
            self.audio_ring_progress = min(1.0, elapsed / duration)
            time.sleep(0.1)
        return True

    def connect_vr(self) -> dict:
        threading.Thread(target=self._connect_vr_thread, daemon=True).start()
        return {"ok": True}

    def _sync_wireless_via_usb(self, adb_path: str) -> str | None:
        """Whenever a USB cable is connected, read the Quest's live Wi-Fi IP and update config if changed."""
        usb_serial = get_usb_serial(adb_path)
        if not usb_serial:
            return None
        old_target = self.wireless_target.strip()
        w_target, changed = ensure_wireless_adb_ready(adb_path, usb_serial, old_target)
        if w_target:
            self.wireless_target = w_target
            self.cfg["wireless_target"] = w_target
            save_config(self.cfg)
            if changed and old_target:
                self.log(f"[ADB] Quest IP changed ({old_target} -> {w_target}) — updated & armed Wireless ADB!")
            elif changed:
                self.log(f"[ADB] Wireless ADB armed at {w_target} — safe to unplug USB!")
            else:
                self.log(f"[ADB] Verified Quest Wi-Fi IP over USB: {w_target}")
        return w_target

    def _connect_vr_thread(self) -> None:
        adb_path = find_adb()
        if not adb_path:
            self.log("[ADB] ERROR: adb.exe not found.")
            return
        # Always check USB cable FIRST so a changed Quest Wi-Fi IP is detected and replaced immediately.
        w_from_usb = self._sync_wireless_via_usb(adb_path)
        target = (w_from_usb or self.wireless_target).strip()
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
                            if (
                                self.cfg.get("discord_notify_battery", True)
                                and (self._last_batt_alert_level is None or level <= self._last_batt_alert_level - 5)
                            ):
                                self._last_batt_alert_level = level
                                self._notify_discord(
                                    "Low Quest Battery",
                                    f"Quest battery is at **{level}%**{' (Weak Charger)' if weak else ''}.",
                                    color=0xFF453A,
                                )
            except Exception:
                pass
            self._battery_wake.wait(60.0)
            self._battery_wake.clear()

    def _ocr_loop(self) -> None:
        """#7 Periodically read room code & player count from GillaOS monitor."""
        while not self._shutdown_event.is_set():
            self._shutdown_event.wait(8.0)
            if not self.cfg.get("ocr_enabled", True) or not self.in_lobby:
                continue
            with self._mirror_lock:
                jpg = self._mirror_jpeg_bytes
            if not jpg:
                continue
            info = extract_room_info_from_jpeg(jpg)
            if info.get("room_code"):
                if info["room_code"] != self.room_code:
                    self.room_code = info["room_code"]
                    self.log(f"[OCR] Room detected: {self.room_code}")
            if info.get("players") is not None:
                self.room_players = info["players"]

    def _schedule_loop(self) -> None:
        """#5 Auto start/stop based on configured local time window."""
        while not self._shutdown_event.is_set():
            self._shutdown_event.wait(15.0)
            if not self.cfg.get("schedule_enabled", False):
                continue
            inside = is_within_schedule(
                str(self.cfg.get("schedule_start", "15:00")),
                str(self.cfg.get("schedule_end", "21:00")),
            )
            if inside and not self.running:
                self.log("[Schedule] Entering active window — starting broadcast.")
                self.start()
            elif not inside and self.running:
                self.log("[Schedule] Outside active window — stopping broadcast.")
                self.stop()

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
            vf = (
                "fps=15,crop=iw/2:ih:0:0,scale=640:-2"
                if self.mirror_mode == "left"
                else "fps=15,scale=820:-2"
            )

            adb_proc: subprocess.Popen | None = None
            ff_proc: subprocess.Popen | None = None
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

                threading.Thread(target=tee_h264, daemon=True).start()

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
                        fps = (len(frame_times) - 1) / (frame_times[-1] - frame_times[0]) if len(frame_times) >= 2 and frame_times[-1] > frame_times[0] else 0.0
                        b64 = base64.b64encode(latest_jpeg).decode("ascii")
                        with self._mirror_lock:
                            self._mirror_frame = f"data:image/jpeg;base64,{b64}"
                            self._mirror_jpeg_bytes = latest_jpeg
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

    # ------------------------------------------------------------------
    # Auto Lobby Recording (#4 Silence/Reaction + #2 Webhook Upload)
    # ------------------------------------------------------------------

    def _start_lobby_recording(self) -> None:
        if not self.record_enabled:
            return
        with self._rec_lock:
            if self.recording_active:
                return
            rec_dir = self.get_recordings_dir()
            ts = time.strftime("%Y-%m-%d_%H-%M-%S")
            room_tag = f"_{self.room_code}" if self.room_code else ""
            stem = f"lobby_{ts}_hop{self.hop_count}{room_tag}"
            self._rec_h264_path = rec_dir / f".tmp_{stem}.h264"
            self._rec_out_path = rec_dir / f"{stem}.mp4"
            self._rec_room_code = self.room_code
            self._rec_start_time = time.monotonic()
            try:
                self._rec_h264_file = open(self._rec_h264_path, "wb")
            except Exception as exc:
                self._rec_start_time = 0.0
                self.log(f"[Rec] Failed to open video file: {exc}")
                return
            self.recording_active = True
            self._rec_audio_stop.clear()
            if self.mirror_enabled:
                self._mirror_restart.set()

            if self.record_input_device == "quest_output":
                self._rec_audio_path = rec_dir / f".tmp_{stem}.wav"
                if self._start_scrcpy_audio(self._rec_audio_path):
                    self.log(f"[Rec] Recording Quest video + internal VR audio -> {self._rec_out_path.name}")
                else:
                    self._rec_audio_path = None
                    self.log(f"[Rec] Recording video only (scrcpy unavailable) -> {self._rec_out_path.name}")
            elif isinstance(self.record_input_device, int):
                self._rec_audio_path = rec_dir / f".tmp_{stem}.wav"
                self._rec_audio_thread = threading.Thread(
                    target=self._record_response_audio_thread,
                    args=(self.record_input_device, self._rec_audio_path),
                    daemon=True,
                )
                self._rec_audio_thread.start()
                self.log(f"[Rec] Recording video + PC mic -> {self._rec_out_path.name}")
            else:
                self._rec_audio_path = None
                self.log(f"[Rec] Recording video only -> {self._rec_out_path.name}")

    def _start_scrcpy_audio(self, out_wav: Path) -> bool:
        scrcpy_path = find_scrcpy()
        adb_path = find_adb()
        serial = self.serial or self._mirror_serial
        if not scrcpy_path or not serial:
            return False
        env = os.environ.copy()
        if adb_path:
            env["ADB"] = adb_path
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if os.name == "nt":
            creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            self._rec_scrcpy_proc = subprocess.Popen(
                [
                    scrcpy_path, "-s", serial,
                    "--audio-source=output",
                    "--audio-codec=raw",
                    "--audio-buffer=200",
                    "--record-format=wav",
                    "--no-video", "--no-playback", "--no-window",
                    f"--record={out_wav}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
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
            self.log(f"[Rec] Response audio error: {exc}")

    def _stop_lobby_recording(self) -> None:
        with self._rec_lock:
            if not self.recording_active:
                return
            self.recording_active = False
            h264_file = self._rec_h264_file
            self._rec_h264_file = None
            h264_path = self._rec_h264_path
            audio_path = self._rec_audio_path
            out_path = self._rec_out_path
            room_code = self._rec_room_code or self.room_code
            rec_elapsed = (
                max(0.5, time.monotonic() - self._rec_start_time)
                if self._rec_start_time > 0
                else 0.0
            )
            self._rec_start_time = 0.0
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
                if os.name == "nt":
                    os.kill(scrcpy_proc.pid, signal.CTRL_BREAK_EVENT)
                else:
                    scrcpy_proc.terminate()
                scrcpy_proc.wait(timeout=2.5)
            except Exception:
                try:
                    scrcpy_proc.terminate()
                    scrcpy_proc.wait(timeout=1.5)
                except Exception:
                    try:
                        scrcpy_proc.kill()
                    except Exception:
                        pass
            try:
                if scrcpy_proc.stderr is not None:
                    err_txt = scrcpy_proc.stderr.read().strip()
                    audio_missing = audio_path is None or not audio_path.is_file() or audio_path.stat().st_size <= 256
                    if err_txt and (audio_missing or "ERROR" in err_txt or "WARN" in err_txt):
                        self.log(f"[Rec] scrcpy: {err_txt.splitlines()[-1][:160]}")
            except Exception:
                pass
        if audio_thread is not None:
            audio_thread.join(timeout=3.0)

        if h264_path and out_path:
            threading.Thread(
                target=self._mux_recording_thread,
                args=(h264_path, audio_path, out_path, room_code, rec_elapsed),
                daemon=True,
            ).start()

    def _measure_h264_fps(self, h264_path: Path, ffmpeg_path: str, rec_elapsed: float) -> tuple[float, int]:
        """Count raw H.264 frames and derive the real-time average FPS against wall-clock duration."""
        if rec_elapsed <= 0.0:
            return 30.0, 0
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            res = subprocess.run(
                [
                    ffmpeg_path, "-hide_banner",
                    "-f", "h264", "-i", str(h264_path),
                    "-c", "copy", "-f", "null", "NUL" if os.name == "nt" else "/dev/null",
                ],
                capture_output=True, text=True, timeout=30, creationflags=creationflags,
            )
            matches = re.findall(r"frame=\s*(\d+)", res.stderr or "")
            if matches:
                frames = int(matches[-1])
                if frames > 0:
                    fps = max(5.0, min(90.0, frames / rec_elapsed))
                    return fps, frames
        except Exception:
            pass
        return 30.0, 0

    def _mux_recording_thread(
        self,
        h264_path: Path,
        audio_path: Path | None,
        out_path: Path,
        room_code: str,
        rec_elapsed: float = 0.0,
    ) -> None:
        ffmpeg_path = find_ffmpeg()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            has_video = h264_path.is_file() and h264_path.stat().st_size > 1024
            audio_size = audio_path.stat().st_size if (audio_path is not None and audio_path.is_file()) else 0
            has_audio = audio_path is not None and audio_size > 256

            if audio_path is not None and not has_audio:
                self.log(f"[Rec] Audio track missing/empty ({audio_size} bytes); saving video only.")

            # #4 Analyze audio levels for reaction detection / silence skip
            levels = {"peak_db": -99.0, "mean_db": -99.0, "has_reaction": False}
            if has_audio and audio_path is not None:
                levels = analyze_audio_levels(audio_path, ffmpeg_path)
                thresh = float(self.cfg.get("silence_threshold_db", -36.0))
                if self.cfg.get("skip_silent_clips", False) and levels["peak_db"] < thresh:
                    self.log(f"[Rec] Skipped silent lobby clip (peak {levels['peak_db']} dB < {thresh} dB).")
                    return

            if not ffmpeg_path or (not has_video and not has_audio):
                if has_audio and audio_path is not None:
                    fallback = out_path.with_suffix(audio_path.suffix)
                    audio_path.replace(fallback)
                    self.recordings_count += 1
                    self.log(f"[Rec] Saved response audio: {fallback.name}")
                else:
                    self.log("[Rec] Recording skipped (empty capture).")
                return

            input_fps = 30.0
            if has_video:
                input_fps, frame_count = self._measure_h264_fps(h264_path, ffmpeg_path, rec_elapsed)
                if frame_count > 0:
                    self.log(f"[Rec] Video timing: {frame_count} frames / {rec_elapsed:.1f}s -> {input_fps:.2f} fps")

            if has_video and has_audio and audio_path is not None:
                cmd = [
                    ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
                    "-r", f"{input_fps:.4f}", "-f", "h264", "-i", str(h264_path),
                    "-i", str(audio_path),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-vf", "crop=iw/2:ih:0:0",
                    "-fps_mode", "cfr", "-r", "30",
                    "-pix_fmt", "yuv420p",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                    "-c:a", "aac", "-b:a", "128k",
                    "-shortest", "-movflags", "+faststart",
                    str(out_path),
                ]
            elif has_video:
                cmd = [
                    ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
                    "-r", f"{input_fps:.4f}", "-f", "h264", "-i", str(h264_path),
                    "-vf", "crop=iw/2:ih:0:0",
                    "-fps_mode", "cfr", "-r", "30",
                    "-pix_fmt", "yuv420p",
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
                with self._lock:
                    self.cfg["stats_total_clips"] = int(self.cfg.get("stats_total_clips", 0)) + 1
                    save_config(self.cfg)
                size_mb = out_path.stat().st_size / (1024 * 1024)
                self.clip_meta[out_path.name] = {
                    "starred": bool(levels["has_reaction"]),
                    "room_code": room_code,
                    "peak_db": levels["peak_db"],
                    "has_reaction": levels["has_reaction"],
                }
                save_clip_meta(self.clip_meta)
                tag = " · REACTION" if levels["has_reaction"] else ""
                self.log(f"[Rec] Saved clip: {out_path.name} ({size_mb:.1f} MB, peak {levels['peak_db']} dB{tag})")

                if self.cfg.get("discord_notify_clips", True):
                    upload_file = out_path if self.cfg.get("discord_upload_clips", False) else None
                    self._notify_discord(
                        "Lobby Clip Saved" + (" (Loud Reaction!)" if levels["has_reaction"] else ""),
                        f"**File:** `{out_path.name}`\n**Size:** {size_mb:.1f} MB · **Peak:** {levels['peak_db']} dB"
                        + (f"\n**Room:** `{room_code}`" if room_code else ""),
                        color=0xFF453A if levels["has_reaction"] else 0x10F48B,
                        file_path=upload_file,
                    )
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

    # ------------------------------------------------------------------
    # Broadcast Control Loop
    # ------------------------------------------------------------------

    def start(self) -> dict:
        if self.running:
            return {"ok": True}
        self.running = True
        self._stop_event.clear()
        self.play_count = 0
        self.hop_count = 0
        self._session_start = time.monotonic()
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
        if self._session_start is not None:
            elapsed = max(0.0, time.monotonic() - self._session_start)
            with self._lock:
                self.cfg["stats_total_seconds"] = float(self.cfg.get("stats_total_seconds", 0.0)) + elapsed
                save_config(self.cfg)
            self._session_start = None
        self.running = False
        self._stop_event.set()
        pygame.mixer.stop()
        try:
            sd.stop()
        except Exception:
            pass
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

    def stop_all_audio(self) -> dict:
        """Immediately silence all playing audio without stopping ADB or leaving the lobby."""
        self._audio_cancel.set()
        try:
            pygame.mixer.stop()
        except Exception:
            pass
        try:
            sd.stop()
        except Exception:
            pass
        if not self.running:
            self.phase = "idle"
            self.audio_ring_label = "Next Play"
            self.audio_ring_text = "--s"
            self.audio_ring_progress = 0.0
        self.log("[Audio] All audio stopped.")
        return {"ok": True}

    def play_once(self) -> dict:
        if self._active_sound is None:
            self._rebuild_active_sound()
        if self._active_sound is None:
            self.log(f"[Audio] ERROR: Missing audio file {self._audio_path}")
            return {"ok": False}
        self._audio_cancel.clear()
        threading.Thread(target=self._play_test_thread, daemon=True).start()
        return {"ok": True}

    def _play_test_thread(self) -> None:
        if self._active_sound is None and self._active_pcm is None:
            return
        mode_tag = "CABLE" if self.output_mode == "cable" else "SPEAKER"
        self.log(f"[Audio] Test play [{mode_tag}]: {self._audio_path.name} ({self._audio_duration:.1f}s).")
        prev_phase = self.phase
        if not self.running:
            self.phase = "playing"
        self._play_active_audio(
            "Test Play",
            lambda: self._audio_cancel.is_set() or (self.running and prev_phase != "playing"),
        )
        if not self.running:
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
        self.room_code = ""
        self.room_players = None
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
        with self._lock:
            self.cfg["stats_total_hops"] = int(self.cfg.get("stats_total_hops", 0)) + 1
            save_config(self.cfg)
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
        next_keepawake = 0.0
        next_poll = 0.0
        self._lobby_deadline = None

        while not self._stop_event.is_set():
            now = time.monotonic()
            try:
                # Always verify live Wi-Fi IP whenever USB is plugged in (even if a stale wireless entry exists).
                if get_usb_serial(adb_path) and last_serial is None:
                    self._sync_wireless_via_usb(adb_path)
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
                if last_serial is not None:
                    self.log("[ADB] Quest disconnected. Waiting...")
                    last_serial = None
                if self.phase != "idle":
                    self.phase = "searching"
                self._stop_event.wait(4)
                continue

            if serial != last_serial:
                if ":" not in serial:
                    w_target = self._sync_wireless_via_usb(adb_path)
                    if w_target:
                        serial = get_connected_device(adb_path, w_target) or serial
                self.serial = serial
                last_serial = serial
                last_in_lobby = None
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
                    if not is_app_focused(adb_path, serial, pkg):
                        if self.in_lobby or last_in_lobby is not False:
                            self.log(f"[ADB] Not in {pkg} — opening/focusing it first...")
                        self.in_lobby = False
                        self._lobby_deadline = None
                        self.udp_count = 0
                        self.mic_active = False
                        self.stay_remaining = None
                        self.stay_progress = 0.0
                        if self.recording_active:
                            self._stop_lobby_recording()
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
                            if self.cfg.get("discord_notify_lobby", True):
                                self._notify_discord(
                                    "Entered GILLA Lobby",
                                    f"Hop #{self.hop_count} · Stay duration: **{int(round(self.lobby_stay_seconds))}s**",
                                    color=0x10F48B,
                                )
                        else:
                            self._lobby_deadline = None
                            self.room_code = ""
                            self.room_players = None
                            if self.recording_active:
                                self._stop_lobby_recording()
                            self.log(f"[Lobby] Waiting for lobby (udp={self.udp_count}, mic={'on' if self.mic_active else 'off'})...")
                    last_in_lobby = in_lobby
                    self.in_lobby = in_lobby
                except Exception as exc:
                    self.log(f"[Lobby] Poll error: {exc}")
                next_poll = time.monotonic() + 2.0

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
                with self._lock:
                    self.cfg["stats_total_hops"] = int(self.cfg.get("stats_total_hops", 0)) + 1
                    save_config(self.cfg)

                # #5 Max-lobbies auto-stop check
                max_l = int(self.cfg.get("max_lobbies", 0))
                if max_l > 0 and self.hop_count >= max_l:
                    self.log(f"[Schedule] Reached max lobbies ({max_l}). Stopping broadcast.")
                    self.stop()
                    break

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

            snd = self._active_sound
            if snd is None:
                self._rebuild_active_sound()
                snd = self._active_sound
                if snd is None:
                    self._stop_event.wait(1.0)
                    continue

            self.play_count += 1
            with self._lock:
                self.cfg["stats_total_plays"] = int(self.cfg.get("stats_total_plays", 0)) + 1
                save_config(self.cfg)
            self.phase = "playing"
            mode_tag = "CABLE" if self.output_mode == "cable" else "SPEAKER"
            self.log(f"[Audio] Play #{self.play_count} [{mode_tag}]: {self._audio_path.name} ({self._audio_duration:.1f}s).")
            interrupted = {"reason": ""}

            def _should_stop_play() -> bool:
                if self._stop_event.is_set():
                    interrupted["reason"] = "stop"
                    return True
                if self._audio_cancel.is_set():
                    interrupted["reason"] = "cancel"
                    return True
                if not (self.audio_only or self.in_lobby):
                    interrupted["reason"] = "hop"
                    return True
                return False

            finished = self._play_active_audio("Playing", _should_stop_play)
            if not finished and interrupted["reason"] == "hop":
                self.log(f"[Audio] Play #{self.play_count} interrupted (hopping lobby).")

            if self._audio_cancel.is_set():
                self._audio_cancel.clear()

            if self._stop_event.is_set():
                break
            if not (self.audio_only or self.in_lobby):
                continue

            self.log(f"[Audio] Play #{self.play_count} finished.")
            self._advance_playlist()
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
            eyebrow, headline = f"System Ready · v{APP_VERSION}", "Standing By"
            subtext = "Connect your Meta Quest 2 via USB or Wireless ADB, then press Start to auto-launch GILLA, broadcast in lobbies, and record reactions."
            mode_label = "AUDIO ONLY" if self.audio_only else "STANDBY"
        elif self.phase == "playing":
            eyebrow = "On Air · Transmitting"
            headline = "Broadcasting Warning"
            subtext = f"Playing {self._audio_path.name} (Play #{self.play_count}) at {int(round(self.volume * 100))}% gain."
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
            "version": APP_VERSION,
            "running": self.running,
            "phase": self.phase,
            "mode_label": mode_label,
            "eyebrow": eyebrow,
            "headline": headline,
            "subtext": subtext,
            "audio_name": self._audio_path.name,
            "audio_duration": self._audio_duration,
            "serial": self.serial or self._mirror_serial,
            "wireless_target": self.wireless_target,
            "in_lobby": self.in_lobby,
            "room_code": self.room_code,
            "room_players": self.room_players,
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
            "stats": self._get_stats_snapshot(),
            "logs": logs_copy,
        }

    def shutdown(self) -> None:
        if self.recording_active:
            self._stop_lobby_recording()
        self._stop_event.set()
        self._shutdown_event.set()
        self._battery_wake.set()
        self._hotkeys.stop()
        if self._tray_icon:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        try:
            pygame.mixer.stop()
            pygame.mixer.quit()
        except Exception:
            pass


def main() -> None:
    controller = BotController()
    window = webview.create_window(
        title=f"GILLA // Broadcast Console v{APP_VERSION}",
        url=str(UI_HTML),
        js_api=controller,
        width=1360,
        height=840,
        min_size=(1080, 700),
        background_color="#060709",
    )
    controller.set_window(window)
    window.events.closed += controller.shutdown
    webview.start(debug=False)


if __name__ == "__main__":
    main()
