"""Batch orchestrator: scanning, multi-slot worker pool, ETA, watcher, and CSV logging."""

from __future__ import annotations

import csv
import shutil
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Set

from core.caches import FailedCache, ProbeCache, clear_ab_av1_internal_cache
from core.media import (
    build_vfilter,
    check_disk_space,
    format_bytes,
    format_duration,
    get_output_path,
    get_rel_dir,
    is_encode_complete,
    probe_video_metadata,
    scan_candidate_videos,
)
from core.models import BatchSummary, EncodeSettings, JobResult, ScanSummary, VideoJob
from core.runner import ProcessTracker, run_single_video_job

OUTPUT_FOLDER_NAME = "compressed_out"
FAILED_FOLDER_NAME = "failed_videos"


@dataclass
class EngineCallbacks:
    """UI-agnostic callbacks invoked from worker/engine threads."""

    on_log: Optional[Callable[[str, str], None]] = None  # (message, level: info|ok|warn|err|accent)
    on_slot_status: Optional[Callable[[int, str, str], None]] = None  # (slot_id, file_name, live_line)
    on_debug_output: Optional[Callable[[int, str], None]] = None  # (slot_id, raw_command_or_output)
    on_job_finished: Optional[Callable[[JobResult], None]] = None
    on_progress: Optional[Callable[[float, int, int, str, float], None]] = None  # (pct, done, total, eta_str, elapsed_sec)


