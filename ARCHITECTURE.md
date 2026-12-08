# Architecture Overview

The application is strictly separated into a thin bootstrap entry point, a Qt-free `core/` business logic layer, and a PySide6 presentation layer in `gui/` with optional `win7qt` Windows 7 Aero styling.

## Module Map

```text
main.py               # Thin entry point calling ui_kit.run_app(MainWindow)
bin/                  # Bundled ab-av1.exe (tracked in Git); optional local drop-in folder for ffmpeg/ffprobe
core/
  __init__.py         # Package marker
  models.py           # Dataclasses: EncodeSettings, VideoMetadata, VideoJob, JobResult, ScanSummary, BatchSummary
  config.py           # ProfileManager (.profiles/*.json, .active_profile.txt, .last_root.txt)
  caches.py           # ProbeCache (.probe_cache.json), FailedCache (.failed_cache.json), ab-av1 cache wiper
  media.py            # Tool discovery (bin/tools/essential/root/PATH), recursive scanner, ffprobe V:0 probe,
                      #   packet-delta VFR detector, vfilter builder, Win32 timestamp copier, disk space check
  runner.py           # ProcessTracker (PID tree kill), dual-stream ab-av1 runner, single-video workflow
  engine.py           # BatchEngine: Phase 1 scan, Phase 2 ThreadPoolExecutor slot pool, work-volume ETA,
                      #   dynamic folder watcher, failed-file copy/cleanup, CSV logger
gui/
  __init__.py         # Package marker
  ui_kit.py           # Optional win7qt adapter + .ui_theme.txt persistence (Win7 Light vs. Dark PySide6)
  widgets.py          # NoWheelSpinBox and NumericTableWidgetItem
  worker.py           # QThread workers (ScanWorker, EncodeWorker) bridging EngineCallbacks to Qt signals
  settings_tab.py     # Profile bar, root folder picker, encoding modes, quality/performance/behavior controls + tooltips
  progress_tab.py     # Overall QProgressBar, ETA stats, resizable QSplitter with Slot/File/Stage/Progress/FPS/ETA table, batch log, and collapsible CLI debug terminal
  results_tab.py      # Numerically sortable QTableWidget, batch summary stats, Explorer/CSV openers
  main_window.py      # BaseWindow shell, menus, status bar, top-right theme toggle, Win7 experimental notice, disk-space confirmation, graceful close handling
```

## Data & Event Flow

1. **Startup & Toolkit Selection:** `main.py` invokes `ui_kit.run_app(MainWindow)`. `gui/ui_kit.py` checks whether `win7qt` is installed and reads `.ui_theme.txt` (`win7` or `dark`). When `win7qt` is installed and selected, `MainWindow` inherits `win7qt.Win7Window` (Light/Aero); otherwise it uses the plain `QMainWindow` (Dark/default PySide6) fallback. A top-right corner button in `MainWindow` toggles `.ui_theme.txt` and offers an optional immediate restart (or defers until next launch if encoding is active).
2. **Profile & Configuration Management:** `SettingsTab` loads and saves named profiles via `ProfileManager` (automatically reading legacy PowerShell PascalCase JSON keys). Edits in the UI are never auto-saved on run—only explicit **Save** or **Save As...** writes to `.profiles/*.json`.
3. **Tool Discovery:** `core/media.py` searches `bin/`, `tools/`, `essential/`, the application root, and system `PATH` for `ab-av1` and `ffprobe`. `core/runner.py` prepends `ab-av1`'s parent folder to subprocess `PATH` so `ab-av1.exe` locates a bundled `ffmpeg.exe` automatically.
4. **Phase 1 (Scan):** Clicking **Start Encoding** launches `ScanWorker` on a `QThread`, running `BatchEngine.scan()`.
   - Prunes hidden `.` folders and top-level `compressed_out` / `failed_videos*` subfolders via `os.walk` (allowing the user to target `failed_videos` directly as the root folder).
   - Probes uncached files with `ffprobe -select_streams V:0` (ignoring embedded cover art) and packet timestamp sampling for VFR detection.
   - Emits already-complete (`SKIPPED`) and previously failed (`KNOWN_FAILURE`) rows immediately to `ResultsTab`.
   - Returns `ScanSummary` to `MainWindow`, which prompts via `ui_kit.confirm()` if free disk space is below the conservative worst-case estimate.
5. **Phase 2 (Encode):** `EncodeWorker` runs `BatchEngine.run()` on a `QThread` using a `ThreadPoolExecutor` of `max_concurrent_jobs` slots.
   - `core/runner.py` runs `ab-av1` in one of three modes: **VMAF Auto-Descending**, **Target Size**, or **Manual CRF** (pre-encode `sample-encode` prediction + full encode).
   - `core/runner.py` spawns `ab-av1` inside a hidden PTY (`160x24`) for sub-second live progress, FPS, and ETA: using Python stdlib `pty` on Linux/macOS, optional `pywinpty` ConPTY on Windows, or concurrent `stdout`/`stderr` pipes as fallback. Full CLI commands and output stream to the collapsible debug terminal via `on_debug_output`.
   - Successful outputs undergo post-encode size validation, receive original `Date Created` and `Date Modified` timestamps (via `os.utime` + Win32 `SetFileTime`), clear any stale copy in `failed_videos`, and append a row to `master_encode_log.csv`.
   - Failed outputs (`SEARCH_FAILED`, `SIZE_LIMIT_EXCEEDED`, `TIMEOUT`, `FAILED`) are recorded in `FailedCache` and copied to `failed_videos` (or `failed_videos_crf_<N>` in Manual Mode) with folder structure intact.
6. **Cancellation & Cleanup:** Clicking **Stop** or closing the window sets `BatchEngine.stop_event` and calls `ProcessTracker.kill_all()`, which terminates only the exact child PID trees spawned by this app (`taskkill /PID <pid> /T /F` on Windows, `os.killpg(..., SIGKILL)` on Linux/macOS). Both `ProbeCache` and `FailedCache` are always persisted in `finally`.

## Key Design Decisions

- **Zero Qt in `core/`:** `core/` depends only on the Python standard library and plain callback hooks (`EngineCallbacks`), keeping business logic decoupled and testable from CLI or unit tests.
- **Optional `win7qt` via Single Adapter:** All `win7qt` imports live exclusively in `gui/ui_kit.py`. Standard PySide6 widgets remain unstyled (no `setStyleSheet`) so `win7qt` renders authentic Windows 7 Aero controls whenever installed.
- **Cover-Art-Safe Probing:** Using `-select_streams V:0` (capital `V`) and `|` CSV delimiters prevents embedded poster images in `.m4v`/`.mp4` files from breaking metadata or VFR detection.
- **Unbiased ETA Calculation:** Work-volume ETA (`(width * height * duration) * sqrt(bitrate_mbps)`) accumulates speed strictly from `SUCCESS` jobs so fast-failing jobs never skew remaining-time estimates.
- **Binary & Git Hygiene:** `ab-av1.exe` (~3 MB, MIT license) is tracked in `bin/`, while large `ffmpeg.exe` / `ffprobe.exe` binaries remain excluded via `.gitignore` for users to install on system `PATH` or drop into `bin/`.