"""
GILLA // Broadcast Console — Extended Features Module (v3.0)
Copyright (c) 2026 andrecmc. All Rights Reserved.
Canonical Repository: https://github.com/andrecmc/gilla-bot
License: Proprietary (see LICENSE)
Project ID: GILLA-BOT-ACMC-2026-V3.0
"""

from __future__ import annotations

import base64
import concurrent.futures
import ctypes
import ctypes.wintypes as wintypes
import datetime
import hashlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

APP_VERSION = "3.3.1"
GITHUB_REPO = "andrecmc/gilla-bot"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_PROVENANCE_RAW = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/PROVENANCE.md"

APPDATA_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "gilla_bot"
CONFIG_PATH = APPDATA_DIR / "config.json"
CLIP_META_PATH = APPDATA_DIR / "clips_meta.json"
TEMP_AUDIO_DIR = APPDATA_DIR / "tmp_audio"


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


# ---------------------------------------------------------------------------
# Persistent Configuration & Clip Metadata
# ---------------------------------------------------------------------------

def default_config() -> dict:
    return {
        "volume": 1.0,
        "pause_seconds": 25.0,
        "lobby_stay_seconds": 300.0,
        "wireless_target": "192.168.68.81:5555",
        "package": "com.playgilla.gilla",
        "audio_only": False,
        "output_mode": "speaker",       # speaker | cable
        "cable_output_device": "",      # "" = system default (3.5mm aux jack), or device index string
        "record_enabled": True,
        "record_input_device": "quest_output",
        "recordings_dir": "",
        # #1 Playlist
        "playlist": [],
        "playlist_mode": "sequential",  # sequential | shuffle | single
        "active_clip_index": 0,
        # #2 Discord Webhook
        "discord_webhook_url": "",
        "discord_notify_lobby": True,
        "discord_notify_clips": True,
        "discord_notify_battery": True,
        "discord_upload_clips": False,
        # #4 Silence / Reaction detection
        "skip_silent_clips": False,
        "silence_threshold_db": -36.0,
        # #5 Smart Schedule
        "schedule_enabled": False,
        "schedule_start": "15:00",
        "schedule_end": "21:00",
        "max_lobbies": 0,  # 0 = unlimited
        # #6 Saved Device Profiles
        "device_profiles": [
            {"name": "Main Quest 2", "target": "192.168.68.81:5555", "package": "com.playgilla.gilla"}
        ],
        # #7 OCR Room Code Reader
        "ocr_enabled": True,
        # #8 Audio DSP Effects
        "fx_pitch": 1.0,        # 0.65 - 1.45
        "fx_speed": 1.0,        # 0.70 - 1.40
        "fx_distortion": 0.0,   # 0.0 - 1.0
        "fx_static": 0.0,       # 0.0 - 0.5
        "fx_robot_hz": 0.0,     # 0 - 180 Hz ring modulation
        # #9 Hotkeys
        "hotkeys_enabled": True,
        # #11 Cumulative Discord Status Stats
        "stats_total_seconds": 0.0,
        "stats_total_hops": 0,
        "stats_total_clips": 0,
        "stats_total_plays": 0,
        "stats_total_webhooks": 0,
        "discord_status_message_id": "",
    }


