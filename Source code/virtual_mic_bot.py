import argparse
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np
import sounddevice as sd

from gilla_bot import (
    DEFAULT_AUDIO,
    DEFAULT_KEEPAWAKE_INTERVAL_SECONDS,
    DEFAULT_PAUSE_SECONDS,
    DEFAULT_RESTART_INTERVAL_SECONDS,
    GILLA_PACKAGE,
    adb_worker,
    wait_while_in_lobby,
)

VIRTUAL_KEYWORDS = ("cable input", "vb-audio", "voicemod", "virtual", "voicemeeter")


def load_wav_float32(audio_path: Path) -> tuple[np.ndarray, int]:
    """Load a PCM WAV file as float32 array with shape (frames, channels)."""
    if not audio_path.is_file():
        print(f"[Audio] ERROR: File not found: {audio_path}", file=sys.stderr, flush=True)
        sys.exit(1)

    with wave.open(str(audio_path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if sample_width == 2:
        data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sample_width == 4:
        data = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif sample_width == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sample_width * 8}-bit")

    data = data.reshape(-1, channels)
    return data, sample_rate


def match_format(data: np.ndarray, src_sr: int, dst_sr: int, dst_channels: int) -> np.ndarray:
    """Resample (linear) and adapt channel count to match target device."""
    out = data
    if out.shape[1] != dst_channels:
        if out.shape[1] == 1 and dst_channels >= 2:
            out = np.repeat(out, dst_channels, axis=1)
        elif out.shape[1] >= 2 and dst_channels == 1:
            out = np.mean(out, axis=1, keepdims=True)
        elif out.shape[1] > dst_channels:
            out = out[:, :dst_channels]
        else:
            pad = np.zeros((out.shape[0], dst_channels - out.shape[1]), dtype=np.float32)
            out = np.hstack([out, pad])

    if src_sr != dst_sr:
        src_len = out.shape[0]
        dst_len = max(1, int(round(src_len * (dst_sr / src_sr))))
        x_src = np.linspace(0.0, 1.0, src_len, endpoint=False)
        x_dst = np.linspace(0.0, 1.0, dst_len, endpoint=False)
        resampled = np.empty((dst_len, out.shape[1]), dtype=np.float32)
        for ch in range(out.shape[1]):
            resampled[:, ch] = np.interp(x_dst, x_src, out[:, ch])
        out = resampled

    return np.ascontiguousarray(out, dtype=np.float32)


def list_devices() -> None:
    print("=== OUTPUT DEVICES (send audio TO these) ===")
    for i, d in enumerate(sd.query_devices()):
        if d["max_output_channels"] > 0:
            api = sd.query_hostapis(d["hostapi"])["name"]
            tag = " [VIRTUAL]" if any(k in d["name"].lower() for k in VIRTUAL_KEYWORDS) else ""
            print(f"  {i:2d}: {d['name']} (ch={d['max_output_channels']}, sr={d['default_samplerate']:.0f}, {api}){tag}")
    print("\n=== INPUT DEVICES (apps record FROM these) ===")
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            api = sd.query_hostapis(d["hostapi"])["name"]
            tag = " [VIRTUAL]" if any(k in d["name"].lower() for k in VIRTUAL_KEYWORDS) else ""
            print(f"  {i:2d}: {d['name']} (ch={d['max_input_channels']}, sr={d['default_samplerate']:.0f}, {api}){tag}")


def find_device(query: str | None) -> tuple[int, dict]:
    devices = sd.query_devices()
    if query is not None:
        if query.isdigit():
            idx = int(query)
            if 0 <= idx < len(devices) and devices[idx]["max_output_channels"] > 0:
                return idx, devices[idx]
            raise SystemExit(f"[Audio] ERROR: Device index {idx} is not a valid output device.")
        q = query.lower()
        for i, d in enumerate(devices):
            if d["max_output_channels"] > 0 and q in d["name"].lower():
                return i, d
        raise SystemExit(f"[Audio] ERROR: No output device matching '{query}'. Run with --list-devices.")

    # Auto-detect virtual audio cable output endpoint (prefer MME/DirectSound/WASAPI).
    preferred_apis = ("Windows WASAPI", "Windows DirectSound", "MME")
    candidates = []
    for i, d in enumerate(devices):
        if d["max_output_channels"] > 0 and any(k in d["name"].lower() for k in VIRTUAL_KEYWORDS):
            api = sd.query_hostapis(d["hostapi"])["name"]
            rank = preferred_apis.index(api) if api in preferred_apis else len(preferred_apis)
            candidates.append((rank, i, d))
    if candidates:
        candidates.sort(key=lambda t: (t[0], t[1]))
        _, idx, dev = candidates[0]
        return idx, dev

    print("[VirtualMic] No active virtual audio output device found (e.g. VB-Cable 'CABLE Input' or Voicemod).", flush=True)
    print("[VirtualMic] Install VB-Cable or enable Voicemod, or pass --device <index/name>.", flush=True)
    print("[VirtualMic] Falling back to listing available output devices:", flush=True)
    list_devices()
    raise SystemExit(2)


def play_to_device(
    data: np.ndarray,
    sample_rate: int,
    device_index: int,
    volume: float,
    stop_event: threading.Event,
    in_lobby_event: threading.Event,
    blocksize: int = 1024,
) -> bool:
    """Stream float32 audio to device_index. Returns False if interrupted early."""
    samples = np.clip(data * volume, -1.0, 1.0)
    pos = 0
    total = samples.shape[0]
    channels = samples.shape[1]

    with sd.OutputStream(
        samplerate=sample_rate,
        device=device_index,
        channels=channels,
        dtype="float32",
        blocksize=blocksize,
    ) as stream:
        while pos < total and not stop_event.is_set():
            if not in_lobby_event.is_set():
                return False
            end = min(pos + blocksize, total)
            stream.write(samples[pos:end])
            pos = end
    return not stop_event.is_set() and in_lobby_event.is_set()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Play GILLA warning audio directly into a Windows virtual microphone.")
    parser.add_argument("--list-devices", action="store_true", help="List available Windows audio devices and exit.")
    parser.add_argument("--device", type=str, default=None, help="Output device index or name substring (auto-detects virtual cable if omitted).")
    parser.add_argument("--audio", type=Path, default=DEFAULT_AUDIO, help=f"WAV file to play (default: {DEFAULT_AUDIO.name}).")
    parser.add_argument("--pause", type=float, default=DEFAULT_PAUSE_SECONDS, help=f"Seconds between plays (default: {DEFAULT_PAUSE_SECONDS}).")
    parser.add_argument("--volume", type=float, default=0.85, help="Playback gain multiplier (0.0 - 2.0, default: 0.85).")
    parser.add_argument("--loops", type=int, default=0, help="Number of plays (0 = loop forever).")
    parser.add_argument("--use-adb-lobby", action="store_true", help="Only play into the virtual mic while GILLA is in a lobby on Quest (via ADB).")
    parser.add_argument("--package", type=str, default=GILLA_PACKAGE, help="Android package name for GILLA.")
    parser.add_argument("--restart-interval", type=float, default=DEFAULT_RESTART_INTERVAL_SECONDS, help="Seconds between GILLA restarts when --use-adb-lobby is enabled.")
    parser.add_argument("--keepawake-interval", type=float, default=DEFAULT_KEEPAWAKE_INTERVAL_SECONDS, help="Seconds between Quest keep-awake pings.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.list_devices:
        list_devices()
        return

    dev_idx, dev_info = find_device(args.device)
    target_sr = int(round(dev_info["default_samplerate"]))
    target_ch = min(2, int(dev_info["max_output_channels"]))
    api_name = sd.query_hostapis(dev_info["hostapi"])["name"]

    raw_data, src_sr = load_wav_float32(args.audio)
    prepared = match_format(raw_data, src_sr, target_sr, target_ch)
    duration = prepared.shape[0] / float(target_sr)

    print("=== GILLA Virtual Mic Bot ===", flush=True)
    print(f"[VirtualMic] Output device: [{dev_idx}] {dev_info['name']} ({api_name}, {target_sr} Hz, {target_ch}ch)", flush=True)
    print(f"[Audio] Loaded {args.audio.name} ({duration:.2f}s), volume={args.volume:.2f}, pause={args.pause:.0f}s.", flush=True)

    stop_event = threading.Event()
    in_lobby_event = threading.Event()
    adb_thread: threading.Thread | None = None

    if args.use_adb_lobby:
        print("[Mode] Synced with Quest ADB lobby detection (plays only when GILLA is in a lobby).", flush=True)
        adb_thread = threading.Thread(
            target=adb_worker,
            args=(
                stop_event,
                in_lobby_event,
                args.package,
                args.restart_interval,
                args.keepawake_interval,
                2.0,
            ),
            daemon=True,
        )
        adb_thread.start()
    else:
        print("[Mode] Direct virtual mic loop (ADB lobby gating off; pass --use-adb-lobby to enable).", flush=True)
        in_lobby_event.set()

    try:
        play_count = 0
        while not stop_event.is_set():
            if not in_lobby_event.is_set():
                stop_event.wait(0.5)
                continue

            play_count += 1
            print(f"[VirtualMic] Play #{play_count} started ({time.strftime('%H:%M:%S')})...", flush=True)
            finished = play_to_device(
                prepared, target_sr, dev_idx, args.volume, stop_event, in_lobby_event
            )
            if stop_event.is_set():
                break
            if not finished:
                print(f"[VirtualMic] Play #{play_count} paused (left lobby / restarting).", flush=True)
                continue

            print(f"[VirtualMic] Play #{play_count} finished ({time.strftime('%H:%M:%S')}).", flush=True)
            if args.loops > 0 and play_count >= args.loops:
                break

            print(f"[VirtualMic] Waiting {args.pause:.0f}s before next play...", flush=True)
            wait_while_in_lobby(args.pause, stop_event, in_lobby_event)
    except KeyboardInterrupt:
        print("\n[VirtualMic] Stopping...", flush=True)
        stop_event.set()
        if adb_thread is not None:
            adb_thread.join(timeout=3)
    print("[VirtualMic] Exited cleanly.", flush=True)


if __name__ == "__main__":
    main()
