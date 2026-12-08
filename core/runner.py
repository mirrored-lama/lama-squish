"""Subprocess runner for ab-av1 with live line streaming and safe process-tree cancellation."""

from __future__ import annotations

import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Set

from core.media import copy_file_timestamps
from core.models import EncodeSettings, JobResult, VideoJob

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
try:
    from winpty import PtyProcess as _WinPtyProcess  # type: ignore

    HAS_WINPTY = sys.platform == "win32"
except ImportError:
    _WinPtyProcess = None
    HAS_WINPTY = False

_ENCODE_CRF_RE = re.compile(r"--crf\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
_CRF_RE = re.compile(r"crf\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
_PRED_PCT_RE = re.compile(r"predicted.*?size.*?\((\d+(?:\.\d+)?)%\)", re.IGNORECASE)
_VMAF_RE = re.compile(r"VMAF[\s:]+([\d.]+)", re.IGNORECASE)
_CURSOR_MOVE_RE = re.compile(r"\x1b\[(?:\d*;?\d*[Hf]|\d*G)")
_ANSI_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-9;?]*[A-Za-z]|[@-Z\\-_])")


@dataclass
class ProcessResult:
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    cancelled: bool


class ProcessTracker:
    """Thread-safe registry of active child PIDs for clean process-tree termination."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pids: Set[int] = set()

    def register(self, pid: int) -> None:
        with self._lock:
            self._pids.add(pid)

    def unregister(self, pid: int) -> None:
        with self._lock:
            self._pids.discard(pid)

    def kill_pid(self, pid: int) -> None:
        _kill_process_tree(pid)
        self.unregister(pid)

    def kill_all(self) -> None:
        with self._lock:
            pids = list(self._pids)
            self._pids.clear()
        for pid in pids:
            _kill_process_tree(pid)


def _kill_process_tree(pid: int) -> None:
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _read_stream_chunks(
    stream,
    collected_lines: List[str],
    on_line: Optional[Callable[[str], None]] = None,
) -> None:
    """Reads bytes/chars incrementally, splitting on both \\n and \\r for live progress bars."""
    buf: List[str] = []
    try:
        while True:
            ch = stream.read(1)
            if not ch:
                break
            if ch in ("\r", "\n"):
                if buf:
                    line = _ANSI_RE.sub("", "".join(buf)).strip()
                    buf.clear()
                    if line:
                        collected_lines.append(line)
                        if on_line:
                            on_line(line)
            else:
                buf.append(ch)
        if buf:
            line = _ANSI_RE.sub("", "".join(buf)).strip()
            if line:
                collected_lines.append(line)
                if on_line:
                    on_line(line)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _invoke_ab_av1_pty(
    full_cmd: List[str],
    env: dict,
    timeout_sec: int,
    tracker: ProcessTracker,
    stop_event: threading.Event,
    on_stderr: Callable[[str], None],
    on_debug_line: Optional[Callable[[str], None]],
) -> ProcessResult:
    """Runs ab-av1 inside a hidden Windows ConPTY so indicatif emits live sub-second progress."""
    collected: List[str] = []
    timed_out = False
    cancelled = False
    exit_code = -1

    try:
        proc = _WinPtyProcess.spawn(full_cmd, env=env, dimensions=(24, 160))
    except Exception as exc:
        return ProcessResult("", f"Failed to start ab-av1 via ConPTY: {exc}", -1, False, False)

    tracker.register(proc.pid)

    def _read_pty() -> None:
        buf = ""
        try:
            while True:
                try:
                    chunk = proc.read(4096)
                except EOFError:
                    break
                if not chunk:
                    break
                buf += _CURSOR_MOVE_RE.sub("\n", chunk)
                while "\r" in buf or "\n" in buf:
                    idx_r = buf.find("\r")
                    idx_n = buf.find("\n")
                    if idx_r == -1:
                        split_at = idx_n
                    elif idx_n == -1:
                        split_at = idx_r
                    else:
                        split_at = min(idx_r, idx_n)
                    raw_line = buf[:split_at]
                    buf = buf[split_at + 1 :]
                    line = _ANSI_RE.sub("", raw_line).strip()
                    if line:
                        collected.append(line)
                        on_stderr(line)
            if buf:
                line = _ANSI_RE.sub("", buf).strip()
                if line:
                    collected.append(line)
                    on_stderr(line)
        except Exception:
            pass

    t_reader = threading.Thread(target=_read_pty, daemon=True)
    t_reader.start()

    start_ts = time.monotonic()
    try:
        while proc.isalive():
            if stop_event.is_set():
                cancelled = True
                tracker.kill_pid(proc.pid)
                break
            if timeout_sec > 0 and (time.monotonic() - start_ts) >= timeout_sec:
                timed_out = True
                tracker.kill_pid(proc.pid)
                break
            time.sleep(0.15)
        t_reader.join(timeout=2.0)
        raw_exit = proc.exitstatus if proc.exitstatus is not None else 0
        exit_code = -999 if timed_out else (-998 if cancelled else int(raw_exit))
    finally:
        tracker.unregister(proc.pid)
        try:
            proc.close(force=True)
        except Exception:
            pass

    combined_text = "\n".join(collected)
    if timed_out:
        combined_text += f"\n[SCRIPT] Process killed after exceeding {timeout_sec}s timeout."
    if cancelled:
        combined_text += "\n[SCRIPT] Process cancelled by user."
    if on_debug_line:
        on_debug_line(f"[EXIT] code={exit_code}")

    return ProcessResult(combined_text, combined_text, exit_code, timed_out, cancelled)


def _invoke_ab_av1_posix_pty(
    full_cmd: List[str],
    env: dict,
    timeout_sec: int,
    tracker: ProcessTracker,
    stop_event: threading.Event,
    on_stderr: Callable[[str], None],
    on_debug_line: Optional[Callable[[str], None]],
) -> ProcessResult:
    """Runs ab-av1 inside a POSIX PTY (Linux/macOS stdlib) for live sub-second progress."""
    import fcntl
    import pty
    import struct
    import termios

    collected: List[str] = []
    timed_out = False
    cancelled = False
    exit_code = -1

    master_fd, slave_fd = pty.openpty()
    try:
        # Set virtual terminal size to 24 rows x 160 cols so indicatif bars do not wrap
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 160, 0, 0))
    except OSError:
        pass

    try:
        proc = subprocess.Popen(
            full_cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        os.close(master_fd)
        os.close(slave_fd)
        return ProcessResult("", f"Failed to start ab-av1 via PTY: {exc}", -1, False, False)

    os.close(slave_fd)
    tracker.register(proc.pid)

    def _read_fd() -> None:
        buf = ""
        try:
            while True:
                try:
                    raw = os.read(master_fd, 4096)
                except OSError:
                    break
                if not raw:
                    break
                buf += raw.decode("utf-8", errors="replace")
                while "\r" in buf or "\n" in buf:
                    idx_r = buf.find("\r")
                    idx_n = buf.find("\n")
                    if idx_r == -1:
                        split_at = idx_n
                    elif idx_n == -1:
                        split_at = idx_r
                    else:
                        split_at = min(idx_r, idx_n)
                    raw_line = buf[:split_at]
                    buf = buf[split_at + 1 :]
                    line = _ANSI_RE.sub("", raw_line).strip()
                    if line:
                        collected.append(line)
                        on_stderr(line)
            if buf:
                line = _ANSI_RE.sub("", buf).strip()
                if line:
                    collected.append(line)
                    on_stderr(line)
        finally:
            try:
                os.close(master_fd)
            except OSError:
                pass

    t_reader = threading.Thread(target=_read_fd, daemon=True)
    t_reader.start()

    start_ts = time.monotonic()
    try:
        while proc.poll() is None:
            if stop_event.is_set():
                cancelled = True
                tracker.kill_pid(proc.pid)
                break
            if timeout_sec > 0 and (time.monotonic() - start_ts) >= timeout_sec:
                timed_out = True
                tracker.kill_pid(proc.pid)
                break
            time.sleep(0.15)
        exit_code = -999 if timed_out else (-998 if cancelled else (proc.returncode or 0))
    finally:
        tracker.unregister(proc.pid)
        t_reader.join(timeout=2.0)

    combined_text = "\n".join(collected)
    if timed_out:
        combined_text += f"\n[SCRIPT] Process killed after exceeding {timeout_sec}s timeout."
    if cancelled:
        combined_text += "\n[SCRIPT] Process cancelled by user."
    if on_debug_line:
        on_debug_line(f"[EXIT] code={exit_code}")

    return ProcessResult(combined_text, combined_text, exit_code, timed_out, cancelled)


def invoke_ab_av1(
    ab_av1_exe: str,
    args: List[str],
    timeout_sec: int,
    session_temp: Path,
    tracker: ProcessTracker,
    stop_event: threading.Event,
    on_live_line: Optional[Callable[[str], None]] = None,
    on_debug_line: Optional[Callable[[str], None]] = None,
) -> ProcessResult:
    """Executes ab-av1 (via ConPTY on Windows if pywinpty installed, POSIX PTY on Linux/macOS, else pipes)."""
    env = os.environ.copy()
    env["TEMP"] = str(session_temp)
    env["TMP"] = str(session_temp)
    env["TMPDIR"] = str(session_temp)
    tool_dir = str(Path(ab_av1_exe).resolve().parent)
    env["PATH"] = tool_dir + os.pathsep + env.get("PATH", "")

    full_cmd = [ab_av1_exe] + args
    if on_debug_line:
        cmd_str = subprocess.list2cmdline(full_cmd) if sys.platform == "win32" else shlex.join(full_cmd)
        on_debug_line(f"$ {cmd_str}")

    stdout_lines: List[str] = []
    stderr_lines: List[str] = []
    timed_out = False
    cancelled = False
    exit_code = -1
    last_bar_debug = [0.0]

    def _on_stdout(line: str) -> None:
        if on_debug_line:
            on_debug_line(f"[OUT] {line}")

    def _on_stderr(line: str) -> None:
        if on_live_line:
            on_live_line(line)
        if on_debug_line:
            is_bar = "###" in line or "---" in line
            now = time.monotonic()
            if not is_bar or (now - last_bar_debug[0]) >= 2.0:
                if is_bar:
                    last_bar_debug[0] = now
                on_debug_line(line)

    if HAS_WINPTY and _WinPtyProcess is not None:
        if on_debug_line:
            on_debug_line("[MODE] ConPTY (pywinpty)")
        return _invoke_ab_av1_pty(
            full_cmd, env, timeout_sec, tracker, stop_event, _on_stderr, on_debug_line
        )
    if sys.platform != "win32":
        if on_debug_line:
            on_debug_line("[MODE] POSIX PTY")
        return _invoke_ab_av1_posix_pty(
            full_cmd, env, timeout_sec, tracker, stop_event, _on_stderr, on_debug_line
        )
    if on_debug_line:
        on_debug_line("[MODE] Pipe (install 'pywinpty' for live sub-second progress bars)")

    popen_kwargs = dict(
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=0,
        env=env,
    )
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = _CREATE_NO_WINDOW
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(full_cmd, **popen_kwargs)
    except OSError as exc:
        return ProcessResult("", f"Failed to start ab-av1: {exc}", -1, False, False)

    tracker.register(proc.pid)
    t_out = threading.Thread(
        target=_read_stream_chunks, args=(proc.stdout, stdout_lines, _on_stdout), daemon=True
    )
    t_err = threading.Thread(
        target=_read_stream_chunks, args=(proc.stderr, stderr_lines, _on_stderr), daemon=True
    )
    t_out.start()
    t_err.start()

    start_ts = time.monotonic()
    try:
        while proc.poll() is None:
            if stop_event.is_set():
                cancelled = True
                tracker.kill_pid(proc.pid)
                break
            if timeout_sec > 0 and (time.monotonic() - start_ts) >= timeout_sec:
                timed_out = True
                tracker.kill_pid(proc.pid)
                break
            time.sleep(0.2)
        exit_code = -999 if timed_out else (-998 if cancelled else (proc.returncode or 0))
    finally:
        tracker.unregister(proc.pid)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

    stdout_text = "\n".join(stdout_lines)
    stderr_text = "\n".join(stderr_lines)
    if timed_out:
        stderr_text += f"\n[SCRIPT] Process killed after exceeding {timeout_sec}s timeout."
    if cancelled:
        stderr_text += "\n[SCRIPT] Process cancelled by user."
    if on_debug_line:
        on_debug_line(f"[EXIT] code={exit_code}")

    return ProcessResult(stdout_text, stderr_text, exit_code, timed_out, cancelled)


def calculate_sample_duration(video_duration: float, configured_sample_sec: int) -> int:
    """Auto-scales sample duration (8% bounded 4..60s) or caps manual duration at 50%."""
    if configured_sample_sec <= 0:
        return int(math.floor(min(60.0, max(4.0, video_duration * 0.08))))
    return int(math.floor(min(float(configured_sample_sec), max(2.0, video_duration * 0.5))))


def run_single_video_job(
    job: VideoJob,
    slot_id: int,
    ab_av1_exe: str,
    session_temp: Path,
    settings: EncodeSettings,
    tracker: ProcessTracker,
    stop_event: threading.Event,
    on_live_line: Optional[Callable[[int, str], None]] = None,
    on_debug_line: Optional[Callable[[int, str], None]] = None,
) -> JobResult:
    """Executes CRF search (or manual sample prediction) + final AV1 encode for one video."""
    job_start = time.monotonic()
    job_temp = session_temp / f"job_{uuid.uuid4().hex}"
    job_temp.mkdir(parents=True, exist_ok=True)
    job.output_dir.mkdir(parents=True, exist_ok=True)

    sample_dur = calculate_sample_duration(job.duration, settings.sample_duration)
    max_pct = settings.max_encoded_percent

    def emit(msg: str) -> None:
        if on_live_line:
            on_live_line(slot_id, msg)

    def emit_debug(msg: str) -> None:
        if on_debug_line:
            on_debug_line(slot_id, msg)

    found_crf = "Error"
    current_vmaf: str = str(settings.base_vmaf)
    predicted_pct = -1.0
    search_diag = ""
    encode_diag = ""
    encode_exit = -1
    status = "SUCCESS"
    enc_bytes = 0
    was_timed_out = False
    was_cancelled = False

    try:
        # --------------------------------------------------------
        # STEP 1: Determine CRF (Manual / Target Size / VMAF Search)
        # --------------------------------------------------------
        if settings.manual_crf_mode:
            emit(f"Manual Mode: predicting size/VMAF at CRF {settings.manual_crf_value}...")
            sample_args = [
                "sample-encode",
                "--input", str(job.input_path),
                "--preset", str(settings.preset),
                "--crf", str(settings.manual_crf_value),
                "--temp-dir", str(job_temp),
            ]
            if job.vfilter:
                sample_args.extend(["--vfilter", job.vfilter])
            if settings.n_subsample > 1:
                sample_args.extend(["--vmaf", f"n_subsample={settings.n_subsample}"])
            if settings.vmaf_fps > 0:
                sample_args.extend(["--vmaf-fps", str(settings.vmaf_fps)])
            if sample_dur != 20:
                sample_args.extend(["--sample-duration", f"{sample_dur}s"])

            res = invoke_ab_av1(
                ab_av1_exe, sample_args, settings.search_timeout_sec, session_temp, tracker, stop_event, emit, emit_debug
            )
            combined = f"{res.stdout}\n{res.stderr}"
            search_diag = combined

            if res.cancelled:
                was_cancelled = True
            elif res.timed_out:
                was_timed_out = True
            else:
                pct_m = _PRED_PCT_RE.search(combined)
                if pct_m:
                    predicted_pct = float(pct_m.group(1))
                vmaf_m = _VMAF_RE.search(combined)
                pred_vmaf = str(round(float(vmaf_m.group(1)), 1)) if vmaf_m else "Manual"
                current_vmaf = pred_vmaf

                if predicted_pct >= 0 and predicted_pct > max_pct:
                    emit(f"Predicted size ({predicted_pct}%) exceeds limit ({max_pct}%). Aborting.")
                    found_crf = "Error"
                else:
                    found_crf = str(settings.manual_crf_value)
                    if predicted_pct >= 0:
                        emit(f"Predicted size {predicted_pct}% (VMAF ~{pred_vmaf}) passes limit.")

        elif settings.target_size_mode:
            emit(f"Target Size Mode: searching best CRF within {max_pct}% size limit...")
            search_args = [
                "crf-search",
                "--input", str(job.input_path),
                "--preset", str(settings.preset),
                "--min-vmaf", "40",
                "--temp-dir", str(job_temp),
                "--max-encoded-percent", str(max_pct),
            ]
            if job.vfilter:
                search_args.extend(["--vfilter", job.vfilter])
            if settings.n_subsample > 1:
                search_args.extend(["--vmaf", f"n_subsample={settings.n_subsample}"])
            if settings.vmaf_fps > 0:
                search_args.extend(["--vmaf-fps", str(settings.vmaf_fps)])
            if sample_dur != 20:
                search_args.extend(["--sample-duration", f"{sample_dur}s"])

            res = invoke_ab_av1(
                ab_av1_exe, search_args, settings.search_timeout_sec, session_temp, tracker, stop_event, emit, emit_debug
            )
            combined = f"{res.stdout}\n{res.stderr}"
            search_diag = combined

            if res.cancelled:
                was_cancelled = True
            elif res.timed_out:
                was_timed_out = True
            else:
                matches = (
                    (_ENCODE_CRF_RE.findall(combined) or _CRF_RE.findall(res.stdout))
                    if res.exit_code == 0
                    else []
                )
                if matches:
                    found_crf = matches[-1]
                    current_vmaf = "Auto"
                    pct_m = _PRED_PCT_RE.search(combined)
                    if pct_m:
                        predicted_pct = float(pct_m.group(1))
                    emit(f"Found CRF {found_crf} for target size.")
                else:
                    emit("No CRF met target size reduction limit.")

        else:
            # Standard VMAF Auto-Descending Mode
            vmaf_target = int(settings.base_vmaf)
            while vmaf_target >= settings.min_vmaf:
                if stop_event.is_set():
                    was_cancelled = True
                    break

                emit(f"Searching CRF for VMAF {vmaf_target}...")
                search_args = [
                    "crf-search",
                    "--input", str(job.input_path),
                    "--preset", str(settings.preset),
                    "--min-vmaf", str(vmaf_target),
                    "--temp-dir", str(job_temp),
                    "--max-encoded-percent", str(max_pct),
                ]
                if job.vfilter:
                    search_args.extend(["--vfilter", job.vfilter])
                if settings.n_subsample > 1:
                    search_args.extend(["--vmaf", f"n_subsample={settings.n_subsample}"])
                if settings.vmaf_fps > 0:
                    search_args.extend(["--vmaf-fps", str(settings.vmaf_fps)])
                if sample_dur != 20:
                    search_args.extend(["--sample-duration", f"{sample_dur}s"])

                res = invoke_ab_av1(
                    ab_av1_exe, search_args, settings.search_timeout_sec, session_temp, tracker, stop_event, emit, emit_debug
                )
                combined = f"{res.stdout}\n{res.stderr}"
                search_diag = combined

                if res.cancelled:
                    was_cancelled = True
                    break
                if res.timed_out:
                    was_timed_out = True
                    break

                matches = (
                    (_ENCODE_CRF_RE.findall(combined) or _CRF_RE.findall(res.stdout))
                    if res.exit_code == 0
                    else []
                )
                if matches:
                    found_crf = matches[-1]
                    current_vmaf = str(vmaf_target)
                    pct_m = _PRED_PCT_RE.search(combined)
                    if pct_m:
                        predicted_pct = float(pct_m.group(1))
                        emit(f"Found CRF {found_crf} | Predicted ~{predicted_pct}% of original.")
                    else:
                        emit(f"Found CRF {found_crf}.")
                    break

                emit(f"No suitable CRF at VMAF {vmaf_target} (exit {res.exit_code}). Stepping down...")
                vmaf_target -= max(1, settings.vmaf_step)

        # --------------------------------------------------------
        # STEP 2: Final Encode
        # --------------------------------------------------------
        crf_valid = False
        if found_crf and found_crf != "Error":
            try:
                float(found_crf)
                crf_valid = True
            except ValueError:
                crf_valid = False

        if was_cancelled:
            status = "CANCELLED"
            current_vmaf = "-"
        elif was_timed_out:
            status = "TIMEOUT"
            encode_diag = search_diag
        elif not crf_valid:
            status = "SEARCH_FAILED"
            current_vmaf = "Not Found"
            encode_diag = search_diag
        else:
            emit(f"Encoding at CRF {found_crf} (preset {settings.preset}, lp={settings.svt_threads})...")
            encode_args = [
                "encode",
                "--input", str(job.input_path),
                "--output", str(job.output_path),
                "--crf", str(found_crf),
                "--preset", str(settings.preset),
                "--svt", f"lp={settings.svt_threads}",
            ]
            if job.vfilter:
                encode_args.extend(["--vfilter", job.vfilter])

            enc_res = invoke_ab_av1(
                ab_av1_exe, encode_args, settings.encode_timeout_sec, session_temp, tracker, stop_event, emit, emit_debug
            )
            encode_exit = enc_res.exit_code
            encode_diag = f"{enc_res.stdout}\n{enc_res.stderr}".strip()

            if enc_res.cancelled:
                status = "CANCELLED"
                if job.output_path.exists():
                    try:
                        job.output_path.unlink()
                    except OSError:
                        pass
            elif enc_res.timed_out:
                status = "TIMEOUT"
                if job.output_path.exists():
                    try:
                        job.output_path.unlink()
                    except OSError:
                        pass
            elif encode_exit == 0 and job.output_path.exists():
                enc_bytes = job.output_path.stat().st_size
                max_bytes = int(job.size_bytes * (max_pct / 100.0))
                if job.size_bytes > 0 and enc_bytes > max_bytes:
                    status = "SIZE_LIMIT_EXCEEDED"
                    encode_diag += (
                        f"\n[ERROR] Encoded size ({enc_bytes} bytes) exceeded limit ({max_bytes} bytes)."
                    )
                    try:
                        job.output_path.unlink()
                    except OSError:
                        pass
                    enc_bytes = 0
                else:
                    if settings.preserve_timestamps:
                        copy_file_timestamps(job.input_path, job.output_path)
            else:
                status = "FAILED"

    finally:
        shutil.rmtree(job_temp, ignore_errors=True)

    elapsed = round(time.monotonic() - job_start, 2)
    pct_saved = (
        round((1.0 - (enc_bytes / job.size_bytes)) * 100.0, 1)
        if job.size_bytes > 0 and enc_bytes > 0
        else 0.0
    )

    return JobResult(
        file_name=job.file_name,
        input_path=job.input_path,
        output_path=job.output_path if status == "SUCCESS" else None,
        relative_dir=job.relative_dir,
        resolution=job.target_resolution,
        vmaf=current_vmaf,
        crf=found_crf if status != "CANCELLED" else "-",
        elapsed=elapsed,
        status=status,
        orig_bytes=job.size_bytes,
        enc_bytes=enc_bytes,
        percent_saved=pct_saved,
        predicted_pct=predicted_pct,
        search_diag=search_diag,
        encode_diag=encode_diag,
        exit_code=encode_exit,
    )