"""Media scanning, ffprobe inspection, filter building, and OS file helpers."""

from __future__ import annotations

import ctypes
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from core.models import VideoMetadata

VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mkv", ".webm", ".avi", ".mov", ".wmv", ".flv", ".f4v",
    ".ts", ".mts", ".m2ts", ".m2t", ".mpg", ".mpeg", ".mpe", ".m1v", ".m2v",
    ".mpv", ".vob", ".vro", ".3gp", ".3g2", ".asf", ".ogv", ".ogg", ".ogm",
    ".rm", ".rmvb", ".divx", ".mxf", ".wtv", ".dvr-ms",
}

KEEP_CONTAINER_EXTENSIONS = {".mp4", ".mkv", ".webm"}
_HDR_TRANSFER_RE = re.compile(r"smpte2084|arib-std-b67", re.IGNORECASE)
_HDR_PRIMARIES_RE = re.compile(r"bt2020", re.IGNORECASE)
_FPS_FRAC_RE = re.compile(r"^(\d+)/(\d+)$")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_bytes(num_bytes: float) -> str:
    if num_bytes <= 0:
        return "-"
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} GB"
    return f"{num_bytes / (1024 ** 2):.1f} MB"


def _find_binary(app_dir: Path, base_name: str) -> Optional[str]:
    """Searches conventional local folders (bin/, tools/, essential/, root) then PATH."""
    exe_name = f"{base_name}.exe" if sys.platform == "win32" else base_name
    for sub in ("bin", "tools", "essential", ""):
        candidate = (app_dir / sub / exe_name) if sub else (app_dir / exe_name)
        if candidate.is_file():
            return str(candidate)
    return shutil.which(base_name)


def find_tools(app_dir: Path) -> Tuple[Optional[str], Optional[str], List[str]]:
    """Locate ab-av1 and ffprobe. Returns (ab_av1_path, ffprobe_path, missing_list)."""
    missing: List[str] = []
    suffix = ".exe" if sys.platform == "win32" else ""

    ab_av1_exe = _find_binary(app_dir, "ab-av1")
    if not ab_av1_exe:
        missing.append(f"ab-av1{suffix} (place in '{app_dir / 'bin'}' or on PATH)")

    ffprobe_exe = _find_binary(app_dir, "ffprobe")
    if not ffprobe_exe:
        missing.append(f"ffprobe{suffix} (place in '{app_dir / 'bin'}' or on PATH)")

    return ab_av1_exe, ffprobe_exe, missing


def get_rel_dir(base_dir: Path, file_dir: Path) -> str:
    """Returns relative subfolder path (empty string if directly inside base_dir)."""
    try:
        rel = file_dir.resolve().relative_to(base_dir.resolve())
        rel_str = str(rel)
        return "" if rel_str == "." else rel_str
    except ValueError:
        return ""


def get_output_path(base_dir: Path, output_dir: Path, video_path: Path) -> Path:
    """Determines destination output path, preserving folder structure and safe container."""
    rel_dir = get_rel_dir(base_dir, video_path.parent)
    target_folder = output_dir / rel_dir if rel_dir else output_dir
    ext = video_path.suffix.lower()
    out_ext = ext if ext in KEEP_CONTAINER_EXTENSIONS else ".mkv"
    return target_folder / f"{video_path.stem}{out_ext}"


def scan_candidate_videos(
    base_dir: Path,
    output_folder_name: str,
    failed_folder_name: str,
) -> List[Path]:
    """Recursively finds candidate videos, skipping hidden/output/failed subfolders."""
    results: List[Path] = []
    base_resolved = base_dir.resolve()
    out_lower = output_folder_name.lower()
    fail_lower = failed_folder_name.lower()

    for root, dirs, files in os.walk(base_resolved):
        root_path = Path(root)
        is_top_level = root_path == base_resolved

        # Prune directories in-place for speed and to avoid scanning output/failed/hidden trees
        kept_dirs: List[str] = []
        for d in dirs:
            d_lower = d.lower()
            if d.startswith("."):
                continue
            if is_top_level and (d_lower == out_lower or d_lower.startswith(fail_lower)):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fname in files:
            if fname.startswith("."):
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext in VIDEO_EXTENSIONS:
                results.append(root_path / fname)

    results.sort(key=lambda p: str(p).lower())
    return results