def load_config() -> dict:
    cfg = default_config()
    try:
        if CONFIG_PATH.is_file():
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
    except Exception:
        pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        APPDATA_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_clip_meta() -> dict:
    try:
        if CLIP_META_PATH.is_file():
            data = json.loads(CLIP_META_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_clip_meta(meta: dict) -> None:
    try:
        APPDATA_DIR.mkdir(parents=True, exist_ok=True)
        CLIP_META_PATH.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# #1 & #8 Audio Loading + Real-Time Robot Voice DSP Effects
# ---------------------------------------------------------------------------

def decode_audio_to_pcm(audio_path: Path, ffmpeg_path: str | None) -> tuple[np.ndarray, int]:
    """Decode WAV/MP3/OGG/M4A into float32 stereo/mono PCM array (frames, ch) and sample_rate."""
    suffix = audio_path.suffix.lower()
    wav_to_read = audio_path
    temp_wav: Path | None = None

    if suffix != ".wav":
        if not ffmpeg_path:
            raise RuntimeError(f"ffmpeg is required to load {suffix} files.")
        TEMP_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        temp_wav = TEMP_AUDIO_DIR / f"dec_{hashlib.md5(str(audio_path).encode()).hexdigest()[:10]}.wav"
        res = subprocess.run(
            [
                ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(audio_path),
                "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2",
                str(temp_wav),
            ],
            capture_output=True, text=True, timeout=30,
            creationflags=_creation_flags(),
        )
        if res.returncode != 0 or not temp_wav.is_file():
            raise RuntimeError(f"Failed to convert {audio_path.name}: {res.stderr.strip()}")
        wav_to_read = temp_wav

    try:
        with wave.open(str(wav_to_read), "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
    finally:
        if temp_wav and temp_wav.is_file():
            try:
                temp_wav.unlink()
            except Exception:
                pass

    if sw == 2:
        data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 4:
        data = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif sw == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported sample width: {sw * 8}-bit")

    return data.reshape(-1, ch), sr


def _resample_linear(data: np.ndarray, factor: float) -> np.ndarray:
    """Resample along axis 0 by length multiplier `factor` (>1 slower, <1 faster)."""
    if abs(factor - 1.0) < 0.01:
        return data
    n = data.shape[0]
    new_n = max(1, int(round(n * factor)))
    x_old = np.linspace(0.0, 1.0, n, endpoint=False)
    x_new = np.linspace(0.0, 1.0, new_n, endpoint=False)
    out = np.empty((new_n, data.shape[1]), dtype=np.float32)
    for c in range(data.shape[1]):
        out[:, c] = np.interp(x_new, x_old, data[:, c])
    return out


def apply_audio_fx(
    data: np.ndarray,
    sample_rate: int,
    pitch: float = 1.0,
    speed: float = 1.0,
    distortion: float = 0.0,
    static_level: float = 0.0,
    robot_hz: float = 0.0,
) -> tuple[np.ndarray, int]:
    """Apply lightweight numpy DSP effects (pitch, speed, distortion, static, ring-mod robot)."""
    out = data.astype(np.float32, copy=True)

    # Combined speed/pitch resampling (fast, artifact-free, zero extra C deps).
    combined_factor = 1.0 / max(0.35, (pitch * speed))
    if abs(combined_factor - 1.0) >= 0.01:
        out = _resample_linear(out, combined_factor)

    # Ring modulation for robotic/cybernetic voice.
    if robot_hz > 1.0:
        t = np.arange(out.shape[0], dtype=np.float32) / float(sample_rate)
        carrier = np.sin(2.0 * np.pi * robot_hz * t)[:, None]
        out = (out * 0.55) + (out * carrier * 0.75)

    # Soft-clipping overdrive distortion.
    if distortion > 0.01:
        drive = 1.0 + distortion * 14.0
        out = np.tanh(out * drive) / np.tanh(drive)

    # Radio static noise bed.
    if static_level > 0.005:
        rng = np.random.default_rng(42)
        noise = rng.normal(0.0, static_level * 0.18, size=out.shape).astype(np.float32)
        out = out + noise

    out = np.clip(out, -0.99, 0.99)
    return out, sample_rate


def write_wav_bytes(data: np.ndarray, sample_rate: int) -> bytes:
    pcm = np.clip(data * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(pcm.shape[1])
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


# ---------------------------------------------------------------------------
# #2 Discord Webhook Notifications & Clip Upload
# ---------------------------------------------------------------------------

def send_discord_webhook(
    webhook_url: str,
    title: str,
    description: str,
    color: int = 0x10F48B,
    file_path: Path | None = None,
    fields: list[dict] | None = None,
    edit_message_id: str | None = None,
) -> tuple[bool, str, str | None]:
    """Send (or edit) a Discord webhook embed. Returns (ok, detail, message_id)."""
    url = (webhook_url or "").strip()
    if not url or not url.startswith("https://"):
        return False, "Invalid or empty webhook URL.", None

    embed: dict = {
        "title": title,
        "description": description,
        "color": color,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "footer": {"text": f"GILLA // Broadcast Console v{APP_VERSION}"},
    }
    if fields:
        embed["fields"] = fields
    payload_json = json.dumps({"username": "GILLA Bot", "embeds": [embed]})

    try:
        if file_path and file_path.is_file() and file_path.stat().st_size <= 8 * 1024 * 1024:
            boundary = f"----GillaBoundary{int(time.time() * 1000)}"
            parts = [
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="payload_json"\r\n'
                "Content-Type: application/json\r\n\r\n"
                f"{payload_json}\r\n".encode("utf-8"),
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files[0]"; filename="{file_path.name}"\r\n'
                "Content-Type: video/mp4\r\n\r\n".encode("utf-8"),
                file_path.read_bytes(),
                f"\r\n--{boundary}--\r\n".encode("utf-8"),
            ]
            body = b"".join(parts)
            target_url = f"{url}?wait=true" if "?" not in url else f"{url}&wait=true"
            req = urllib.request.Request(
                target_url,
                data=body,
                headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "User-Agent": "GILLA-Bot-Console/3.1",
                },
                method="POST",
            )
        elif edit_message_id:
            base = url.split("?", 1)[0].rstrip("/")
            target_url = f"{base}/messages/{edit_message_id}"
            req = urllib.request.Request(
                target_url,
                data=payload_json.encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "GILLA-Bot-Console/3.1",
                },
                method="PATCH",
            )
        else:
            target_url = f"{url}?wait=true" if "?" not in url else f"{url}&wait=true"
            req = urllib.request.Request(
                target_url,
                data=payload_json.encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "GILLA-Bot-Console/3.1",
                },
                method="POST",
            )

        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            msg_id = None
            try:
                msg_id = json.loads(raw).get("id")
            except Exception:
                pass
            if 200 <= resp.status < 300:
                return True, f"Sent (HTTP {resp.status})", msg_id
            return False, f"HTTP {resp.status}", None
    except urllib.error.HTTPError as exc:
        if edit_message_id and exc.code == 404:
            # Message deleted in Discord; caller can post a fresh one.
            return False, "HTTP 404", None
        return False, f"HTTP {exc.code}", None
    except Exception as exc:
        return False, str(exc)[:140], None


