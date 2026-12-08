"""Data models for settings, media metadata, jobs, and batch results."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class EncodeSettings:
    """All configurable encoding, performance, and workflow options."""

    preset: int = 6
    svt_threads: int = 0
    max_concurrent_jobs: int = 1
    cooldown_seconds: int = 0
    max_resolution: int = 720
    base_vmaf: int = 95
    min_vmaf: int = 88
    vmaf_step: int = 1
    min_size_reduction: int = 5
    target_size_mode: bool = False
    manual_crf_mode: bool = False
    manual_crf_value: int = 30
    watch_for_new_files: bool = True
    verify_incomplete: bool = True
    copy_failed_files: bool = True
    retry_failed_videos: bool = False
    force_cfr: bool = True
    preserve_timestamps: bool = True
    n_subsample: int = 6
    vmaf_fps: int = 0
    sample_duration: int = 0
    diagnostic_lines: int = 15
    search_timeout_sec: int = 1200
    encode_timeout_sec: int = 28800
    min_free_space_ratio: float = 1.10
    enable_notification: bool = True
    use_probe_cache: bool = True
    clear_ab_av1_cache: bool = False

    @property
    def max_encoded_percent(self) -> int:
        return max(1, min(100, 100 - int(self.min_size_reduction)))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EncodeSettings":
        """Load from snake_case or legacy PowerShell PascalCase profile JSON."""
        defaults = cls()
        if not isinstance(data, dict):
            return defaults

        # Map legacy PascalCase keys from script.ps1 profiles to snake_case
        legacy_map = {
            "Preset": "preset",
            "SvtThreads": "svt_threads",
            "MaxConcurrentJobs": "max_concurrent_jobs",
            "CoolDownSeconds": "cooldown_seconds",
            "MaxResolution": "max_resolution",
            "BaseVMAF": "base_vmaf",
            "MinVMAF": "min_vmaf",
            "VMAFStep": "vmaf_step",
            "MinSizeReduction": "min_size_reduction",
            "TargetSizeMode": "target_size_mode",
            "ManualCrfMode": "manual_crf_mode",
            "ManualCrfValue": "manual_crf_value",
            "WatchForNewFiles": "watch_for_new_files",
            "VerifyIncomplete": "verify_incomplete",
            "CopyFailedFiles": "copy_failed_files",
            "RetryFailedVideos": "retry_failed_videos",
            "ForceCfr": "force_cfr",
            "PreserveTimestamps": "preserve_timestamps",
            "NSubsample": "n_subsample",
            "VmafFps": "vmaf_fps",
            "SampleDuration": "sample_duration",
            "DiagnosticLines": "diagnostic_lines",
            "SearchTimeoutSec": "search_timeout_sec",
            "EncodeTimeoutSec": "encode_timeout_sec",
            "MinFreeSpaceRatio": "min_free_space_ratio",
            "EnableNotification": "enable_notification",
            "UseProbeCache": "use_probe_cache",
            "ClearAbAv1Cache": "clear_ab_av1_cache",
        }

        normalized: Dict[str, Any] = {}
        for k, v in data.items():
            if v is None:
                continue
            target_key = legacy_map.get(k, k)
            normalized[target_key] = v

        # Handle very old profiles that stored MaxEncodedPercent instead of MinSizeReduction
        if "min_size_reduction" not in normalized and "MaxEncodedPercent" in data:
            try:
                normalized["min_size_reduction"] = max(0, min(99, 100 - int(data["MaxEncodedPercent"])))
            except (TypeError, ValueError):
                pass

        kwargs = asdict(defaults)
        for field_name, default_val in kwargs.items():
            if field_name not in normalized:
                continue
            raw_val = normalized[field_name]
            try:
                if isinstance(default_val, bool):
                    kwargs[field_name] = bool(raw_val)
                elif isinstance(default_val, int):
                    kwargs[field_name] = int(raw_val)
                elif isinstance(default_val, float):
                    kwargs[field_name] = float(raw_val)
                else:
                    kwargs[field_name] = raw_val
            except (TypeError, ValueError):
                pass

        return cls(**kwargs)


@dataclass
class VideoMetadata:
    """Probed technical metadata for a source video file."""

    resolution: str = "1920x1080"
    width: int = 1920
    height: int = 1080
    work_volume: float = 1.0
    duration: float = 1.0
    size_bytes: int = 0
    fps: str = ""
    color_transfer: str = ""
    color_primaries: str = ""
    is_hdr: bool = False
    is_vfr: bool = False


@dataclass
class VideoJob:
    """A single video queued for encoding."""

    input_path: Path
    output_path: Path
    output_dir: Path
    file_name: str
    relative_dir: str
    work_volume: float
    target_resolution: str
    orig_resolution: str
    duration: float
    size_bytes: int
    vfilter: str
    is_hdr: bool = False
    is_vfr: bool = False


@dataclass
class JobResult:
    """Outcome of a single file (encoded, skipped, known failure, or error)."""

    file_name: str
    input_path: Path
    output_path: Optional[Path]
    relative_dir: str
    resolution: str
    vmaf: str
    crf: str
    elapsed: float
    status: str  # SUCCESS, SKIPPED, KNOWN_FAILURE, SEARCH_FAILED, SIZE_LIMIT_EXCEEDED, TIMEOUT, FAILED, CANCELLED
    orig_bytes: int = 0
    enc_bytes: int = 0
    percent_saved: float = 0.0
    predicted_pct: float = -1.0
    search_diag: str = ""
    encode_diag: str = ""
    exit_code: int = 0


@dataclass
class ScanSummary:
    """Results from Phase 1 recursive folder scanning."""

    base_dir: Path
    output_dir: Path
    failed_dir: Path
    session_temp: Path
    log_file: Path
    total_scanned: int
    cache_hits: int
    jobs: List[VideoJob] = field(default_factory=list)
    initial_results: List[JobResult] = field(default_factory=list)
    total_work_units: float = 0.0
    free_bytes: Optional[int] = None
    required_bytes: int = 0
    disk_space_warning: bool = False


@dataclass
class BatchSummary:
    """Aggregate statistics after a batch run completes or stops."""

    results: List[JobResult]
    succeeded: int
    skipped: int
    failed: int
    timed_out: int
    cancelled: int
    total_wall_sec: float
    total_orig_bytes: int
    total_enc_bytes: int
    total_saved_bytes: int
    total_saved_pct: float
    log_file: Path
    was_cancelled: bool = False