"""Persistent JSON caches for ffprobe metadata, failed jobs, and ab-av1 cache cleanup."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from core.models import EncodeSettings, VideoMetadata


def _is_valid_fps_string(fps_str: str) -> bool:
    """Rejects 0/0 or bogus framerates (e.g. WhatsApp 90000/1 timebase)."""
    if not fps_str:
        return True  # Empty is allowed (means FPS unavailable)
    cleaned = fps_str.strip()
    if cleaned == "0/0":
        return False
    if "/" in cleaned:
        parts = cleaned.split("/", 1)
        try:
            num = float(parts[0])
            den = float(parts[1])
            if den <= 0:
                return False
            val = num / den
            return 0.0 < val <= 144.0
        except ValueError:
            return False
    try:
        val = float(cleaned)
        return 0.0 < val <= 144.0
    except ValueError:
        return False


class ProbeCache:
    """mtime+size keyed ffprobe metadata cache (.probe_cache.json)."""

    def __init__(self, cache_file: Path, enabled: bool = True) -> None:
        self.cache_file = cache_file
        self.enabled = enabled
        self._data: Dict[str, Dict[str, Any]] = {}

    def load(self) -> None:
        self._data.clear()
        if not self.enabled or not self.cache_file.exists():
            return
        try:
            raw = self.cache_file.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                self._data = parsed
        except (OSError, json.JSONDecodeError):
            self._data = {}

    def save(self) -> None:
        if not self.enabled:
            return
        try:
            self.cache_file.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        except OSError:
            pass

    def get(self, file_path: Path, mtime_ns: int, size_bytes: int) -> Optional[VideoMetadata]:
        if not self.enabled:
            return None
        key = str(file_path)
        entry = self._data.get(key)
        if not isinstance(entry, dict):
            return None

        # Schema check: require HDR/VFR/FPS fields from current schema
        if "is_hdr" not in entry or "is_vfr" not in entry or "fps" not in entry:
            self._data.pop(key, None)
            return None

        if entry.get("mtime_ns") != mtime_ns or entry.get("size") != size_bytes:
            return None

        fps_val = str(entry.get("fps") or "")
        if not _is_valid_fps_string(fps_val):
            return None

        return VideoMetadata(
            resolution=str(entry.get("resolution", "1920x1080")),
            width=int(entry.get("width", 1920)),
            height=int(entry.get("height", 1080)),
            work_volume=float(entry.get("work_volume", 1.0)),
            duration=float(entry.get("duration", 1.0)),
            size_bytes=int(entry.get("size_bytes", size_bytes)),
            fps=fps_val,
            color_transfer=str(entry.get("color_transfer", "")),
            color_primaries=str(entry.get("color_primaries", "")),
            is_hdr=bool(entry.get("is_hdr", False)),
            is_vfr=bool(entry.get("is_vfr", False)),
        )

    def put(self, file_path: Path, mtime_ns: int, size_bytes: int, meta: VideoMetadata) -> None:
        if not self.enabled:
            return
        self._data[str(file_path)] = {
            "mtime_ns": mtime_ns,
            "size": size_bytes,
            "resolution": meta.resolution,
            "width": meta.width,
            "height": meta.height,
            "work_volume": meta.work_volume,
            "duration": meta.duration,
            "size_bytes": meta.size_bytes,
            "fps": meta.fps,
            "color_transfer": meta.color_transfer,
            "color_primaries": meta.color_primaries,
            "is_hdr": meta.is_hdr,
            "is_vfr": meta.is_vfr,
        }


class FailedCache:
    """Remembers files that failed under identical settings (.failed_cache.json)."""

    def __init__(self, cache_file: Path) -> None:
        self.cache_file = cache_file
        self._data: Dict[str, Dict[str, Any]] = {}

    def load(self) -> None:
        self._data.clear()
        if not self.cache_file.exists():
            return
        try:
            raw = self.cache_file.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                self._data = parsed
        except (OSError, json.JSONDecodeError):
            self._data = {}

    def save(self) -> None:
        try:
            self.cache_file.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        except OSError:
            pass

    def is_known_failure(self, file_path: Path, mtime_ns: int, settings: EncodeSettings) -> bool:
        entry = self._data.get(str(file_path))
        if not isinstance(entry, dict):
            return False
        return (
            entry.get("mtime_ns") == mtime_ns
            and entry.get("min_size_reduction") == settings.min_size_reduction
            and entry.get("target_size_mode") == settings.target_size_mode
            and entry.get("manual_crf_mode") == settings.manual_crf_mode
            and entry.get("manual_crf_value") == settings.manual_crf_value
            and entry.get("min_vmaf") == settings.min_vmaf
        )

    def record_failure(self, file_path: Path, mtime_ns: int, settings: EncodeSettings) -> None:
        self._data[str(file_path)] = {
            "mtime_ns": mtime_ns,
            "min_size_reduction": settings.min_size_reduction,
            "target_size_mode": settings.target_size_mode,
            "manual_crf_mode": settings.manual_crf_mode,
            "manual_crf_value": settings.manual_crf_value,
            "min_vmaf": settings.min_vmaf,
        }

    def remove(self, file_path: Path) -> None:
        self._data.pop(str(file_path), None)


def clear_ab_av1_internal_cache(session_temp: Path) -> int:
    """Wipes ab-av1's internal VMAF sample cache locations across Windows/Linux/macOS."""
    candidates = [session_temp / "ab-av1", Path(tempfile.gettempdir()) / "ab-av1"]
    home = Path.home()

    # Windows locations
    local_app = os.environ.get("LOCALAPPDATA")
    roaming_app = os.environ.get("APPDATA")
    if local_app:
        candidates.append(Path(local_app) / "ab-av1")
    if roaming_app:
        candidates.append(Path(roaming_app) / "ab-av1")

    # Linux (XDG) & macOS locations
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        candidates.append(Path(xdg_cache) / "ab-av1")
    candidates.append(home / ".cache" / "ab-av1")
    candidates.append(home / "Library" / "Caches" / "ab-av1")

    removed = 0
    for target in candidates:
        if target.exists():
            try:
                shutil.rmtree(target, ignore_errors=True)
                removed += 1
            except OSError:
                pass
    return removed