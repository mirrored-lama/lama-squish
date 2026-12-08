"""QThread workers bridging core.engine callbacks onto Qt signals."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Signal

from core.engine import BatchEngine, EngineCallbacks
from core.models import EncodeSettings, ScanSummary


class ScanWorker(QObject):
    """Runs Phase 1 recursive scan and ffprobe caching off the GUI thread."""

    log_line = Signal(str, str)
    job_finished = Signal(object)
    scan_complete = Signal(object)
    failed = Signal(str)

    def __init__(self, engine: BatchEngine, base_dir: Path, settings: EncodeSettings) -> None:
        super().__init__()
        self.engine = engine
        self.base_dir = base_dir
        self.settings = settings

    def run(self) -> None:
        self.engine.cb = EngineCallbacks(
            on_log=lambda msg, lvl: self.log_line.emit(msg, lvl),
            on_job_finished=lambda res: self.job_finished.emit(res),
        )
        try:
            summary = self.engine.scan(self.base_dir, self.settings)
            self.scan_complete.emit(summary)
        except Exception as exc:
            self.failed.emit(str(exc))


class EncodeWorker(QObject):
    """Runs Phase 2 parallel encoding off the GUI thread."""

    log_line = Signal(str, str)
    slot_status = Signal(int, str, str)
    debug_output = Signal(int, str)
    job_finished = Signal(object)
    progress = Signal(float, int, int, str, float)
    batch_finished = Signal(object)
    failed = Signal(str)

    def __init__(self, engine: BatchEngine, scan_summary: ScanSummary, settings: EncodeSettings) -> None:
        super().__init__()
        self.engine = engine
        self.scan_summary = scan_summary
        self.settings = settings

    def run(self) -> None:
        self.engine.cb = EngineCallbacks(
            on_log=lambda msg, lvl: self.log_line.emit(msg, lvl),
            on_slot_status=lambda sid, fname, line: self.slot_status.emit(sid, fname, line),
            on_debug_output=lambda sid, line: self.debug_output.emit(sid, line),
            on_job_finished=lambda res: self.job_finished.emit(res),
            on_progress=lambda pct, done, tot, eta, elapsed: self.progress.emit(pct, done, tot, eta, elapsed),
        )
        try:
            summary = self.engine.run(self.scan_summary, self.settings)
            self.batch_finished.emit(summary)
        except Exception as exc:
            self.failed.emit(str(exc))