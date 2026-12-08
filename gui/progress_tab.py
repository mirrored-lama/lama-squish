"""Progress & Log tab: overall progress bar, ETA, active slots, and live console log."""

from __future__ import annotations

import re
import time
from typing import Dict, Optional, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.media import format_duration

_ELAPSED_RE = re.compile(r"\b(\d{2}):(\d{2}):(\d{2})\b")
_CONTIG_BAR_RE = re.compile(r"([#\-]{20,})")
_ETA_BLOCK_RE = re.compile(r"\beta\s+([^)\],]+)", re.IGNORECASE)
_ETA_UNIT_RE = re.compile(r"(\d+)\s*([hms])", re.IGNORECASE)
_SAMPLE_FRAC_RE = re.compile(r"sample\s+(\d+)/(\d+)", re.IGNORECASE)
_CRF_FRAC_RE = re.compile(r"\bcrf\s+(\d+(?:\.\d+)?)\s+(\d+)/(\d+)", re.IGNORECASE)
_CRF_NUM_RE = re.compile(r"\bcrf\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
_VMAF_TARGET_RE = re.compile(r"Searching CRF for VMAF\s+(\d+)", re.IGNORECASE)
_FPS_RE = re.compile(r"(?:(\d+(?:\.\d+)?)\s*fps\b|\bfps\s*=\s*(\d+(?:\.\d+)?))", re.IGNORECASE)
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)%")


def _parse_eta_seconds(eta_text: str) -> Optional[float]:
    """Converts ETA strings like '2m 10s', '45s', '1:02:10', or '~01:25' to seconds."""
    cleaned = eta_text.strip().lstrip("~")
    if ":" in cleaned:
        parts = cleaned.split(":")
        try:
            nums = [int(p) for p in parts]
            if len(nums) == 2:
                return float(nums[0] * 60 + nums[1])
            if len(nums) == 3:
                return float(nums[0] * 3600 + nums[1] * 60 + nums[2])
        except ValueError:
            pass
    total = 0.0
    matched = False
    for num_s, unit in _ETA_UNIT_RE.findall(cleaned):
        matched = True
        u = unit.lower()
        if u == "h":
            total += int(num_s) * 3600
        elif u == "m":
            total += int(num_s) * 60
        elif u == "s":
            total += int(num_s)
    return total if matched else None


