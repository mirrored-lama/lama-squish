"""Results tab: sortable per-file table, batch summary statistics, and folder actions."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from core.media import format_bytes, format_duration
from gui import ui_kit
from core.models import BatchSummary, JobResult
from gui.widgets import NumericTableWidgetItem


class ResultsTab(QWidget):
    """Displays completed, skipped, and failed video rows with numeric column sorting."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._output_dir: Optional[Path] = None
        self._failed_dir: Optional[Path] = None
        self._log_file: Optional[Path] = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        # --- Results Table ---
        table_box = QGroupBox("Processed Files")
        table_layout = QVBoxLayout(table_box)

        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels([
            "File", "Resolution", "VMAF", "CRF", "Time", "Status", "Original", "Encoded", "Saved %",
        ])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(False)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for col in range(1, 9):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)

        table_layout.addWidget(self.table)
        layout.addWidget(table_box, 1)

        # --- Summary Group ---
        summary_box = QGroupBox("Run Summary")
        summary_layout = QVBoxLayout(summary_box)

        self.lbl_counts = QLabel("Succeeded: 0 | Skipped: 0 | Failed: 0 | Timed out: 0 | Cancelled: 0")
        self.lbl_savings = QLabel("Data saved: - | Wall time: -")
        summary_layout.addWidget(self.lbl_counts)
        summary_layout.addWidget(self.lbl_savings)

        btn_row = QHBoxLayout()
        self.btn_open_out = QPushButton("Open Output Folder")
        self.btn_open_out.setToolTip("Open the compressed_out folder in Windows Explorer.")
        self.btn_open_failed = QPushButton("Open Failed Folder")
        self.btn_open_failed.setToolTip("Open the failed_videos folder in Windows Explorer.")
        self.btn_open_csv = QPushButton("Open CSV Log")
        self.btn_open_csv.setToolTip("Open master_encode_log.csv in your default spreadsheet or text viewer.")
        btn_row.addWidget(self.btn_open_out)
        btn_row.addWidget(self.btn_open_failed)
        btn_row.addWidget(self.btn_open_csv)
        btn_row.addStretch(1)
        summary_layout.addLayout(btn_row)

        layout.addWidget(summary_box)

        self.btn_open_out.clicked.connect(self.open_output_folder)
        self.btn_open_failed.clicked.connect(self.open_failed_folder)
        self.btn_open_csv.clicked.connect(self.open_csv_log)

    def reset(self, output_dir: Path, failed_dir: Path, log_file: Path) -> None:
        self._output_dir = output_dir
        self._failed_dir = failed_dir
        self._log_file = log_file
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.lbl_counts.setText("Succeeded: 0 | Skipped: 0 | Failed: 0 | Timed out: 0 | Cancelled: 0")
        self.lbl_savings.setText("Data saved: - | Wall time: -")

    def add_result(self, res: JobResult) -> None:
        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)

        row = self.table.rowCount()
        self.table.insertRow(row)

        vmaf_num = self._parse_num(res.vmaf)
        crf_num = self._parse_num(res.crf)
        time_str = format_duration(res.elapsed) if res.elapsed > 0 else "-"
        saved_str = (
            f"{res.percent_saved}%"
            if res.status in ("SUCCESS", "SKIPPED", "KNOWN_FAILURE")
            else "-"
        )
        saved_num = res.percent_saved if saved_str != "-" else -1.0

        self.table.setItem(row, 0, QTableWidgetItem(res.file_name))
        self.table.setItem(row, 1, QTableWidgetItem(res.resolution))
        self.table.setItem(row, 2, NumericTableWidgetItem(str(res.vmaf), vmaf_num))
        self.table.setItem(row, 3, NumericTableWidgetItem(str(res.crf), crf_num))
        self.table.setItem(row, 4, NumericTableWidgetItem(time_str, res.elapsed))
        self.table.setItem(row, 5, QTableWidgetItem(res.status))
        self.table.setItem(row, 6, NumericTableWidgetItem(format_bytes(res.orig_bytes), float(res.orig_bytes)))
        self.table.setItem(row, 7, NumericTableWidgetItem(format_bytes(res.enc_bytes), float(res.enc_bytes)))
        self.table.setItem(row, 8, NumericTableWidgetItem(saved_str, saved_num))

        if was_sorting:
            self.table.setSortingEnabled(True)

    def show_summary(self, summary: BatchSummary) -> None:
        self.table.setSortingEnabled(True)
        self.lbl_counts.setText(
            f"Succeeded: {summary.succeeded} | Skipped: {summary.skipped} | "
            f"Failed: {summary.failed} | Timed out: {summary.timed_out} | Cancelled: {summary.cancelled}"
        )
        self.lbl_savings.setText(
            f"Data saved: {format_bytes(summary.total_saved_bytes)} of "
            f"{format_bytes(summary.total_orig_bytes)} ({summary.total_saved_pct}%) | "
            f"Wall time: {format_duration(summary.total_wall_sec)}"
        )

    def _open_path(self, target: Optional[Path], label: str) -> None:
        if not target or not target.exists():
            ui_kit.info(self, "Not Found", f"{label} does not exist yet.")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            ui_kit.error(self, "Open Error", f"Could not open {label}: {target}")

    def open_output_folder(self) -> None:
        self._open_path(self._output_dir, "Output folder")

    def open_failed_folder(self) -> None:
        self._open_path(self._failed_dir, "Failed videos folder")

    def open_csv_log(self) -> None:
        self._open_path(self._log_file, "CSV encode log")

    @staticmethod
    def _parse_num(val: str) -> float:
        try:
            return float(val)
        except (TypeError, ValueError):
            return -1.0