# ---------------------------------------------------------------------------
# #4 Audio Reaction / Silence Analyzer
# ---------------------------------------------------------------------------

def analyze_audio_levels(audio_path: Path, ffmpeg_path: str | None) -> dict:
    """Return peak_db, mean_db, and has_reaction flag for a recorded audio/video file."""
    if not audio_path or not audio_path.is_file() or not ffmpeg_path:
        return {"peak_db": -99.0, "mean_db": -99.0, "has_reaction": False}
    try:
        res = subprocess.run(
            [
                ffmpeg_path, "-hide_banner", "-i", str(audio_path),
                "-af", "volumedetect",
                "-vn", "-sn", "-dn",
                "-f", "null", "NUL" if os.name == "nt" else "/dev/null",
            ],
            capture_output=True, text=True, timeout=30,
            creationflags=_creation_flags(),
        )
        out = res.stderr or ""
        peak_m = re.search(r"max_volume:\s*(-?[\d.]+)\s*dB", out)
        mean_m = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", out)
        peak_db = float(peak_m.group(1)) if peak_m else -99.0
        mean_db = float(mean_m.group(1)) if mean_m else -99.0
        return {"peak_db": round(peak_db, 1), "mean_db": round(mean_db, 1), "has_reaction": peak_db >= -20.0}
    except Exception:
        return {"peak_db": -99.0, "mean_db": -99.0, "has_reaction": False}


# ---------------------------------------------------------------------------
# #5 Smart Schedule Helper
# ---------------------------------------------------------------------------

def is_within_schedule(start_hhmm: str, end_hhmm: str) -> bool:
    """Return True if local current time falls inside [start_hhmm, end_hhmm]."""
    try:
        sh, sm = map(int, start_hhmm.split(":"))
        eh, em = map(int, end_hhmm.split(":"))
        now = datetime.datetime.now().time()
        start = datetime.time(sh, sm)
        end = datetime.time(eh, em)
        if start <= end:
            return start <= now <= end
        # Overnight window (e.g., 22:00 -> 06:00)
        return now >= start or now <= end
    except Exception:
        return True


# ---------------------------------------------------------------------------
# #6 Local Subnet Port-5555 Scanner (Auto-Find Quest IP)
# ---------------------------------------------------------------------------

def _get_local_ipv4() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return None


def _probe_port(ip: str, port: int = 5555, timeout: float = 0.28) -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            if s.connect_ex((ip, port)) == 0:
                return f"{ip}:{port}"
    except Exception:
        pass
    return None


def scan_subnet_for_adb(port: int = 5555) -> list[str]:
    """Scan the PC's local /24 subnet for devices with ADB TCP port 5555 open."""
    local_ip = _get_local_ipv4()
    if not local_ip:
        return []
    prefix = ".".join(local_ip.split(".")[:3])
    candidates = [f"{prefix}.{i}" for i in range(1, 255) if f"{prefix}.{i}" != local_ip]
    found: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        for result in ex.map(lambda ip: _probe_port(ip, port), candidates):
            if result:
                found.append(result)
    return found