def _parse_slot_telemetry(line: str) -> Tuple[Optional[str], Optional[int], Optional[str], Optional[str], bool]:
    """Parses (stage, pct, fps, eta, is_new_phase) from ab-av1 or runner status lines."""
    stage: Optional[str] = None
    pct: Optional[int] = None
    fps: Optional[str] = None
    eta: Optional[str] = None
    is_new_phase = False

    # Detect phase transitions emitted by core/runner.py
    vm = _VMAF_TARGET_RE.search(line)
    if vm:
        stage = f"Search (VMAF {vm.group(1)})"
        is_new_phase = True
    elif line.startswith("Encoding at CRF"):
        cm = _CRF_NUM_RE.search(line)
        stage = f"Encoding (CRF {cm.group(1)})" if cm else "Encoding"
        is_new_phase = True
    elif line.startswith("Manual Mode:"):
        cm = _CRF_NUM_RE.search(line)
        stage = f"Manual Check (CRF {cm.group(1)})" if cm else "Manual Check"
        is_new_phase = True
    elif line.startswith("Target Size Mode:"):
        stage = "Target Size Search"
        is_new_phase = True

    # Sample X/Y (covers both TTY 'Sample 1/1' and piped 'encoding sample 5/10 crf 32')
    sm = _SAMPLE_FRAC_RE.search(line)
    if sm:
        cur, tot = int(sm.group(1)), int(sm.group(2))
        cm = _CRF_NUM_RE.search(line)
        stage = f"Sample {cur}/{tot} (CRF {cm.group(1)})" if cm else f"Sample {cur}/{tot}"
        if tot > 1:
            # 'encoding sample X/Y' logs when sample X starts, so (X - 1) samples are complete
            completed_samples = max(0, cur - 1) if "encoding sample" in line.lower() else cur
            pct = max(0, min(100, int(round((completed_samples / tot) * 100.0))))
    else:
        cfm = _CRF_FRAC_RE.search(line)
        if cfm:
            stage = f"Search CRF {cfm.group(1)} ({cfm.group(2)}/{cfm.group(3)})"

    # FPS extraction
    fm = _FPS_RE.search(line)
    if fm:
        fps_val = fm.group(1) or fm.group(2)
        if fps_val:
            fps = f"{fps_val} fps"

    # Exact contiguous ab-av1 progress bar (e.g. '#####-------', immune to filename/date dashes)
    bm = _CONTIG_BAR_RE.search(line)
    if bm:
        bar_str = bm.group(1)
        hashes = bar_str.count("#")
        dashes = bar_str.count("-")
        if hashes > 0 and dashes > 0:
            pct = max(0, min(99, int(round((hashes / len(bar_str)) * 100.0))))
        elif hashes == 0 and ("fps" in line.lower() or "eta " in line.lower()):
            pct = 0
        elif dashes == 0 and hashes >= 50 and "0 fps" not in line.lower():
            pct = 100

    # ETA + Elapsed extraction
    em = _ELAPSED_RE.search(line)
    etam = _ETA_BLOCK_RE.search(line)
    if etam:
        eta_text = etam.group(1).strip()
        eta = eta_text
        if em:
            elapsed_sec = int(em.group(1)) * 3600 + int(em.group(2)) * 60 + int(em.group(3))
            eta_sec = 0
            matched_eta = False
            for num_s, unit in _ETA_UNIT_RE.findall(eta_text):
                matched_eta = True
                u = unit.lower()
                if u == "h":
                    eta_sec += int(num_s) * 3600
                elif u == "m":
                    eta_sec += int(num_s) * 60
                elif u == "s":
                    eta_sec += int(num_s)
            if matched_eta:
                if pct is None:
                    if eta_sec == 0 and elapsed_sec > 0 and line.count("#") >= 50 and "0 fps" not in line.lower():
                        pct = 100
                    elif eta_sec > 0 and (elapsed_sec + eta_sec) > 0:
                        pct = max(0, min(99, int(round((elapsed_sec / (elapsed_sec + eta_sec)) * 100.0))))
                if eta_sec == 0 and (pct is None or pct < 100):
                    eta = None  # Ignore initial 'eta 0s' before first frames finish

    # Fallback progress: explicit progress % (ignore size/VMAF lines)
    if pct is None:
        low = line.lower()
        is_non_progress = any(
            tok in low for tok in ("vmaf", "size", "limit", "predicted", "encoded", "saved", "crf ")
        )
        if not is_non_progress and not line.startswith("- "):
            pm = _PCT_RE.search(line)
            if pm:
                pct = max(0, min(100, int(round(float(pm.group(1))))))

    return stage, pct, fps, eta, is_new_phase


