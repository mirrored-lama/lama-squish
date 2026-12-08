"""Profile management and persistent root-folder storage."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import List, Tuple

from core.models import EncodeSettings

DEFAULT_PROFILE_NAME = "Default"
_INVALID_CHARS_RE = re.compile(r'[\\/:*?"<>|]')


class ProfileManager:
    """Manages saved JSON setting profiles, active profile name, and last root folder."""

    def __init__(self, app_dir: Path) -> None:
        self.app_dir = app_dir
        self.profiles_dir = app_dir / ".profiles"
        self.active_profile_file = app_dir / ".active_profile.txt"
        self.last_root_file = app_dir / ".last_root.txt"
        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_default_profile()

    def _sanitize_name(self, name: str) -> str:
        safe = _INVALID_CHARS_RE.sub("_", name).strip()
        return safe if safe else DEFAULT_PROFILE_NAME

    def get_profile_path(self, name: str) -> Path:
        return self.profiles_dir / f"{self._sanitize_name(name)}.json"

    def _ensure_default_profile(self) -> None:
        default_path = self.get_profile_path(DEFAULT_PROFILE_NAME)
        if not default_path.exists():
            self.save_profile(DEFAULT_PROFILE_NAME, EncodeSettings())

    def list_profiles(self) -> List[str]:
        if not self.profiles_dir.exists():
            return [DEFAULT_PROFILE_NAME]
        names = sorted(p.stem for p in self.profiles_dir.glob("*.json") if p.is_file())
        return names if names else [DEFAULT_PROFILE_NAME]

    def get_active_profile_name(self) -> str:
        if self.active_profile_file.exists():
            try:
                name = self.active_profile_file.read_text(encoding="utf-8").strip()
                if name and self.get_profile_path(name).exists():
                    return name
            except OSError:
                pass
        profiles = self.list_profiles()
        return profiles[0] if profiles else DEFAULT_PROFILE_NAME

    def set_active_profile_name(self, name: str) -> None:
        try:
            self.active_profile_file.write_text(self._sanitize_name(name), encoding="utf-8")
        except OSError:
            pass

    def load_profile(self, name: str) -> Tuple[EncodeSettings, str]:
        """Returns (settings, error_message_if_any)."""
        path = self.get_profile_path(name)
        if not path.exists():
            return EncodeSettings(), f"Profile '{name}' does not exist."
        try:
            raw = path.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
            return EncodeSettings.from_dict(data), ""
        except (OSError, json.JSONDecodeError) as exc:
            return EncodeSettings(), f"Profile '{name}' is unreadable or corrupt: {exc}"

    def save_profile(self, name: str, settings: EncodeSettings) -> Tuple[bool, str, str]:
        """Saves settings to profile. Returns (ok, sanitized_name, error_msg)."""
        safe = self._sanitize_name(name)
        path = self.get_profile_path(safe)
        try:
            path.write_text(json.dumps(settings.to_dict(), indent=4), encoding="utf-8")
            return True, safe, ""
        except OSError as exc:
            return False, safe, f"Could not save profile '{safe}': {exc}"

    def rename_profile(self, old_name: str, new_name: str) -> Tuple[bool, str, str]:
        """Renames a profile. Returns (ok, sanitized_new_name, error_msg)."""
        safe_new = self._sanitize_name(new_name)
        if not safe_new or safe_new == old_name:
            return False, old_name, "New profile name must be non-empty and different."
        old_path = self.get_profile_path(old_name)
        new_path = self.get_profile_path(safe_new)
        if not old_path.exists():
            return False, old_name, f"Profile '{old_name}' not found."
        if new_path.exists():
            return False, old_name, f"A profile named '{safe_new}' already exists."
        try:
            old_path.rename(new_path)
            if self.get_active_profile_name() == old_name:
                self.set_active_profile_name(safe_new)
            return True, safe_new, ""
        except OSError as exc:
            return False, old_name, f"Could not rename profile: {exc}"

    def delete_profile(self, name: str) -> Tuple[bool, str]:
        """Deletes a profile if more than one profile exists."""
        profiles = self.list_profiles()
        if len(profiles) <= 1:
            return False, "At least one profile must remain."
        path = self.get_profile_path(name)
        if not path.exists():
            return False, f"Profile '{name}' does not exist."
        try:
            path.unlink()
            return True, ""
        except OSError as exc:
            return False, f"Could not delete profile '{name}': {exc}"

    def get_last_root(self) -> Path:
        if self.last_root_file.exists():
            try:
                raw = self.last_root_file.read_text(encoding="utf-8").strip()
                if raw:
                    candidate = Path(raw)
                    if candidate.exists() and candidate.is_dir():
                        return candidate
            except OSError:
                pass
        return self.app_dir

    def set_last_root(self, folder: Path) -> None:
        try:
            self.last_root_file.write_text(str(folder.resolve()), encoding="utf-8")
        except OSError:
            pass