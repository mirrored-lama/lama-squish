# AV1 Batch Encoder (PySide6 + win7qt)

A cross-platform (Windows, Linux, macOS) desktop utility for batch AV1 video compression powered by `ab-av1`, SVT-AV1, and `ffprobe`, with optional Windows 7 Aero styling via `win7qt`.

## Features
- **Three Encoding Modes:**
  - **VMAF Auto-Descending:** Starts at your Upper VMAF target (e.g. 95) and steps down to Min VMAF (e.g. 88) until the minimum size reduction requirement is met.
  - **Target Size Mode:** Single-pass search for the best quality CRF that achieves your target file size reduction.
  - **Manual CRF Mode:** Runs a fast `sample-encode` size/VMAF prediction before committing to a full encode.
- **On-the-Fly Video Pipeline:** Aspect-ratio-preserving downscaling (portrait & landscape aware), automatic HDR-to-SDR tonemapping (`zscale` + `tonemap=hable`), and true packet-delta VFR detection with CFR forcing.
- **Universal Format Support:** Scans 33+ video extensions (`.mp4`, `.m4v`, `.mkv`, `.mov`, `.avi`, `.ts`, etc.), ignores embedded cover art via `-select_streams V:0`, and muxes non-standard containers cleanly to `.mkv`.
- **Caches & Resume:** Persists ffprobe metadata (`.probe_cache.json`) and known failures (`.failed_cache.json`), verifies incomplete outputs, copies failed originals to `failed_videos` (preserving folder structure), and retains original Windows `Date Created` & `Date Modified` timestamps.
- **Live Monitoring & Safe Stop:** Concurrent worker slots with per-slot progress bars, live FPS & `HH:MM:SS` ETA, resizable panes, a collapsible Live Command Terminal (Debug), dynamic mid-run folder watching, and instant process-tree cancellation.

## Dependencies
- Python 3.10+
- `PySide6`
- `win7qt` (`git+https://github.com/mirrored-lama/win7qt.git`, installed via `pip install -r requirements.txt`) for **experimental** Windows 7 Aero Light styling; automatically falls back to the more reliable Dark/default PySide6 theme if not installed, with a top-right corner toggle button
- Optional: `pywinpty` (installed automatically on Windows via `pip install -r requirements.txt`) for live sub-second ConPTY progress bars; Linux/macOS use Python's built-in `pty` automatically
- `ab-av1` (bundled in `bin/ab-av1.exe` on Windows) and `ffmpeg` / `ffprobe` (installed by user)

### Placing External Tools (`bin/`)
`ab-av1.exe` is bundled inside the `bin/` folder in this repository (the app also checks `tools/`, `essential/`, the project root, and system `PATH`). Users only need to install `FFmpeg` (`ffmpeg` and `ffprobe` with `libvmaf` and `SVT-AV1`) onto their system `PATH` (for example via `winget install Gyan.FFmpeg` on Windows) or place `ffmpeg.exe` and `ffprobe.exe` inside `bin/`.

## How to Run

1. Create a virtual environment:

   ```bash
   python -m venv .venv
   ```

2. Activate the virtual environment:

   - Windows (PowerShell):

     ```powershell
     .venv\Scripts\Activate.ps1
     ```

   - Windows (Command Prompt):

     ```bat
     .venv\Scripts\activate.bat
     ```

   - Linux / macOS:

     ```bash
     source .venv/bin/activate
     ```

3. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

4. Launch the application:

   ```bash
   python main.py
   ```