class ProgressTab(QWidget):
    """Displays live batch progress, per-slot ab-av1 activity, and log output."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        # --- Overall Progress ---
        prog_box = QGroupBox("Overall Batch Progress")
        prog_layout = QVBoxLayout(prog_box)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        prog_layout.addWidget(self.progress_bar)

        stats_row = QHBoxLayout()
        self.lbl_files = QLabel("Files: 0 / 0")
        self.lbl_elapsed = QLabel("Elapsed: 00:00:00")
        self.lbl_eta = QLabel("Overall ETA: -")
        stats_row.addWidget(self.lbl_files)
        stats_row.addStretch(1)
        stats_row.addWidget(self.lbl_elapsed)
        stats_row.addStretch(1)
        stats_row.addWidget(self.lbl_eta)
        prog_layout.addLayout(stats_row)
        layout.addWidget(prog_box)

        # --- Resizable Vertical Splitter for Slots, Batch Log, and Debug Terminal ---
        self.splitter = QSplitter(Qt.Vertical)
        self.splitter.setChildrenCollapsible(False)

        # 1. Active Worker Slots (Slot, File, Stage, Progress Bar, FPS, ETA)
        slots_box = QGroupBox("Active Worker Slots")
        slots_layout = QVBoxLayout(slots_box)

        self._slot_bars: Dict[int, QProgressBar] = {}
        self._slot_phase_start: Dict[int, float] = {}
        self._slot_eta_target: Dict[int, float] = {}
        self._slot_last_pct: Dict[int, int] = {}
        self._slot_precise_eta_ts: Dict[int, float] = {}
        self._slot_coarse_eta: Dict[int, str] = {}
        self._run_start_ts: Optional[float] = None
        self._overall_eta_target: Optional[float] = None

        self._live_timer = QTimer(self)
        self._live_timer.setInterval(1000)
        self._live_timer.timeout.connect(self._on_live_tick)

        self.slot_table = QTableWidget(0, 6)
        self.slot_table.setHorizontalHeaderLabels(["Slot", "File", "Stage", "Progress", "FPS", "ETA"])
        self.slot_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.slot_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.slot_table.verticalHeader().setVisible(False)

        hdr = self.slot_table.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.Interactive)
        hdr.setSectionResizeMode(5, QHeaderView.Interactive)

        fm = self.slot_table.fontMetrics()
        pad = 28
        self.slot_table.setColumnWidth(0, fm.horizontalAdvance("Slot 88") + pad)
        self.slot_table.setColumnWidth(1, max(180, fm.horizontalAdvance("Sample_Video_File_2026.mp4") + pad))
        self.slot_table.setColumnWidth(2, fm.horizontalAdvance("Sample 10/10 (CRF 32)") + pad)
        self.slot_table.setColumnWidth(4, fm.horizontalAdvance("999.9 fps") + pad)
        self.slot_table.setColumnWidth(5, fm.horizontalAdvance("Running (00:00:00)") + pad)
        slots_layout.addWidget(self.slot_table)
        self.splitter.addWidget(slots_box)

        # 2. Batch Log
        log_box = QGroupBox("Batch Log")
        log_layout = QVBoxLayout(log_box)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(4000)
        self.log_view.setFont(QFont("Consolas", 9))
        log_layout.addWidget(self.log_view, 1)

        log_btn_row = QHBoxLayout()
        self.btn_toggle_terminal = QPushButton("[+] Show Live Command Terminal (Debug)")
        self.btn_toggle_terminal.setCheckable(True)
        self.btn_toggle_terminal.setChecked(False)
        self.btn_toggle_terminal.setToolTip(
            "Expand or collapse the resizable live CLI command & raw ab-av1 terminal output panel."
        )
        self.btn_toggle_terminal.toggled.connect(self._on_toggle_terminal)
        log_btn_row.addWidget(self.btn_toggle_terminal)
        log_btn_row.addStretch(1)
        self.btn_clear_log = QPushButton("Clear Log")
        self.btn_clear_log.clicked.connect(self.log_view.clear)
        log_btn_row.addWidget(self.btn_clear_log)
        log_layout.addLayout(log_btn_row)
        self.splitter.addWidget(log_box)

        # 3. Collapsible Live Command / Debug Terminal
        self.terminal_box = QGroupBox("Live Command Terminal (Debug)")
        term_layout = QVBoxLayout(self.terminal_box)

        self.terminal_view = QPlainTextEdit()
        self.terminal_view.setReadOnly(True)
        self.terminal_view.setMaximumBlockCount(6000)
        self.terminal_view.setFont(QFont("Consolas", 9))
        term_layout.addWidget(self.terminal_view, 1)

        term_btn_row = QHBoxLayout()
        term_btn_row.addStretch(1)
        self.btn_copy_term = QPushButton("Copy Terminal")
        self.btn_copy_term.setToolTip("Copy all visible debug terminal output to the clipboard.")
        self.btn_copy_term.clicked.connect(self._copy_terminal)
        self.btn_clear_term = QPushButton("Clear Terminal")
        self.btn_clear_term.clicked.connect(self.terminal_view.clear)
        term_btn_row.addWidget(self.btn_copy_term)
        term_btn_row.addWidget(self.btn_clear_term)
        term_layout.addLayout(term_btn_row)

        self.terminal_box.setVisible(False)
        self.splitter.addWidget(self.terminal_box)

        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.setStretchFactor(2, 2)
        layout.addWidget(self.splitter, 1)

    def _on_toggle_terminal(self, checked: bool) -> None:
        self.terminal_box.setVisible(checked)
        self.btn_toggle_terminal.setText(
            "[-] Hide Live Command Terminal (Debug)" if checked else "[+] Show Live Command Terminal (Debug)"
        )

    def _copy_terminal(self) -> None:
        QApplication.clipboard().setText(self.terminal_view.toPlainText())

    def reset_for_run(self, num_slots: int) -> None:
        self.progress_bar.setValue(0)
        self.lbl_files.setText("Files: 0 / 0")
        self.lbl_elapsed.setText("Elapsed: 00:00:00")
        self.lbl_eta.setText("Overall ETA: Calculating...")

        self._slot_bars.clear()
        self._slot_phase_start.clear()
        self._slot_eta_target.clear()
        self._slot_last_pct.clear()
        self._slot_precise_eta_ts.clear()
        self._slot_coarse_eta.clear()
        self._run_start_ts = time.monotonic()
        self._overall_eta_target = None

        self.slot_table.setRowCount(num_slots)
        for idx in range(num_slots):
            slot_id = idx + 1
            self.slot_table.setItem(idx, 0, QTableWidgetItem(f"Slot {slot_id}"))
            self.slot_table.setItem(idx, 1, QTableWidgetItem("-"))
            self.slot_table.setItem(idx, 2, QTableWidgetItem("Idle"))

            pbar = QProgressBar()
            pbar.setRange(0, 100)
            pbar.setValue(0)
            pbar.setFormat("Idle")
            self.slot_table.setCellWidget(idx, 3, pbar)
            self._slot_bars[slot_id] = pbar

            self.slot_table.setItem(idx, 4, QTableWidgetItem("-"))
            self.slot_table.setItem(idx, 5, QTableWidgetItem("-"))

        self._live_timer.start()

    def set_total_files(self, total: int) -> None:
        self.lbl_files.setText(f"Files: 0 / {total}")

    def stop_timer(self) -> None:
        self._live_timer.stop()
        self._run_start_ts = None
        self._overall_eta_target = None

    def _on_live_tick(self) -> None:
        now = time.monotonic()
        if self._run_start_ts is not None:
            self.lbl_elapsed.setText(f"Elapsed: {format_duration(now - self._run_start_ts)}")
        if self._overall_eta_target is not None:
            rem_overall = max(0.0, self._overall_eta_target - now)
            self.lbl_eta.setText(f"Overall ETA: {format_duration(rem_overall)}")

        for slot_id, phase_start in list(self._slot_phase_start.items()):
            row = slot_id - 1
            if not (0 <= row < self.slot_table.rowCount()):
                continue
            precise_ts = self._slot_precise_eta_ts.get(slot_id, 0.0)
            target_ts = self._slot_eta_target.get(slot_id)
            if target_ts is not None:
                # Tick smoothly unless ab-av1 just gave a precise second-level ETA
                if (now - precise_ts) >= 1.5:
                    rem = max(0.0, target_ts - now)
                    self.slot_table.setItem(row, 5, QTableWidgetItem(format_duration(rem)))
            else:
                self.slot_table.setItem(row, 5, QTableWidgetItem(f"Running ({format_duration(now - phase_start)})"))

    def update_slot(self, slot_id: int, file_name: str, line: str) -> None:
        row = slot_id - 1
        if not (0 <= row < self.slot_table.rowCount()):
            return
        file_item = QTableWidgetItem(file_name)
        file_item.setToolTip(file_name)
        self.slot_table.setItem(row, 1, file_item)

        pbar = self._slot_bars.get(slot_id)
        if pbar is None:
            return

        if line == "Idle":
            self._slot_phase_start.pop(slot_id, None)
            self._slot_eta_target.pop(slot_id, None)
            self._slot_last_pct.pop(slot_id, None)
            self._slot_precise_eta_ts.pop(slot_id, None)
            self._slot_coarse_eta.pop(slot_id, None)
            self.slot_table.setItem(row, 2, QTableWidgetItem("Idle"))
            pbar.setRange(0, 100)
            pbar.setValue(0)
            pbar.setFormat("Idle")
            self.slot_table.setItem(row, 4, QTableWidgetItem("-"))
            self.slot_table.setItem(row, 5, QTableWidgetItem("-"))
            return

        now = time.monotonic()
        stage, pct, fps, eta, is_new_phase = _parse_slot_telemetry(line)

        if is_new_phase:
            self._slot_phase_start[slot_id] = now
            self._slot_eta_target.pop(slot_id, None)
            self._slot_precise_eta_ts.pop(slot_id, None)
            self._slot_coarse_eta.pop(slot_id, None)
            self._slot_last_pct[slot_id] = 0
            self.slot_table.setItem(row, 4, QTableWidgetItem("-"))
            self.slot_table.setItem(row, 5, QTableWidgetItem("Calculating..."))
            pbar.setRange(0, 0)
            pbar.setFormat("Working...")

        if stage is not None:
            self.slot_table.setItem(row, 2, QTableWidgetItem(stage))

        pct_changed = False
        if pct is not None:
            prev_pct = self._slot_last_pct.get(slot_id, -1)
            if prev_pct >= 0 and pct <= (prev_pct - 15):
                self._slot_phase_start[slot_id] = now
                self._slot_eta_target.pop(slot_id, None)
                self._slot_coarse_eta.pop(slot_id, None)
            pct_changed = pct != prev_pct
            self._slot_last_pct[slot_id] = pct
            if pbar.maximum() == 0:
                pbar.setRange(0, 100)
            pbar.setFormat("%p%")
            pbar.setValue(pct)

        if pct is not None and pct >= 100:
            self._slot_eta_target.pop(slot_id, None)
            self._slot_precise_eta_ts[slot_id] = now
            self.slot_table.setItem(row, 5, QTableWidgetItem("00:00:00"))
        elif eta is not None:
            is_precise = ("s" in eta.lower()) or (":" in eta)
            parsed_eta = _parse_eta_seconds(eta)
            if is_precise and parsed_eta is not None:
                self._slot_precise_eta_ts[slot_id] = now
                if parsed_eta > 0:
                    self._slot_eta_target[slot_id] = now + parsed_eta
                self.slot_table.setItem(row, 5, QTableWidgetItem(format_duration(parsed_eta)))
            else:
                # Coarse ETA (e.g. '2m'): estimate smoothly from exact bar pct, or seed once per minute change
                phase_start = self._slot_phase_start.get(slot_id)
                cur_pct = self._slot_last_pct.get(slot_id, 0)
                if phase_start is not None and 2 <= cur_pct < 100 and (now - phase_start) >= 2.0:
                    if pct_changed or slot_id not in self._slot_eta_target:
                        rem_sec = (now - phase_start) * ((100.0 - cur_pct) / cur_pct)
                        self._slot_eta_target[slot_id] = now + rem_sec
                        self.slot_table.setItem(row, 5, QTableWidgetItem(format_duration(rem_sec)))
                elif parsed_eta is not None and parsed_eta > 0 and eta != self._slot_coarse_eta.get(slot_id):
                    self._slot_coarse_eta[slot_id] = eta
                    self._slot_eta_target[slot_id] = now + parsed_eta
                    self.slot_table.setItem(row, 5, QTableWidgetItem(format_duration(parsed_eta)))
        elif pct is not None and 2 <= pct < 100 and pct_changed:
            phase_start = self._slot_phase_start.get(slot_id)
            if phase_start is not None and (now - phase_start) >= 2.0:
                rem_sec = (now - phase_start) * ((100.0 - pct) / pct)
                self._slot_eta_target[slot_id] = now + rem_sec
                self.slot_table.setItem(row, 5, QTableWidgetItem(format_duration(rem_sec)))

        if fps is not None:
            self.slot_table.setItem(row, 4, QTableWidgetItem(fps))

    def append_debug(self, slot_id: int, line: str) -> None:
        self.terminal_view.appendPlainText(f"[S{slot_id}] {line}")

    def update_progress(self, pct: float, done: int, total: int, eta_str: str, elapsed_sec: float) -> None:
        self.progress_bar.setValue(int(round(min(100.0, max(0.0, pct)) * 10)))
        self.lbl_files.setText(f"Files: {done} / {total}")
        self.lbl_elapsed.setText(f"Elapsed: {format_duration(elapsed_sec)}")
        self.lbl_eta.setText(f"Overall ETA: {eta_str}")
        parsed = _parse_eta_seconds(eta_str)
        self._overall_eta_target = (time.monotonic() + parsed) if (parsed is not None and parsed > 0) else None

    def append_log(self, message: str) -> None:
        self.log_view.appendPlainText(message)