# GILLA // Broadcast Console

Portable Windows desktop controller for Meta Quest 2 warning broadcasts in **GILLA** (`com.playgilla.gilla`), featuring an obsidian broadcast cockpit UI, live H.264 Quest screen mirroring, auto lobby detection/hopping, never-sleep enforcement, and automatic lobby clip recording.

## Download

Grab **`GILLA_Bot_UI.exe`** from the **Releases** page — it is fully portable and bundles:
- Desktop UI (`pywebview` + HTML/CSS/Canvas cockpit)
- Warning audio (`gilla_warning_bot_v2.wav`)
- Android Platform Tools (`adb.exe` + DLLs)
- `ffmpeg` (live H.264 decoding & `.mp4` muxing)
- `scrcpy 5.1` (Quest internal VR audio capture)

*(No Python, `adb`, `ffmpeg`, or `scrcpy` installation required on the target PC.)*

## Features

- **Auto-Launch & Focus Guard:** Verifies `com.playgilla.gilla` is open and focused before every lobby check.
- **Live Lobby Detection:** Detects Photon UDP sockets and active Quest mic state before playing audio.
- **Configurable Lobby Stay & Auto-Hop:** Adjust stay duration (`30s`–`15m`), manual **Hop Lobby**, **Leave Game**, **Connect VR**, and **Audio Only** modes.
- **Live Quest Mirror:** Smooth hardware H.264 stream (`Left Eye` / `Stereo`, `Live` / `Paused`).
- **Auto Lobby Recording:** Captures Quest video + **internal VR response audio** (zero PC alert audio) and saves `.mp4` clips to `%USERPROFILE%\Downloads\gilla_recordings\`.
- **Never-Sleep & Battery Monitor:** Applies Horizon OS stay-awake settings, sends periodic `prox_close` wake pings, and refreshes Quest battery every 60 seconds.

## Source Code

All application source code, UI files, icons, and warning audio are located inside the [`Source code/`](./Source%20code) folder.

## Usage

1. Download **`GILLA_Bot_UI.exe`** from **Releases**.
2. Connect your Quest 2 via USB (or Wireless ADB `<ip>:5555`) and accept **Allow USB debugging?**.
3. Double-click **`GILLA_Bot_UI.exe`** and click **Start Broadcast**.