def _run_ffprobe(ffprobe_exe: str, args: List[str], timeout: int = 30) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            [ffprobe_exe] + args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def detect_is_vfr(video_path: Path, ffprobe_exe: str) -> bool:
    """Samples up to 120 packet timestamps to reliably detect true VFR footage."""
    code, stdout = _run_ffprobe(
        ffprobe_exe,
        [
            "-v", "error",
            "-select_streams", "V:0",
            "-show_entries", "packet=pts_time",
            "-of", "csv=p=0",
            "-read_intervals", "%+#120",
            str(video_path),
        ],
    )
    if code != 0 or not stdout:
        return False

    times: List[float] = []
    for line in stdout.splitlines():
        try:
            times.append(float(line.strip()))
        except ValueError:
            continue

    if len(times) < 10:
        return False

    deltas = [times[i] - times[i - 1] for i in range(1, len(times))]
    avg_delta = sum(deltas) / len(deltas)
    if avg_delta <= 0:
        return False

    irregular = sum(1 for d in deltas if abs(d - avg_delta) > (avg_delta * 0.25))
    return (irregular / len(deltas)) > 0.05


def probe_video_metadata(video_path: Path, ffprobe_exe: str) -> VideoMetadata:
    """Runs ffprobe with V:0 (ignoring cover art) to extract video metadata."""
    width = 1920.0
    height = 1080.0
    duration = 0.0
    bitrate = 2_000_000.0
    fps = ""
    color_transfer = ""
    color_primaries = ""

    code, stdout = _run_ffprobe(
        ffprobe_exe,
        [
            "-v", "error",
            "-select_streams", "V:0",
            "-show_entries",
            "stream=width,height,duration,bit_rate,avg_frame_rate,r_frame_rate,color_transfer,color_space,color_primaries",
            "-of", "csv=s=|:p=0",
            str(video_path),
        ],
    )

    if code == 0 and stdout:
        first_line = stdout.splitlines()[0]
        parts = first_line.split("|")
        if len(parts) >= 1:
            try:
                width = float(parts[0])
            except ValueError:
                pass
        if len(parts) >= 2:
            try:
                height = float(parts[1])
            except ValueError:
                pass
        if len(parts) >= 3 and parts[2] != "N/A":
            try:
                duration = float(parts[2])
            except ValueError:
                pass
        if len(parts) >= 4 and parts[3] != "N/A":
            try:
                bitrate = float(parts[3])
            except ValueError:
                pass

        avg_fps = parts[4].strip() if len(parts) >= 5 and parts[4] != "N/A" else ""
        r_fps = parts[5].strip() if len(parts) >= 6 and parts[5] != "N/A" else ""
        if avg_fps and avg_fps != "0/0":
            fps = avg_fps
        elif r_fps and r_fps != "0/0":
            fps = r_fps

        if len(parts) >= 7 and parts[6] != "N/A":
            color_transfer = parts[6].strip()
        if len(parts) >= 9 and parts[8] != "N/A":
            color_primaries = parts[8].strip()

    if duration <= 0:
        d_code, d_out = _run_ffprobe(
            ffprobe_exe,
            ["-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video_path)],
        )
        if d_code == 0 and d_out:
            try:
                duration = float(d_out.splitlines()[0].strip())
            except ValueError:
                pass

    if duration <= 0:
        duration = 1.0

    is_hdr = bool(_HDR_TRANSFER_RE.search(color_transfer) or _HDR_PRIMARIES_RE.search(color_primaries))
    is_vfr = detect_is_vfr(video_path, ffprobe_exe)

    size_bytes = 0
    try:
        size_bytes = video_path.stat().st_size
    except OSError:
        pass

    work_volume = (width * height * duration) * math.sqrt(max(bitrate, 1.0) / 1_000_000.0)
    w_int, h_int = int(width), int(height)

    return VideoMetadata(
        resolution=f"{w_int}x{h_int}",
        width=w_int,
        height=h_int,
        work_volume=work_volume,
        duration=duration,
        size_bytes=size_bytes,
        fps=fps,
        color_transfer=color_transfer,
        color_primaries=color_primaries,
        is_hdr=is_hdr,
        is_vfr=is_vfr,
    )


def build_vfilter(meta: VideoMetadata, max_res: int, force_cfr: bool) -> Tuple[str, str]:
    """Builds FFmpeg vfilter string (HDR tonemap, aspect-safe downscale, CFR) and target res."""
    filters: List[str] = []
    target_res = f"{meta.width}x{meta.height}"

    if meta.is_hdr:
        filters.append("zscale=transfer=linear:npl=100")
        filters.append("zscale=transfer=bt709:matrix=bt709:primaries=bt709")
        filters.append("tonemap=hable")

    if max_res > 0 and meta.width > 0 and meta.height > 0:
        if meta.width >= meta.height:
            if meta.height > max_res:
                filters.append(f"scale=-2:{max_res}")
                calc_w = int(round((meta.width * max_res / meta.height) / 2.0) * 2)
                target_res = f"{calc_w}x{max_res}"
        else:
            if meta.width > max_res:
                filters.append(f"scale={max_res}:-2")
                calc_h = int(round((meta.height * max_res / meta.width) / 2.0) * 2)
                target_res = f"{max_res}x{calc_h}"

    if force_cfr and meta.is_vfr:
        filters.append("fps=30")
    elif force_cfr and meta.fps and meta.fps != "0/0":
        clean_fps = re.sub(r"\s+", "", meta.fps)
        valid = False
        frac_m = _FPS_FRAC_RE.match(clean_fps)
        if frac_m:
            num, den = float(frac_m.group(1)), float(frac_m.group(2))
            if den > 0 and 0.0 < (num / den) <= 144.0:
                valid = True
        else:
            try:
                val = float(clean_fps)
                if 0.0 < val <= 144.0:
                    valid = True
            except ValueError:
                pass
        if valid:
            filters.append(f"fps={clean_fps}")

    return ",".join(filters), target_res


def is_encode_complete(
    target_file: Path,
    source_duration: float,
    source_size_bytes: int,
    verify_incomplete: bool,
    ffprobe_exe: str,
) -> bool:
    """Checks if an existing output file is non-trivial and matches source duration."""
    if not target_file.exists():
        return False
    try:
        out_size = target_file.stat().st_size
    except OSError:
        return False

    rel_floor = min(50 * 1024, source_size_bytes * 0.005) if source_size_bytes > 0 else 16 * 1024
    min_acceptable = max(4 * 1024, rel_floor)
    if out_size <= min_acceptable:
        return False
    if not verify_incomplete:
        return True

    code, stdout = _run_ffprobe(
        ffprobe_exe,
        ["-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(target_file)],
    )
    if code != 0 or not stdout:
        return False
    try:
        out_dur = float(stdout.splitlines()[0].strip())
    except ValueError:
        return False

    if source_duration <= 0:
        return True
    return abs(out_dur - source_duration) <= max(2.0, source_duration * 0.02)


def copy_file_timestamps(src: Path, dst: Path) -> None:
    """Copies modification/access timestamps cross-platform and creation time on Windows."""
    if not src.exists() or not dst.exists():
        return
    try:
        st = src.stat()
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        return

    if sys.platform == "win32":
        _copy_windows_creation_time(src, dst)


def _copy_windows_creation_time(src: Path, dst: Path) -> None:
    """Uses Win32 GetFileTime / SetFileTime so Explorer 'Date created' matches original."""
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        GENERIC_READ = 0x80000000
        FILE_WRITE_ATTRIBUTES = 0x0100
        OPEN_EXISTING = 3
        FILE_SHARE_READ = 0x00000001
        FILE_SHARE_WRITE = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        src_handle = kernel32.CreateFileW(
            str(src), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None
        )
        if src_handle == INVALID_HANDLE_VALUE:
            return

        ctime = wintypes.FILETIME()
        atime = wintypes.FILETIME()
        mtime = wintypes.FILETIME()
        try:
            if not kernel32.GetFileTime(src_handle, ctypes.byref(ctime), ctypes.byref(atime), ctypes.byref(mtime)):
                return
        finally:
            kernel32.CloseHandle(src_handle)

        dst_handle = kernel32.CreateFileW(
            str(dst), FILE_WRITE_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None
        )
        if dst_handle == INVALID_HANDLE_VALUE:
            return
        try:
            kernel32.SetFileTime(dst_handle, ctypes.byref(ctime), ctypes.byref(atime), ctypes.byref(mtime))
        finally:
            kernel32.CloseHandle(dst_handle)
    except Exception:
        pass


def check_disk_space(
    output_dir: Path,
    total_source_bytes: int,
    min_size_reduction: int,
    min_free_ratio: float,
) -> Tuple[Optional[int], int, bool]:
    """Returns (free_bytes, required_bytes, is_insufficient)."""
    max_pct = max(1, min(100, 100 - min_size_reduction))
    required_bytes = int(total_source_bytes * (max_pct / 100.0) * min_free_ratio)
    probe_target = output_dir if output_dir.exists() else output_dir.parent
    try:
        usage = shutil.disk_usage(probe_target)
        return usage.free, required_bytes, usage.free < required_bytes
    except OSError:
        return None, required_bytes, False