class BatchEngine:
    """Coordinates Phase 1 scan and Phase 2 parallel encoding."""

    def __init__(self, ab_av1_exe: str, ffprobe_exe: str, callbacks: Optional[EngineCallbacks] = None) -> None:
        self.ab_av1_exe = ab_av1_exe
        self.ffprobe_exe = ffprobe_exe
        self.cb = callbacks or EngineCallbacks()
        self.stop_event = threading.Event()
        self.tracker = ProcessTracker()

        self._probe_cache: Optional[ProbeCache] = None
        self._failed_cache: Optional[FailedCache] = None

    def _log(self, msg: str, level: str = "info") -> None:
        if self.cb.on_log:
            self.cb.on_log(msg, level)

    def stop(self) -> None:
        """Signals graceful cancellation and terminates active child encoder trees."""
        if not self.stop_event.is_set():
            self.stop_event.set()
            self._log("[STOP] Cancellation requested. Stopping active encodes...", "warn")
            self.tracker.kill_all()

    def scan(self, base_dir: Path, settings: EncodeSettings) -> ScanSummary:
        """Phase 1: Recursive scan, probe caching, failure cache check, and disk check."""
        self.stop_event.clear()

        output_dir = base_dir / OUTPUT_FOLDER_NAME
        failed_dir = base_dir / FAILED_FOLDER_NAME
        session_temp = base_dir / ".ab-av1_temp"
        log_file = base_dir / "master_encode_log.csv"

        output_dir.mkdir(parents=True, exist_ok=True)
        session_temp.mkdir(parents=True, exist_ok=True)
        self._ensure_log_header(log_file)

        if settings.clear_ab_av1_cache:
            removed = clear_ab_av1_internal_cache(session_temp)
            self._log(f"[INFO] Wiped ab-av1 internal cache ({removed} location(s) cleared).", "warn")

        self._probe_cache = ProbeCache(base_dir / ".probe_cache.json", enabled=settings.use_probe_cache)
        self._probe_cache.load()
        self._failed_cache = FailedCache(base_dir / ".failed_cache.json")
        self._failed_cache.load()

        self._log("PHASE 1: Initial Recursive Scan...", "accent")
        candidates = scan_candidate_videos(base_dir, OUTPUT_FOLDER_NAME, FAILED_FOLDER_NAME)

        jobs: List[VideoJob] = []
        initial_results: List[JobResult] = []
        total_work = 0.0
        cache_hits = 0

        for video_path in candidates:
            if self.stop_event.is_set():
                break

            try:
                st = video_path.stat()
            except OSError:
                continue

            cached_meta = self._probe_cache.get(video_path, st.st_mtime_ns, st.st_size)
            if cached_meta is not None:
                cache_hits += 1
                meta = cached_meta
            else:
                meta = probe_video_metadata(video_path, self.ffprobe_exe)
                self._probe_cache.put(video_path, st.st_mtime_ns, st.st_size, meta)

            vfilter, target_res = build_vfilter(meta, settings.max_resolution, settings.force_cfr)
            rel_dir = get_rel_dir(base_dir, video_path.parent)
            target_file = get_output_path(base_dir, output_dir, video_path)

            if meta.is_hdr:
                self._log(f"  [HDR] {video_path.name} ({meta.color_transfer}) - tonemap active", "accent")
            if meta.is_vfr and settings.force_cfr:
                self._log(f"  [VFR] {video_path.name} - forcing 30fps CFR", "accent")

            # Known failure skip check
            if not settings.retry_failed_videos and self._failed_cache.is_known_failure(
                video_path, st.st_mtime_ns, settings
            ):
                res = JobResult(
                    file_name=video_path.name,
                    input_path=video_path,
                    output_path=None,
                    relative_dir=rel_dir,
                    resolution=target_res,
                    vmaf="-",
                    crf="-",
                    elapsed=0.0,
                    status="KNOWN_FAILURE",
                    orig_bytes=meta.size_bytes,
                )
                initial_results.append(res)
                if self.cb.on_job_finished:
                    self.cb.on_job_finished(res)
                continue

            # Already-complete output skip check
            if is_encode_complete(
                target_file, meta.duration, meta.size_bytes, settings.verify_incomplete, self.ffprobe_exe
            ):
                existing_bytes = target_file.stat().st_size
                pct_saved = (
                    round((1.0 - (existing_bytes / meta.size_bytes)) * 100.0, 1)
                    if meta.size_bytes > 0
                    else 0.0
                )
                res = JobResult(
                    file_name=video_path.name,
                    input_path=video_path,
                    output_path=target_file,
                    relative_dir=rel_dir,
                    resolution=target_res,
                    vmaf="-",
                    crf="-",
                    elapsed=0.0,
                    status="SKIPPED",
                    orig_bytes=meta.size_bytes,
                    enc_bytes=existing_bytes,
                    percent_saved=pct_saved,
                )
                initial_results.append(res)
                if self.cb.on_job_finished:
                    self.cb.on_job_finished(res)
                continue

            if target_file.exists():
                try:
                    target_file.unlink()
                except OSError:
                    pass

            jobs.append(
                VideoJob(
                    input_path=video_path,
                    output_path=target_file,
                    output_dir=target_file.parent,
                    file_name=video_path.name,
                    relative_dir=rel_dir,
                    work_volume=meta.work_volume,
                    target_resolution=target_res,
                    orig_resolution=meta.resolution,
                    duration=meta.duration,
                    size_bytes=meta.size_bytes,
                    vfilter=vfilter,
                    is_hdr=meta.is_hdr,
                    is_vfr=meta.is_vfr,
                )
            )
            total_work += meta.work_volume

        self._probe_cache.save()

        total_src_bytes = sum(j.size_bytes for j in jobs)
        free_bytes, req_bytes, disk_warn = (
            check_disk_space(output_dir, total_src_bytes, settings.min_size_reduction, settings.min_free_space_ratio)
            if jobs
            else (None, 0, False)
        )

        self._log(
            f"Scan complete: {cache_hits}/{len(candidates)} cached, "
            f"{len(initial_results)} skipped, {len(jobs)} queued.",
            "accent",
        )
        if free_bytes is not None:
            self._log(
                f"Disk check: {format_bytes(free_bytes)} free | worst-case estimated need: {format_bytes(req_bytes)}",
                "warn" if disk_warn else "info",
            )

        return ScanSummary(
            base_dir=base_dir,
            output_dir=output_dir,
            failed_dir=failed_dir,
            session_temp=session_temp,
            log_file=log_file,
            total_scanned=len(candidates),
            cache_hits=cache_hits,
            jobs=jobs,
            initial_results=initial_results,
            total_work_units=total_work,
            free_bytes=free_bytes,
            required_bytes=req_bytes,
            disk_space_warning=disk_warn,
        )

    def run(self, scan_summary: ScanSummary, settings: EncodeSettings) -> BatchSummary:
        """Phase 2: Executes queued jobs in parallel worker slots with live progress & ETA."""
        run_start = time.monotonic()
        results: List[JobResult] = list(scan_summary.initial_results)
        queue: Deque[VideoJob] = deque(scan_summary.jobs)
        seen_paths: Set[str] = {str(j.input_path).lower() for j in scan_summary.jobs}
        for r in scan_summary.initial_results:
            seen_paths.add(str(r.input_path).lower())

        max_workers = max(1, settings.max_concurrent_jobs)
        free_slots: Deque[int] = deque(range(1, max_workers + 1))
        active: Dict[Future, tuple[int, VideoJob]] = {}

        total_count = len(scan_summary.jobs)
        total_work = scan_summary.total_work_units
        dispatched = 0
        completed = 0
        completed_work = 0.0
        speed_work = 0.0
        speed_time = 0.0

        self._log(f"PHASE 2: Encoding ({max_workers} concurrent slot(s))...", "accent")

        try:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                while (queue or active) and not self.stop_event.is_set():
                    # Dispatch into available slots
                    while queue and free_slots and not self.stop_event.is_set():
                        if dispatched > 0 and settings.cooldown_seconds > 0:
                            self._log(f"[WAIT] Cooldown for {settings.cooldown_seconds}s...", "info")
                            if self.stop_event.wait(settings.cooldown_seconds):
                                break

                        job = queue.popleft()
                        slot = free_slots.popleft()
                        dispatched += 1

                        scale_note = (
                            f" ({job.orig_resolution} -> {job.target_resolution})"
                            if job.orig_resolution != job.target_resolution
                            else f" ({job.target_resolution})"
                        )
                        mode_note = (
                            f"Manual CRF {settings.manual_crf_value}"
                            if settings.manual_crf_mode
                            else ("Target Size" if settings.target_size_mode else f"VMAF {settings.base_vmaf}")
                        )
                        self._log(
                            f"[SLOT {slot}] Started ({dispatched}/{total_count}): {job.file_name}{scale_note} [{mode_note}]",
                            "accent",
                        )

                        def make_live_cb(fname: str) -> Callable[[int, str], None]:
                            def _cb(s_id: int, line: str) -> None:
                                if self.cb.on_slot_status:
                                    self.cb.on_slot_status(s_id, fname, line)
                            return _cb

                        def make_debug_cb() -> Callable[[int, str], None]:
                            def _cb(s_id: int, line: str) -> None:
                                if self.cb.on_debug_output:
                                    self.cb.on_debug_output(s_id, line)
                            return _cb

                        fut = pool.submit(
                            run_single_video_job,
                            job,
                            slot,
                            self.ab_av1_exe,
                            scan_summary.session_temp,
                            settings,
                            self.tracker,
                            self.stop_event,
                            make_live_cb(job.file_name),
                            make_debug_cb(),
                        )
                        active[fut] = (slot, job)

                    if not active:
                        break

                    # Poll completed futures
                    done_futs = [f for f in active if f.done()]
                    if not done_futs:
                        time.sleep(0.25)
                        continue

                    for fut in done_futs:
                        slot, job = active.pop(fut)
                        free_slots.append(slot)
                        completed += 1

                        try:
                            res = fut.result()
                        except Exception as exc:
                            res = JobResult(
                                file_name=job.file_name,
                                input_path=job.input_path,
                                output_path=None,
                                relative_dir=job.relative_dir,
                                resolution=job.target_resolution,
                                vmaf="-",
                                crf="-",
                                elapsed=0.0,
                                status="FAILED",
                                orig_bytes=job.size_bytes,
                                encode_diag=f"Worker exception: {exc}",
                                exit_code=-1,
                            )

                        self._handle_job_result(slot, job, res, scan_summary, settings)
                        results.append(res)
                        if self.cb.on_job_finished:
                            self.cb.on_job_finished(res)
                        if self.cb.on_slot_status:
                            self.cb.on_slot_status(slot, "-", "Idle")

                        completed_work += job.work_volume
                        if res.status == "SUCCESS":
                            speed_work += job.work_volume
                            speed_time += res.elapsed

                        # Compute work-weighted progress and ETA
                        elapsed_wall = time.monotonic() - run_start
                        pct = round((completed_work / total_work) * 100.0, 1) if total_work > 0 else 100.0
                        pct = min(100.0, max(0.0, pct))
                        remaining_work = max(0.0, total_work - completed_work)

                        if completed >= total_count and not queue:
                            eta_str = "00:00:00"
                            pct = 100.0
                        elif remaining_work > 0 and speed_work > 0:
                            eta_sec = (speed_time / speed_work) * remaining_work
                            eta_str = format_duration(eta_sec)
                        else:
                            eta_str = "Calculating..."

                        if self.cb.on_progress:
                            self.cb.on_progress(pct, completed, total_count, eta_str, elapsed_wall)

                        # Dynamic mid-run watcher
                        if settings.watch_for_new_files and not self.stop_event.is_set():
                            added = self._watch_for_new_files(
                                scan_summary, settings, seen_paths, queue
                            )
                            for new_job in added:
                                total_count += 1
                                total_work += new_job.work_volume

                # Wait briefly for any cancelled futures to finish cleanup
                for fut in list(active.keys()):
                    try:
                        fut.result(timeout=5.0)
                    except Exception:
                        pass
        finally:
            if self._probe_cache:
                self._probe_cache.save()
            if self._failed_cache:
                self._failed_cache.save()

        return self._build_summary(results, time.monotonic() - run_start, scan_summary.log_file)

    def _handle_job_result(
        self,
        slot: int,
        job: VideoJob,
        res: JobResult,
        scan_summary: ScanSummary,
        settings: EncodeSettings,
    ) -> None:
        time_str = format_duration(res.elapsed)
        try:
            mtime_ns = job.input_path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0

        if res.status == "SUCCESS":
            self._log(
                f"[SLOT {slot}] [DONE] {res.file_name} in {time_str} | "
                f"{format_bytes(res.orig_bytes)} -> {format_bytes(res.enc_bytes)} "
                f"({res.percent_saved}% saved) | CRF {res.crf} @ VMAF {res.vmaf}",
                "ok",
            )
            self._append_csv(scan_summary.log_file, res)
            if self._failed_cache:
                self._failed_cache.remove(job.input_path)
            if settings.copy_failed_files:
                self._cleanup_failed_copy(scan_summary.failed_dir, job)
                if settings.manual_crf_mode:
                    manual_failed_dir = scan_summary.base_dir / f"{FAILED_FOLDER_NAME}_crf_{settings.manual_crf_value}"
                    self._cleanup_failed_copy(manual_failed_dir, job)

        elif res.status == "CANCELLED":
            self._log(f"[SLOT {slot}] [CANCELLED] {res.file_name}", "warn")

        elif res.status == "TIMEOUT":
            self._log(f"[SLOT {slot}] [FAIL] {res.file_name} timed out.", "err")
            self._append_csv(scan_summary.log_file, res)
            self._copy_to_failed_folder(scan_summary.base_dir, job, settings)

        elif res.status in ("SEARCH_FAILED", "SIZE_LIMIT_EXCEEDED"):
            reason = (
                f"exceeded size reduction limit at CRF {res.crf}"
                if res.status == "SIZE_LIMIT_EXCEEDED"
                else "could not find a suitable CRF within VMAF/size limits"
            )
            self._log(f"[SLOT {slot}] [FAIL] {res.file_name} {reason}.", "err")
            self._append_csv(scan_summary.log_file, res)
            if self._failed_cache:
                self._failed_cache.record_failure(job.input_path, mtime_ns, settings)
            self._copy_to_failed_folder(scan_summary.base_dir, job, settings)

        else:
            self._log(f"[SLOT {slot}] [FAIL] {res.file_name} encode error (exit {res.exit_code}).", "err")
            self._log_diag_tail(res.encode_diag, res.file_name, settings.diagnostic_lines)
            self._append_csv(scan_summary.log_file, res)
            self._copy_to_failed_folder(scan_summary.base_dir, job, settings)

    def _log_diag_tail(self, output: str, label: str, max_lines: int) -> None:
        lines = [ln for ln in output.splitlines() if ln.strip()]
        if not lines:
            self._log(f"    (no diagnostic output captured for {label})", "err")
            return
        tail = lines[-max_lines:]
        self._log(f"    --- Diagnostic tail ({label}, last {len(tail)} line(s)) ---", "warn")
        for ln in tail:
            self._log(f"    | {ln}", "err")

    def _copy_to_failed_folder(self, base_dir: Path, job: VideoJob, settings: EncodeSettings) -> None:
        if not settings.copy_failed_files:
            return
        folder_name = (
            f"{FAILED_FOLDER_NAME}_crf_{settings.manual_crf_value}"
            if settings.manual_crf_mode
            else FAILED_FOLDER_NAME
        )
        dest_dir = base_dir / folder_name / job.relative_dir if job.relative_dir else base_dir / folder_name
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(job.input_path, dest_dir / job.file_name)
            rel_display = str(Path(folder_name) / job.relative_dir) if job.relative_dir else folder_name
            self._log(f"  -> Copied failed original to: {rel_display}", "info")
        except OSError as exc:
            self._log(f"  -> Failed to copy to {folder_name}: {exc}", "err")

    def _cleanup_failed_copy(self, failed_dir: Path, job: VideoJob) -> None:
        target = (failed_dir / job.relative_dir / job.file_name) if job.relative_dir else (failed_dir / job.file_name)
        if target.exists():
            try:
                target.unlink()
                self._log(f"  -> Cleaned up previously failed copy from {FAILED_FOLDER_NAME}", "info")
            except OSError:
                pass

    def _watch_for_new_files(
        self,
        scan_summary: ScanSummary,
        settings: EncodeSettings,
        seen_paths: Set[str],
        queue: Deque[VideoJob],
    ) -> List[VideoJob]:
        added: List[VideoJob] = []
        latest = scan_candidate_videos(scan_summary.base_dir, OUTPUT_FOLDER_NAME, FAILED_FOLDER_NAME)
        for video_path in latest:
            key = str(video_path).lower()
            if key in seen_paths:
                continue
            seen_paths.add(key)

            target_file = get_output_path(scan_summary.base_dir, scan_summary.output_dir, video_path)
            if target_file.exists():
                continue

            try:
                st = video_path.stat()
            except OSError:
                continue

            meta = probe_video_metadata(video_path, self.ffprobe_exe)
            if self._probe_cache:
                self._probe_cache.put(video_path, st.st_mtime_ns, st.st_size, meta)
            vfilter, target_res = build_vfilter(meta, settings.max_resolution, settings.force_cfr)
            rel_dir = get_rel_dir(scan_summary.base_dir, video_path.parent)

            new_job = VideoJob(
                input_path=video_path,
                output_path=target_file,
                output_dir=target_file.parent,
                file_name=video_path.name,
                relative_dir=rel_dir,
                work_volume=meta.work_volume,
                target_resolution=target_res,
                orig_resolution=meta.resolution,
                duration=meta.duration,
                size_bytes=meta.size_bytes,
                vfilter=vfilter,
                is_hdr=meta.is_hdr,
                is_vfr=meta.is_vfr,
            )
            queue.append(new_job)
            added.append(new_job)
            self._log(f"[NEW] Added dynamic file target: {video_path.name}", "accent")

        return added

    def _ensure_log_header(self, log_file: Path) -> None:
        if not log_file.exists():
            try:
                with log_file.open("w", newline="", encoding="utf-8") as fh:
                    writer = csv.writer(fh)
                    writer.writerow([
                        "Timestamp", "FileName", "Resolution", "FinalVMAF", "FoundCRF",
                        "TotalTime_Sec", "Status", "OriginalBytes", "EncodedBytes", "PercentSaved",
                    ])
            except OSError:
                pass

    def _append_csv(self, log_file: Path, res: JobResult) -> None:
        try:
            pct_str = str(res.percent_saved) if res.orig_bytes > 0 and res.enc_bytes > 0 else ""
            with log_file.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow([
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    res.file_name,
                    res.resolution,
                    res.vmaf,
                    res.crf,
                    res.elapsed,
                    res.status,
                    res.orig_bytes,
                    res.enc_bytes,
                    pct_str,
                ])
        except OSError:
            pass

    def _build_summary(self, results: List[JobResult], wall_sec: float, log_file: Path) -> BatchSummary:
        succeeded = sum(1 for r in results if r.status == "SUCCESS")
        skipped = sum(1 for r in results if r.status in ("SKIPPED", "KNOWN_FAILURE"))
        failed = sum(1 for r in results if r.status in ("FAILED", "SEARCH_FAILED", "SIZE_LIMIT_EXCEEDED"))
        timed_out = sum(1 for r in results if r.status == "TIMEOUT")
        cancelled = sum(1 for r in results if r.status == "CANCELLED")

        orig_sum = sum(r.orig_bytes for r in results if r.status == "SUCCESS")
        enc_sum = sum(r.enc_bytes for r in results if r.status == "SUCCESS")
        saved_bytes = max(0, orig_sum - enc_sum)
        saved_pct = round((saved_bytes / orig_sum) * 100.0, 1) if orig_sum > 0 else 0.0

        return BatchSummary(
            results=results,
            succeeded=succeeded,
            skipped=skipped,
            failed=failed,
            timed_out=timed_out,
            cancelled=cancelled,
            total_wall_sec=round(wall_sec, 2),
            total_orig_bytes=orig_sum,
            total_enc_bytes=enc_sum,
            total_saved_bytes=saved_bytes,
            total_saved_pct=saved_pct,
            log_file=log_file,
            was_cancelled=self.stop_event.is_set(),
        )