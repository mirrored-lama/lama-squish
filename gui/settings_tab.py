"""Settings tab: profile management, folder picker, and encoding configuration."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from core.config import ProfileManager
from core.models import EncodeSettings
from gui import ui_kit
from gui.widgets import NoWheelSpinBox


def _ask_profile_name(parent: QWidget, title: str, prompt: str, default: str = "") -> Optional[str]:
    """Safely unwraps ui_kit.ask_text regardless of tuple vs string return."""
    res = ui_kit.ask_text(parent, title, prompt, default)
    if isinstance(res, tuple):
        text, ok = res[0], res[1]
        return text.strip() if ok and text and text.strip() else None
    if isinstance(res, str) and res.strip():
        return res.strip()
    return None


class SettingsTab(QWidget):
    """Scrollable settings view with explicit profile Save/Save As/Rename/Delete."""

    root_folder_changed = Signal(str)

    def __init__(self, profile_manager: ProfileManager, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pm = profile_manager
        self._loading_profile = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(8)

        # --- Top Profile Management Bar ---
        profile_box = QGroupBox("Profile")
        profile_layout = QHBoxLayout(profile_box)

        self.combo_profile = QComboBox()
        self.combo_profile.setMinimumWidth(180)
        self.combo_profile.setToolTip("Switch between saved setting profiles. Changes are NOT auto-saved until you click Save.")
        profile_layout.addWidget(self.combo_profile, 1)

        self.btn_save = QPushButton("Save")
        self.btn_save.setToolTip("Overwrite the currently selected profile with your current settings.")
        self.btn_save_as = QPushButton("Save As...")
        self.btn_save_as.setToolTip("Save current settings under a new profile name.")
        self.btn_rename = QPushButton("Rename")
        self.btn_rename.setToolTip("Rename the currently selected profile.")
        self.btn_delete = QPushButton("Delete")
        self.btn_delete.setToolTip("Delete the currently selected profile (at least one profile must remain).")
        for btn in (self.btn_save, self.btn_save_as, self.btn_rename, self.btn_delete):
            profile_layout.addWidget(btn)

        outer.addWidget(profile_box)

        # --- Scroll Area for Setting Groups ---
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setSpacing(10)

        # 1. Root Folder
        folder_box = QGroupBox("Root Folder")
        folder_row = QHBoxLayout(folder_box)
        self.edit_root = QLineEdit()
        self.edit_root.setReadOnly(True)
        self.edit_root.setToolTip("Target folder scanned recursively for videos. Output (compressed_out), logs, and caches are stored here.")
        self.btn_browse = QPushButton("Browse...")
        self.btn_browse.setToolTip("Choose the root folder containing videos to compress.")
        folder_row.addWidget(self.edit_root, 1)
        folder_row.addWidget(self.btn_browse)
        content_layout.addWidget(folder_box)

        # 2. Encoding Mode
        mode_box = QGroupBox("Encoding Mode")
        mode_layout = QVBoxLayout(mode_box)
        self.rad_vmaf = QRadioButton("VMAF Auto-Descending (start at Upper VMAF, step down to Min VMAF if size fails)")
        self.rad_vmaf.setToolTip(
            "Quality: Best consistency (guarantees visual quality per video).\n"
            "Time: Medium/Slow (runs CRF sample searches before encoding).\n"
            "Size: Automatically steps quality down if a video cannot meet Min Size Reduction."
        )
        self.rad_target_size = QRadioButton("Target Size Mode (find best quality CRF for exact Min Size Reduction)")
        self.rad_target_size.setToolTip(
            "Quality: Maximizes quality within your exact file size budget.\n"
            "Time: Faster than multi-step VMAF (single binary search pass).\n"
            "Size: Strictly targets your Minimum Size Reduction %."
        )
        self.rad_manual_crf = QRadioButton("Manual CRF Mode (fast sample prediction + strict CRF encode)")
        self.rad_manual_crf.setToolTip(
            "Quality: Fixed CRF (varies by video complexity; ideal for failed/stubborn files).\n"
            "Time: Fastest (runs one quick sample-encode size check, then encodes).\n"
            "Size: Aborts early if predicted size exceeds your Min Size Reduction limit."
        )
        mode_layout.addWidget(self.rad_vmaf)
        mode_layout.addWidget(self.rad_target_size)
        mode_layout.addWidget(self.rad_manual_crf)
        content_layout.addWidget(mode_box)

        # 3. Quality & CRF Search
        qual_box = QGroupBox("Quality && CRF Search")
        qual_form = QFormLayout(qual_box)

        self.spin_preset = self._make_spin(
            0, 13, 6,
            "SVT-AV1 speed/efficiency preset (0-13).\n"
            "Time: Lower = much slower (Preset 4 is ~2-3x slower than Preset 6).\n"
            "Size: Lower = smaller files at identical visual quality.\n"
            "Recommended: 6 (best balance of speed and compression)."
        )
        self.spin_max_res = self._make_spin(
            0, 4320, 720,
            "Maximum short-edge resolution (height for landscape, width for portrait). 0 = keep original.\n"
            "Time: Downscaling 4K->1080p cuts time ~70%; 1080p->720p cuts another ~50%.\n"
            "Quality/Size: Huge space savings on phone footage; never upscales smaller videos."
        )
        self.spin_base_vmaf = self._make_spin(
            50, 100, 95,
            "Starting visual quality target (0-100).\n"
            "Quality: 93-95 = visually transparent; 92-93 = ideal for phone videos; <90 = visible artifacts.\n"
            "Size: Above 95 balloons file size with no visible benefit."
        )
        self.spin_min_vmaf = self._make_spin(
            50, 100, 88,
            "Lowest acceptable VMAF score when stepping down to meet your size limit.\n"
            "Quality: Lower values allow harder videos to succeed at slightly softer quality.\n"
            "Time: Wider gap (Base - Min) means more search attempts on stubborn files."
        )
        self.spin_vmaf_step = self._make_spin(
            1, 10, 1,
            "Amount to reduce VMAF target on each failed size-limit step.\n"
            "Time: Step 2 reaches a valid CRF faster than Step 1.\n"
            "Quality: Step 1 gives the most precise quality match."
        )
        self.spin_min_reduction = self._make_spin(
            0, 99, 5,
            "Minimum file size reduction required (%). 0 = allow up to 100% of original size.\n"
            "Size: Set to 5-10% to avoid wasting encode time for tiny 1% savings.\n"
            "Behavior: Videos that cannot shrink by this % step down VMAF or fail."
        )
        self.spin_manual_crf = self._make_spin(
            0, 63, 30,
            "Constant Rate Factor used in Manual CRF Mode (0 = lossless, 63 = worst).\n"
            "Quality/Size: Lower CRF = sharper image & larger file; 28-32 is typical for 720p/1080p.\n"
            "Time: Minimal impact (~5-10%)."
        )
        self.spin_subsample = self._make_spin(
            1, 30, 6,
            "VMAF frame skip (n_subsample): analyzes 1 out of every N frames during search.\n"
            "Time: 6 makes VMAF math ~6x faster than 1.\n"
            "Quality: 4-6 is ~99.9% as accurate as 1; >15 can miss brief motion artifacts."
        )
        self.spin_vmaf_fps = self._make_spin(
            0, 240, 0,
            "Override framerate used only during VMAF analysis (0 = native fps).\n"
            "Time: Lower fps speeds up VMAF math on 60/120fps slow-mo sources.\n"
            "Quality: Leave at 0 for normal 24/30fps videos."
        )

        self._add_form_row(qual_form, "SVT-AV1 Preset (0-13):", self.spin_preset)
        self._add_form_row(qual_form, "Max Resolution Limit (0 = original):", self.spin_max_res)
        self._add_form_row(qual_form, "Starting VMAF Target (Upper):", self.spin_base_vmaf)
        self._add_form_row(qual_form, "Minimum Fallback VMAF (Lower):", self.spin_min_vmaf)
        self._add_form_row(qual_form, "VMAF Step:", self.spin_vmaf_step)
        self._add_form_row(qual_form, "Minimum Size Reduction (%):", self.spin_min_reduction)
        self._add_form_row(qual_form, "Manual CRF Value (0-63):", self.spin_manual_crf)
        self._add_form_row(qual_form, "VMAF Frame Skip (n_subsample):", self.spin_subsample)
        self._add_form_row(qual_form, "VMAF Analysis FPS (0 = native):", self.spin_vmaf_fps)
        content_layout.addWidget(qual_box)

        # 4. Performance & Concurrency
        perf_box = QGroupBox("Performance && Concurrency")
        perf_form = QFormLayout(perf_box)

        self.spin_jobs = self._make_spin(
            1, 8, 1,
            "Number of videos encoded simultaneously.\n"
            "Time: 1 is safest for long/4K videos; 2 can speed up 720p batches if CPU sits near 50%.\n"
            "RAM: Each concurrent SVT-AV1 job adds several GB of RAM usage."
        )
        self.spin_threads = self._make_spin(
            0, 64, 0,
            "Logical CPU threads (lp) allocated per job. 0 = auto-use all CPU threads.\n"
            "Time: Use 0 for 1 concurrent job; divide your CPU threads evenly if running 2+ jobs."
        )
        self.spin_sample_dur = self._make_spin(
            0, 300, 0,
            "Duration (seconds) of test samples used during CRF/size search. 0 = Auto.\n"
            "Auto Mode: Uses 8% of video length (min 4s, max 60s).\n"
            "Time vs Accuracy: Shorter samples search faster; longer samples predict size more accurately."
        )
        self.spin_cooldown = self._make_spin(
            0, 60, 0,
            "Pause in seconds between dispatching jobs.\n"
            "Time: Adds delay between files; useful only if your laptop needs thermal rest."
        )
        self.spin_search_timeout = self._make_spin(
            30, 14400, 1200,
            "Max seconds allowed for a single CRF search attempt before killing a stuck process.\n"
            "Default: 1200s (20 minutes)."
        )
        self.spin_encode_timeout = self._make_spin(
            60, 86400, 28800,
            "Max seconds allowed for a single full video encode before aborting.\n"
            "Default: 28800s (8 hours) so long movies never time out."
        )

        self._add_form_row(perf_form, "Concurrent Jobs:", self.spin_jobs)
        self._add_form_row(perf_form, "SVT Threads per Job (0 = auto):", self.spin_threads)
        self._add_form_row(perf_form, "Sample Duration (sec, 0 = Auto):", self.spin_sample_dur)
        self._add_form_row(perf_form, "Slot Cooldown (sec):", self.spin_cooldown)
        self._add_form_row(perf_form, "CRF Search Timeout (sec):", self.spin_search_timeout)
        self._add_form_row(perf_form, "Final Encode Timeout (sec):", self.spin_encode_timeout)
        content_layout.addWidget(perf_box)

        # 5. Behavior & Caches
        beh_box = QGroupBox("Behavior && Caches")
        beh_layout = QVBoxLayout(beh_box)

        self.chk_watch = QCheckBox("Watch folder for new files added mid-run")
        self.chk_watch.setToolTip("Automatically queues new videos dropped into the root folder while a batch is running.")
        self.chk_verify = QCheckBox("Verify && re-encode outputs that look incomplete")
        self.chk_verify.setToolTip("Probes existing output duration against source; re-encodes truncated/corrupt files instead of skipping them.")
        self.chk_copy_failed = QCheckBox("Copy failed videos to 'failed_videos' folder (preserves structure)")
        self.chk_copy_failed.setToolTip("Copies originals that fail search/size limits into 'failed_videos' (or 'failed_videos_crf_N' in Manual Mode) for easy retrying.")
        self.chk_retry_failed = QCheckBox("Force retry previously failed videos (ignore failure cache)")
        self.chk_retry_failed.setToolTip("Ignores .failed_cache.json and re-attempts previously failed files even if settings did not change.")
        self.chk_force_cfr = QCheckBox("Force Constant Frame Rate (fixes VMAF drift on smartphone VFR videos)")
        self.chk_force_cfr.setToolTip(
            "Quality/Accuracy: Prevents VFR frame-sync drift that causes false low VMAF scores (e.g. 5.5) on phone clips.\n"
            "Time: Negligible impact; safe to leave enabled for almost all videos."
        )
        self.chk_timestamps = QCheckBox("Preserve original Date Created && Date Modified timestamps")
        self.chk_timestamps.setToolTip("Copies original Windows Date Created and Date Modified to the encoded output so Explorer sorts them chronologically.")
        self.chk_probe_cache = QCheckBox("Cache ffprobe metadata (skip re-probing unchanged files)")
        self.chk_probe_cache.setToolTip("Time: Speeds up Phase 1 scanning on repeat runs by reusing saved resolution/duration/VFR metadata.")
        self.chk_clear_cache = QCheckBox("Wipe ab-av1 internal VMAF cache before starting")
        self.chk_clear_cache.setToolTip("Deletes ab-av1's cached sample scores before scanning. Use once if stale/bad VMAF scores are stuck.")
        self.chk_notify = QCheckBox("Play sound && show popup when batch finishes")
        self.chk_notify.setToolTip("Plays a Windows notification sound and displays a summary dialog when the batch completes.")

        for chk in (
            self.chk_watch, self.chk_verify, self.chk_copy_failed, self.chk_retry_failed,
            self.chk_force_cfr, self.chk_timestamps, self.chk_probe_cache,
            self.chk_clear_cache, self.chk_notify,
        ):
            beh_layout.addWidget(chk)

        content_layout.addWidget(beh_box)
        content_layout.addStretch(1)

        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        # Wire signals
        self.combo_profile.currentTextChanged.connect(self._on_profile_changed)
        self.btn_save.clicked.connect(self._on_save_profile)
        self.btn_save_as.clicked.connect(self._on_save_as_profile)
        self.btn_rename.clicked.connect(self._on_rename_profile)
        self.btn_delete.clicked.connect(self._on_delete_profile)
        self.btn_browse.clicked.connect(self.browse_root_folder)

        self.rad_vmaf.toggled.connect(self._update_mode_widgets)
        self.rad_target_size.toggled.connect(self._update_mode_widgets)
        self.rad_manual_crf.toggled.connect(self._update_mode_widgets)

        # Initialize state
        self.edit_root.setText(str(self.pm.get_last_root()))
        self._reload_profile_combo(select_name=self.pm.get_active_profile_name())

    def _make_spin(self, low: int, high: int, val: int, tooltip: str) -> NoWheelSpinBox:
        spin = NoWheelSpinBox()
        spin.setRange(low, high)
        spin.setValue(val)
        spin.setMinimumWidth(110)
        spin.setToolTip(tooltip)
        return spin

    def _add_form_row(self, form: QFormLayout, label_text: str, widget: QWidget) -> None:
        lbl = QLabel(label_text)
        lbl.setToolTip(widget.toolTip())
        form.addRow(lbl, widget)

    def _reload_profile_combo(self, select_name: str) -> None:
        self._loading_profile = True
        try:
            self.combo_profile.clear()
            names = self.pm.list_profiles()
            self.combo_profile.addItems(names)
            idx = self.combo_profile.findText(select_name)
            self.combo_profile.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._loading_profile = False

        active = self.combo_profile.currentText()
        if active:
            self._load_named_profile(active)

    def _load_named_profile(self, name: str) -> None:
        settings, err = self.pm.load_profile(name)
        if err:
            ui_kit.warning(self, "Profile Load Warning", err)
        self.apply_settings(settings)

    def _on_profile_changed(self, name: str) -> None:
        if self._loading_profile or not name:
            return
        self.pm.set_active_profile_name(name)
        self._load_named_profile(name)

    def _on_save_profile(self) -> None:
        name = self.combo_profile.currentText()
        if not name:
            return
        ok, safe, err = self.pm.save_profile(name, self.get_settings())
        if ok:
            self.pm.set_active_profile_name(safe)
            ui_kit.info(self, "Profile Saved", f"Profile '{safe}' has been saved.")
        else:
            ui_kit.error(self, "Save Error", err)

    def _on_save_as_profile(self) -> None:
        current = self.combo_profile.currentText()
        new_name = _ask_profile_name(self, "Save Profile As", "Enter profile name:", current)
        if not new_name:
            return
        ok, safe, err = self.pm.save_profile(new_name, self.get_settings())
        if ok:
            self.pm.set_active_profile_name(safe)
            self._reload_profile_combo(select_name=safe)
            ui_kit.info(self, "Profile Saved", f"Profile '{safe}' has been saved.")
        else:
            ui_kit.error(self, "Save Error", err)

    def _on_rename_profile(self) -> None:
        old_name = self.combo_profile.currentText()
        if not old_name:
            return
        new_name = _ask_profile_name(self, "Rename Profile", f"New name for '{old_name}':", old_name)
        if not new_name:
            return
        ok, safe_new, err = self.pm.rename_profile(old_name, new_name)
        if ok:
            self._reload_profile_combo(select_name=safe_new)
        else:
            ui_kit.error(self, "Rename Error", err)

    def _on_delete_profile(self) -> None:
        name = self.combo_profile.currentText()
        if not name:
            return
        if self.combo_profile.count() <= 1:
            ui_kit.warning(self, "Cannot Delete", "At least one profile must remain.")
            return
        if not ui_kit.confirm(self, "Confirm Delete", f"Delete profile '{name}'? This cannot be undone."):
            return
        ok, err = self.pm.delete_profile(name)
        if ok:
            remaining = self.pm.list_profiles()
            next_name = remaining[0] if remaining else "Default"
            self.pm.set_active_profile_name(next_name)
            self._reload_profile_combo(select_name=next_name)
        else:
            ui_kit.error(self, "Delete Error", err)

    def browse_root_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Select Root Video Folder", self.edit_root.text()
        )
        if chosen:
            folder = Path(chosen).resolve()
            self.edit_root.setText(str(folder))
            self.pm.set_last_root(folder)
            self.root_folder_changed.emit(str(folder))

    def _update_mode_widgets(self) -> None:
        is_vmaf = self.rad_vmaf.isChecked()
        is_manual = self.rad_manual_crf.isChecked()
        self.spin_base_vmaf.setEnabled(is_vmaf)
        self.spin_min_vmaf.setEnabled(is_vmaf)
        self.spin_vmaf_step.setEnabled(is_vmaf)
        self.spin_manual_crf.setEnabled(is_manual)

    def get_root_folder(self) -> Path:
        return Path(self.edit_root.text().strip())

    def get_active_profile_name(self) -> str:
        return self.combo_profile.currentText()

    def apply_settings(self, s: EncodeSettings) -> None:
        self.spin_preset.setValue(s.preset)
        self.spin_max_res.setValue(s.max_resolution)
        self.spin_base_vmaf.setValue(s.base_vmaf)
        self.spin_min_vmaf.setValue(s.min_vmaf)
        self.spin_vmaf_step.setValue(s.vmaf_step)
        self.spin_min_reduction.setValue(s.min_size_reduction)
        self.spin_manual_crf.setValue(s.manual_crf_value)
        self.spin_subsample.setValue(s.n_subsample)
        self.spin_vmaf_fps.setValue(s.vmaf_fps)

        if s.manual_crf_mode:
            self.rad_manual_crf.setChecked(True)
        elif s.target_size_mode:
            self.rad_target_size.setChecked(True)
        else:
            self.rad_vmaf.setChecked(True)

        self.spin_jobs.setValue(s.max_concurrent_jobs)
        self.spin_threads.setValue(s.svt_threads)
        self.spin_sample_dur.setValue(s.sample_duration)
        self.spin_cooldown.setValue(s.cooldown_seconds)
        self.spin_search_timeout.setValue(s.search_timeout_sec)
        self.spin_encode_timeout.setValue(s.encode_timeout_sec)

        self.chk_watch.setChecked(s.watch_for_new_files)
        self.chk_verify.setChecked(s.verify_incomplete)
        self.chk_copy_failed.setChecked(s.copy_failed_files)
        self.chk_retry_failed.setChecked(s.retry_failed_videos)
        self.chk_force_cfr.setChecked(s.force_cfr)
        self.chk_timestamps.setChecked(s.preserve_timestamps)
        self.chk_probe_cache.setChecked(s.use_probe_cache)
        self.chk_clear_cache.setChecked(s.clear_ab_av1_cache)
        self.chk_notify.setChecked(s.enable_notification)
        self._update_mode_widgets()

    def get_settings(self) -> EncodeSettings:
        return EncodeSettings(
            preset=self.spin_preset.value(),
            svt_threads=self.spin_threads.value(),
            max_concurrent_jobs=self.spin_jobs.value(),
            cooldown_seconds=self.spin_cooldown.value(),
            max_resolution=self.spin_max_res.value(),
            base_vmaf=self.spin_base_vmaf.value(),
            min_vmaf=self.spin_min_vmaf.value(),
            vmaf_step=self.spin_vmaf_step.value(),
            min_size_reduction=self.spin_min_reduction.value(),
            target_size_mode=self.rad_target_size.isChecked(),
            manual_crf_mode=self.rad_manual_crf.isChecked(),
            manual_crf_value=self.spin_manual_crf.value(),
            watch_for_new_files=self.chk_watch.isChecked(),
            verify_incomplete=self.chk_verify.isChecked(),
            copy_failed_files=self.chk_copy_failed.isChecked(),
            retry_failed_videos=self.chk_retry_failed.isChecked(),
            force_cfr=self.chk_force_cfr.isChecked(),
            preserve_timestamps=self.chk_timestamps.isChecked(),
            n_subsample=self.spin_subsample.value(),
            vmaf_fps=self.spin_vmaf_fps.value(),
            sample_duration=self.spin_sample_dur.value(),
            search_timeout_sec=self.spin_search_timeout.value(),
            encode_timeout_sec=self.spin_encode_timeout.value(),
            enable_notification=self.chk_notify.isChecked(),
            use_probe_cache=self.chk_probe_cache.isChecked(),
            clear_ab_av1_cache=self.chk_clear_cache.isChecked(),
        )

    def set_locked(self, locked: bool) -> None:
        self.setEnabled(not locked)