# ---------------------------------------------------------------------------
# #7 Room Code Reader (Windows Built-in OCR — zero extra ML models!)
# ---------------------------------------------------------------------------

def extract_room_info_from_jpeg(jpeg_bytes: bytes) -> dict:
    """Attempt to read GillaOS room code & player count using Windows.Media.Ocr."""
    if os.name != "nt" or not jpeg_bytes:
        return {}
    tmp_path = None
    try:
        APPDATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = APPDATA_DIR / "_ocr_crop.png"
        img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
        # Crop center region where the GillaOS CRT monitor normally sits.
        w, h = img.size
        crop = img.crop((int(w * 0.20), int(h * 0.22), int(w * 0.85), int(h * 0.72)))
        crop.save(tmp_path, format="PNG")

        ps_script = f"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
function Await($op, $type) {{
    $m = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    }} | Select-Object -First 1
    $t = $m.MakeGenericMethod($type).Invoke($null, @($op))
    $t.Wait()
    return $t.Result
}}
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{str(tmp_path)}')) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
$result = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
$result.Text
"""
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True, text=True, timeout=6,
            creationflags=_creation_flags(),
        )
        text = (res.stdout or "").upper()
        info: dict = {}
        if text:
            m_room = re.search(r"ROOM[:\s]+([A-Z0-9]{3,8})", text)
            if m_room:
                info["room_code"] = m_room.group(1)
            m_players = re.search(r"PLAYERS\s+IN\s+ROOM[:\s]+(\d{1,2})", text)
            if m_players:
                info["players"] = int(m_players.group(1))
        return info
    except Exception:
        return {}
    finally:
        if tmp_path and tmp_path.is_file():
            try:
                tmp_path.unlink()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# #9 Global Hotkeys (Pure Win32 RegisterHotKey) & System Tray Icon
# ---------------------------------------------------------------------------

class GlobalHotkeyManager:
    """Registers Ctrl+Shift+B (toggle), Ctrl+Shift+H (hop), Ctrl+Shift+L (leave)."""

    MOD_CONTROL = 0x0002
    MOD_SHIFT = 0x0004
    WM_HOTKEY = 0x0312

    def __init__(self, callbacks: dict[str, callable]) -> None:
        self._callbacks = callbacks
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None

    def start(self) -> None:
        if os.name != "nt" or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if os.name == "nt" and self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)  # WM_QUIT
            except Exception:
                pass

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()
        mods = self.MOD_CONTROL | self.MOD_SHIFT
        mapping = {
            1: (ord("B"), "toggle"),
            2: (ord("H"), "hop"),
            3: (ord("L"), "leave"),
        }
        registered = []
        for hk_id, (vk, _) in mapping.items():
            if user32.RegisterHotKey(None, hk_id, mods, vk):
                registered.append(hk_id)

        msg = wintypes.MSG()
        try:
            while not self._stop.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == self.WM_HOTKEY:
                    item = mapping.get(msg.wParam)
                    if item:
                        cb = self._callbacks.get(item[1])
                        if cb:
                            try:
                                threading.Thread(target=cb, daemon=True).start()
                            except Exception:
                                pass
        finally:
            for hk_id in registered:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass


def create_tray_image() -> Image.Image:
    """Load logo #51 for the Windows system tray icon (fallback to generated icon)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    icon_png = base / "assets" / "app_icon.png"
    if icon_png.is_file():
        try:
            return Image.open(icon_png).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
        except Exception:
            pass
    img = Image.new("RGBA", (64, 64), (6, 7, 9, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(14, 16, 22, 255), outline=(45, 52, 66, 255), width=2)
    draw.ellipse((20, 20, 44, 44), fill=(255, 69, 58, 255))
    return img


# ---------------------------------------------------------------------------
# #10 Auto-Update Checker & SHA-256 Integrity Verifier
# ---------------------------------------------------------------------------

def check_for_updates() -> dict:
    try:
        req = urllib.request.Request(
            GITHUB_LATEST_RELEASE_API,
            headers={"User-Agent": "GILLA-Bot-Console/3.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        latest_tag = str(data.get("tag_name", "")).lstrip("vV")
        html_url = str(data.get("html_url", f"https://github.com/{GITHUB_REPO}/releases"))
        published = str(data.get("published_at", ""))[:10]

        def parse_v(v: str) -> tuple[int, ...]:
            nums = re.findall(r"\d+", v)
            return tuple(int(x) for x in nums[:3]) if nums else (0,)

        exe_url = ""
        exe_size = 0
        exe_name = ""
        for asset in data.get("assets") or []:
            name = str(asset.get("name", ""))
            if name.lower().endswith(".exe"):
                exe_url = str(asset.get("browser_download_url", ""))
                exe_size = int(asset.get("size") or 0)
                exe_name = name
                break

        update_available = parse_v(latest_tag) > parse_v(APP_VERSION)
        return {
            "ok": True,
            "current": APP_VERSION,
            "latest": latest_tag or data.get("tag_name", "unknown"),
            "update_available": update_available,
            "url": html_url,
            "exe_url": exe_url,
            "exe_name": exe_name,
            "exe_size": exe_size,
            "published": published,
            "frozen": bool(getattr(sys, "frozen", False)),
        }
    except Exception as exc:
        return {"ok": False, "current": APP_VERSION, "error": str(exc)[:120]}


def download_and_launch_updater(exe_url: str, version: str, progress_cb=None) -> dict:
    """Download the new GILLA_Bot_UI.exe and launch a detached helper script to replace & restart."""
    if not exe_url:
        return {"ok": False, "error": "No .exe release asset found on GitHub."}
    if not getattr(sys, "frozen", False):
        return {
            "ok": True,
            "source_mode": True,
            "restarting": False,
            "message": "Running from Python source — opening GitHub release page.",
        }

    updates_dir = APPDATA_DIR / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    safe_ver = re.sub(r"[^0-9A-Za-z._-]", "_", version or "latest")
    part_path = updates_dir / f"GILLA_Bot_UI_{safe_ver}.exe.part"
    new_exe = updates_dir / f"GILLA_Bot_UI_{safe_ver}.exe"
    target_exe = Path(sys.executable).resolve()
    pid = os.getpid()

    try:
        req = urllib.request.Request(
            exe_url,
            headers={"User-Agent": "GILLA-Bot-Console/3.3"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            with open(part_path, "wb") as f:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total)

        if not part_path.is_file() or part_path.stat().st_size < 1_000_000:
            try:
                part_path.unlink()
            except Exception:
                pass
            return {"ok": False, "error": "Downloaded update file was incomplete."}

        if new_exe.exists():
            new_exe.unlink()
        part_path.replace(new_exe)

        bat_path = updates_dir / "apply_update.bat"
        bat_text = f"""@echo off
setlocal
set "PID={pid}"
set "SRC={new_exe}"
set "DST={target_exe}"
:waitloop
tasklist /FI "PID eq %PID%" 2>NUL | find /I "%PID%" >NUL
if "%ERRORLEVEL%"=="0" (
    timeout /t 1 /nobreak >NUL
    goto waitloop
)
timeout /t 1 /nobreak >NUL
move /Y "%SRC%" "%DST%" >NUL
if errorlevel 1 (
    copy /Y "%SRC%" "%DST%" >NUL
)
start "" "%DST%"
del "%~f0"
"""
        bat_path.write_text(bat_text, encoding="utf-8")

        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        subprocess.Popen(
            ["cmd.exe", "/c", str(bat_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        return {"ok": True, "restarting": True, "source_mode": False, "target": str(target_exe)}
    except Exception as exc:
        try:
            if part_path.is_file():
                part_path.unlink()
        except Exception:
            pass
        return {"ok": False, "error": str(exc)[:160]}


def verify_self_integrity(local_provenance: Path | None = None) -> dict:
    """Compute SHA-256 of the running executable (or gilla_gui.py) and compare to PROVENANCE.md."""
    target = Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__).with_name("gilla_gui.py")
    sha = hashlib.sha256()
    with open(target, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(chunk)
    actual = sha.hexdigest().upper()

    expected = None
    source = "local"
    if local_provenance and local_provenance.is_file():
        text = local_provenance.read_text(encoding="utf-8", errors="ignore")
        m = re.search(rf"`[^`]*{re.escape(target.name)}`\s*\|\s*`([0-9A-Fa-f]{{64}})`", text)
        if m:
            expected = m.group(1).upper()
    if expected is None:
        try:
            req = urllib.request.Request(GITHUB_PROVENANCE_RAW, headers={"User-Agent": "GILLA-Bot-Console/3.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                text = resp.read().decode("utf-8", errors="ignore")
            m = re.search(rf"`[^`]*{re.escape(target.name)}`\s*\|\s*`([0-9A-Fa-f]{{64}})`", text)
            if m:
                expected = m.group(1).upper()
                source = "github"
        except Exception:
            pass

    return {
        "file": target.name,
        "actual_sha256": actual,
        "expected_sha256": expected,
        "verified": (expected == actual) if expected else None,
        "source": source if expected else "none",
    }
