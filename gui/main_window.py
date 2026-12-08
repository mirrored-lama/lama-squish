"""Main Win7Window assembling Settings, Progress & Log, and Results tabs."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QHBoxLayout, QPushButton, QTabWidget, QVBoxLayout

from gui import ui_kit

from core.caches import clear_ab_av1_internal_cache
from core.config import ProfileManager
from core.engine import BatchEngine, FAILED_FOLDER_NAME, OUTPUT_FOLDER_NAME
from core.media import find_tools, format_bytes, format_duration
from core.models import BatchSummary, EncodeSettings, ScanSummary
from gui.progress_tab import ProgressTab
from gui.results_tab import ResultsTab
from gui.settings_tab import SettingsTab


def _get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _play_finish_sound() -> None:
    if sys.platform == "win32":
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            return
        except Exception:
            pass
    QApplication.beep()


class MainWindow(ui_kit.BaseWindow):
    """Desktop shell for the Batch AV1 Encoder (Win7 Aero via win7qt if installed)."""

    def __init__(self) -> None:
        super().__init__(
            title="AV1 Batch Encoder (ab-av1)",
            brand="AV1 Batch Encoder",
            size=(860, 680),
            resizable=True,
            scrollable=False,
            aero_glass=True,
        )
        self.setMinimumSize(740, 540)

        self.app_dir = _get_app_dir()
        self.pm = ProfileManager(self.app_dir)
        self.ab_av1_exe, self.ffprobe_exe, self.missing_tools = find_tools(self.app_dir)

        self._engine: Optional[BatchEngine] = None
        self._thread: Optional[QThread] = None
        self._worker = None
        self._running = False
        self._active_settings: Optional[EncodeSettings] = None

        self._build_menus()
        self._build_ui()
        self._update_status_idle()
        if ui_kit.HAS_WIN7QT:
            QTimer.singleShot(0, self._show_win7_experimental_notice)

    def _build_menus(self) -> None:
        self.add_menu(
            "File",
            [
                ("Select Root Folder...", self._menu_browse),
                None,
                ("Open Output Folder", self._menu_open_out),
                ("Open Failed Folder", self._menu_open_failed),
                ("Open CSV Log", self._menu_open_csv),
                None,
                ("Exit", self.close),
            ],
        )
        self.add_menu(
            "Run",
            [
                ("Start Encoding", self.start_batch),
                ("Stop Encoding", self.stop_batch),
                None,
                ("Clear ab-av1 Internal Cache Now", self._clear_cache_now),
            ],
        )
        self.add_menu("Help", [("About", self._show_about)])

    def _build_ui(self) -> None:
        root_layout = QVBoxLayout(self.body)
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.setSpacing(8)

        self.tabs = QTabWidget()
        self.settings_tab = SettingsTab(self.pm)
        self.progress_tab = ProgressTab()
        self.results_tab = ResultsTab()

        self.tabs.addTab(self.settings_tab, "Settings")
        self.tabs.addTab(self.progress_tab, "Progress && Log")
        self.tabs.addTab(self.results_tab, "Results")

        # Top-right theme toggle button (Win7 Light via win7qt vs. Dark default PySide6)
        self.btn_theme = QPushButton()
        self._refresh_theme_button()
        self.btn_theme.clicked.connect(self._toggle_theme)
        self.tabs.setCornerWidget(self.btn_theme, Qt.TopRightCorner)

        root_layout.addWidget(self.tabs, 1)

        # Persistent bottom action bar
        action_row = QHBoxLayout()
        action_row.addStretch(1)
        self.btn_start = QPushButton("Start Encoding")
        self.btn_start.setMinimumWidth(140)
        self.btn_start.setToolTip("Scan the root folder and begin encoding queued videos with the current settings.")
        self.btn_stop = QPushButton("Stop")
        self.btn_stop.setMinimumWidth(100)
        self.btn_stop.setToolTip("Stop the batch immediately, terminate active ab-av1/ffmpeg child processes, and save caches.")
        self.btn_stop.setEnabled(False)
        action_row.addWidget(self.btn_start)
        action_row.addWidget(self.btn_stop)
        root_layout.addLayout(action_row)

        self.btn_start.clicked.connect(self.start_batch)
        self.btn_stop.clicked.connect(self.stop_batch)
        self.settings_tab.root_folder_changed.connect(self._on_root_folder_changed)

        # Seed default paths on Results tab
        root = self.settings_tab.get_root_folder()
        self._sync_result_paths(root, self.settings_tab.get_settings())

    def _update_status_idle(self) -> None:
        if self.missing_tools:
            self.set_status("Missing tools: " + "; ".join(self.missing_tools))
        else:
            mode_tag = " | Win7 Light (Experimental)" if ui_kit.HAS_WIN7QT else ""
            self.set_status(f"Ready | Profile: {self.settings_tab.get_active_profile_name()}{mode_tag}")

    def _set_running_state(self, running: bool) -> None:
        self._running = running
        self.btn_start.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self.settings_tab.set_locked(running)

    # ------------------------------------------------------------
    # Batch Lifecycle: Phase 1 (Scan) -> Confirm -> Phase 2 (Encode)
    # ------------------------------------------------------------
    def start_batch(self) -> None:
        if self._running:
            return

        # Re-check tools in case user dropped ab-av1.exe next to the app
        self.ab_av1_exe, self.ffprobe_exe, self.missing_tools = find_tools(self.app_dir)
        if self.missing_tools or not self.ab_av1_exe or not self.ffprobe_exe:
            ui_kit.error(
                self,
                "Missing Required Tools",
                "Cannot start encoding because required tool(s) are missing:\n\n- "
                + "\n- ".join(self.missing_tools),
            )
            return

        base_dir = self.settings_tab.get_root_folder()
        if not base_dir.exists() or not base_dir.is_dir():
            ui_kit.error(self, "Invalid Root Folder", f"Folder does not exist:\n{base_dir}")
            return

        settings = self.settings_tab.get_settings()
        if not settings.manual_crf_mode and not settings.target_size_mode:
            if settings.base_vmaf < settings.min_vmaf:
                ui_kit.warning(
                    self,
                    "Invalid VMAF Range",
                    "Starting VMAF Target (Upper) must be greater than or equal to Minimum Fallback VMAF (Lower).",
                )
                return

        self.pm.set_last_root(base_dir)
        self.pm.set_active_profile_name(self.settings_tab.get_active_profile_name())
        self._active_settings = settings

        self._set_running_state(True)
        self.progress_tab.reset_for_run(settings.max_concurrent_jobs)
        self._sync_result_paths(base_dir, settings)
        self.tabs.setCurrentWidget(self.progress_tab)
        self.set_status("Phase 1: Scanning videos...")

        self._engine = BatchEngine(self.ab_av1_exe, self.ffprobe_exe)
        self._start_scan_thread(base_dir, settings)

    def _start_scan_thread(self, base_dir: Path, settings: EncodeSettings) -> None:
        from gui.worker import ScanWorker

        thread = QThread(self)
        worker = ScanWorker(self._engine, base_dir, settings)
        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.log_line.connect(self._on_log)
        worker.job_finished.connect(self.results_tab.add_result)
        worker.scan_complete.connect(self._on_scan_complete)
        worker.failed.connect(self._on_worker_error)

        worker.scan_complete.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)

        self._thread = thread
        self._worker = worker
        thread.start()

    def _on_scan_complete(self, scan_summary: ScanSummary) -> None:
        self._thread = None
        self._worker = None
        settings = self._active_settings

        if not settings or not self._engine or self._engine.stop_event.is_set():
            self._finish_idle("Scan cancelled.")
            return

        if not scan_summary.jobs:
            summary = self._engine._build_summary(scan_summary.initial_results, 0.0, scan_summary.log_file)
            self.results_tab.show_summary(summary)
            self._finish_idle("No new videos to encode.")
            ui_kit.info(
                self,
                "Nothing to Encode",
                f"Scanned {scan_summary.total_scanned} video(s). All were already complete or skipped.",
            )
            return

        if scan_summary.disk_space_warning and scan_summary.free_bytes is not None:
            proceed = ui_kit.confirm(
                self,
                "Low Disk Space Warning",
                f"Free space ({format_bytes(scan_summary.free_bytes)}) is below the conservative worst-case "
                f"estimate ({format_bytes(scan_summary.required_bytes)}).\n\n"
                "Actual AV1 output is usually much smaller than source. Continue anyway?",
            )
            if not proceed:
                self._on_log("Aborted by user due to low disk space warning.", "warn")
                self._finish_idle("Aborted (disk space).")
                return

        self.progress_tab.set_total_files(len(scan_summary.jobs))
        self.set_status(f"Phase 2: Encoding {len(scan_summary.jobs)} video(s)...")
        self._start_encode_thread(scan_summary, settings)

    def _start_encode_thread(self, scan_summary: ScanSummary, settings: EncodeSettings) -> None:
        from gui.worker import EncodeWorker

        thread = QThread(self)
        worker = EncodeWorker(self._engine, scan_summary, settings)
        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.log_line.connect(self._on_log)
        worker.slot_status.connect(self.progress_tab.update_slot)
        worker.debug_output.connect(self.progress_tab.append_debug)
        worker.job_finished.connect(self.results_tab.add_result)
        worker.progress.connect(self._on_progress)
        worker.batch_finished.connect(self._on_batch_finished)
        worker.failed.connect(self._on_worker_error)

        worker.batch_finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)

        self._thread = thread
        self._worker = worker
        thread.start()

    def stop_batch(self) -> None:
        if self._engine and self._running:
            self.btn_stop.setEnabled(False)
            self.set_status("Stopping active jobs...")
            self._engine.stop()

    def _on_log(self, msg: str, _level: str) -> None:
        self.progress_tab.append_log(msg)

    def _on_progress(self, pct: float, done: int, total: int, eta: str, elapsed: float) -> None:
        self.progress_tab.update_progress(pct, done, total, eta, elapsed)
        self.set_status(f"Encoding: {done}/{total} ({pct}%) | ETA: {eta}")

    def _on_batch_finished(self, summary: BatchSummary) -> None:
        self._thread = None
        self._worker = None
        self.results_tab.show_summary(summary)
        self.tabs.setCurrentWidget(self.results_tab)

        status_msg = (
            f"Stopped | Succeeded: {summary.succeeded}, Failed: {summary.failed}, Cancelled: {summary.cancelled}"
            if summary.was_cancelled
            else f"Finished | Succeeded: {summary.succeeded}, Failed: {summary.failed}, Saved: {format_bytes(summary.total_saved_bytes)} ({summary.total_saved_pct}%)"
        )
        self._finish_idle(status_msg)

        if self._active_settings and self._active_settings.enable_notification and not summary.was_cancelled:
            _play_finish_sound()
            body = (
                f"Succeeded: {summary.succeeded}\n"
                f"Skipped: {summary.skipped}\n"
                f"Failed: {summary.failed} | Timed out: {summary.timed_out}\n"
                f"Wall time: {format_duration(summary.total_wall_sec)}\n"
                f"Data saved: {format_bytes(summary.total_saved_bytes)} ({summary.total_saved_pct}%)"
            )
            if (summary.failed + summary.timed_out) > 0:
                ui_kit.warning(self, "Batch Finished with Failures", body)
            else:
                ui_kit.info(self, "Batch Finished", body)

    def _on_worker_error(self, error_msg: str) -> None:
        self._thread = None
        self._worker = None
        self._on_log(f"[ERROR] Unexpected worker error: {error_msg}", "err")
        self._finish_idle("Error occurred.")
        ui_kit.error(self, "Encoding Error", error_msg)

    def _finish_idle(self, status_text: str) -> None:
        self.progress_tab.stop_timer()
        self._set_running_state(False)
        self.set_status(status_text)

    # ------------------------------------------------------------
    # Menu Actions & Clean Close
    # ------------------------------------------------------------
    def _sync_result_paths(self, root: Path, settings: EncodeSettings) -> None:
        failed_name = (
            f"{FAILED_FOLDER_NAME}_crf_{settings.manual_crf_value}"
            if settings.manual_crf_mode
            else FAILED_FOLDER_NAME
        )
        self.results_tab.reset(
            root / OUTPUT_FOLDER_NAME,
            root / failed_name,
            root / "master_encode_log.csv",
        )

    def _on_root_folder_changed(self, folder_str: str) -> None:
        if not self._running:
            self._sync_result_paths(Path(folder_str), self.settings_tab.get_settings())
            self.set_status(f"Root folder set to: {folder_str}")

    def _menu_browse(self) -> None:
        if not self._running:
            self.tabs.setCurrentWidget(self.settings_tab)
            self.settings_tab.browse_root_folder()

    def _menu_open_out(self) -> None:
        self.results_tab.open_output_folder()

    def _menu_open_failed(self) -> None:
        self.results_tab.open_failed_folder()

    def _menu_open_csv(self) -> None:
        self.results_tab.open_csv_log()

    def _refresh_theme_button(self) -> None:
        if not ui_kit.WIN7QT_INSTALLED:
            self.btn_theme.setText("Theme: Dark")
            self.btn_theme.setEnabled(False)
            self.btn_theme.setToolTip(
                "Using default PySide6 (Dark). Install the win7qt package to enable Windows 7 Light mode."
            )
            return

        saved = ui_kit.get_saved_theme()
        pending = saved != ui_kit.ACTIVE_THEME
        if ui_kit.HAS_WIN7QT:
            self.btn_theme.setText("Theme: Win7 Light*" if pending else "Theme: Win7 Light")
            self.btn_theme.setToolTip(
                "Active: Windows 7 Aero (Light). Click to switch to Dark mode (default PySide6). Requires restart."
            )
        else:
            self.btn_theme.setText("Theme: Dark*" if pending else "Theme: Dark")
            self.btn_theme.setToolTip(
                "Active: Dark mode (default PySide6). Click to switch to Windows 7 Aero (Light). Requires restart."
            )

    def _toggle_theme(self) -> None:
        if not ui_kit.WIN7QT_INSTALLED:
            return

        next_theme = "dark" if ui_kit.get_saved_theme() == "win7" else "win7"
        ui_kit.set_saved_theme(next_theme)
        self._refresh_theme_button()

        label = "Windows 7 Light (win7qt)" if next_theme == "win7" else "Dark (default PySide6)"
        if next_theme == ui_kit.ACTIVE_THEME:
            self.set_status(f"Theme kept as {label}.")
            return

        if self._running:
            self.set_status(f"Theme set to {label} (will apply after restart).")
            ui_kit.info(
                self,
                "Theme Saved",
                f"Theme preference set to {label}.\n\n"
                "Because encoding is currently running, the new theme will take effect the next time you restart the app.",
            )
            return

        if ui_kit.confirm(
            self,
            "Restart to Apply Theme",
            f"Theme preference saved as {label}.\n\n"
            "Restart now to apply the new theme? (Choose No to keep working and apply on next launch.)",
        ):
            cmd = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable] + sys.argv
            try:
                subprocess.Popen(cmd)
            except OSError as exc:
                ui_kit.error(self, "Restart Failed", f"Could not relaunch automatically: {exc}\nPlease restart manually.")
                return
            self.close()
        else:
            self.set_status(f"Theme set to {label} (restart to apply).")

    def _clear_cache_now(self) -> None:
        if self._running:
            ui_kit.warning(self, "Busy", "Stop encoding before clearing the ab-av1 cache.")
            return
        root = self.settings_tab.get_root_folder()
        count = clear_ab_av1_internal_cache(root / ".ab-av1_temp")
        ui_kit.info(self, "Cache Cleared", f"Cleared {count} ab-av1 cache location(s).")

    def _show_win7_experimental_notice(self) -> None:
        ui_kit.info(
            self,
            "Experimental Win7 Light UI",
            "You are running the Windows 7 Light UI (win7qt).\n\n"
            "This UI is experimental and may occasionally have visual or layout bugs. "
            "The Dark theme (default PySide6) is more reliable (though not completely bug-free).\n\n"
            "You can switch themes anytime using the 'Theme' button in the top-right corner.",
        )

    def _show_about(self) -> None:
        if ui_kit.HAS_WIN7QT:
            theme_note = "win7qt (Windows 7 Aero Light)"
        elif ui_kit.WIN7QT_INSTALLED:
            theme_note = "Dark (default PySide6; win7qt available)"
        else:
            theme_note = "Dark (default PySide6; win7qt not installed)"
        ui_kit.info(
            self,
            "About AV1 Batch Encoder",
            "Batch AV1 Encoder powered by ab-av1, SVT-AV1, and ffprobe.\n"
            f"UI Theme: {theme_note}\n\n"
            "Supports VMAF auto-descending search, Target Size mode, Manual CRF prediction,\n"
            "on-the-fly downscaling, HDR tonemapping, VFR-to-CFR fixing, and timestamp preservation.",
        )

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._running:
            if not ui_kit.confirm(
                self,
                "Encoding in Progress",
                "Encoding is currently running. Stop all active jobs and exit?",
            ):
                event.ignore()
                return
            self.stop_batch()
            if self._thread and self._thread.isRunning():
                self._thread.quit()
                self._thread.wait(3000)
        event.accept()