"""Safe, BOM/EOL-preserving atomic OBS Studio basic.ini [YouTube] profile synchronization."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from .models import ObsSyncResult


def _emit(on_progress: Callable[[str], None] | None, message: str) -> None:
    if on_progress is not None:
        on_progress(message)


def get_obs_profiles_root() -> Path | None:
    """Return %APPDATA%\\obs-studio\\basic\\profiles if configured."""
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return None
    return Path(appdata) / "obs-studio" / "basic" / "profiles"


def discover_obs_profiles() -> tuple[list[Path], str | None]:
    """List all OBS profile folders containing basic.ini."""
    root = get_obs_profiles_root()
    if root is None:
        return [], "APPDATA environment variable is not set."
    try:
        if not root.is_dir():
            return [], f"OBS profiles folder not found: {root}"
        profiles = sorted(
            (p for p in root.iterdir() if p.is_dir() and (p / "basic.ini").is_file()),
            key=lambda p: p.name.lower(),
        )
        return profiles, None
    except OSError as exc:
        return [], f"Cannot access OBS profiles folder ({root}): {exc}"


def is_obs_running() -> bool:
    """Check whether obs64.exe is currently running on Windows."""
    try:
        res = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq obs64.exe", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return "obs64.exe" in (res.stdout or "").lower()
    except Exception:
        return False


def update_ini_section_exact(text: str, section: str, updates: dict[str, str]) -> str:
    """Line-preserving INI updater for one section; preserves BOM, EOL style, and other sections verbatim."""
    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    lines = body.splitlines()
    result: list[str] = []
    cur_sec: str | None = None
    applied: set[str] = set()
    section_found = False

    def _flush_missing() -> None:
        for key, value in updates.items():
            if key not in applied:
                result.append(f"{key}={value}")
                applied.add(key)

    for line in lines:
        match = re.match(r"^\[([^\]]+)\]\s*$", line)
        if match:
            if cur_sec == section:
                blanks: list[str] = []
                while result and result[-1] == "":
                    blanks.append(result.pop())
                _flush_missing()
                result.extend(reversed(blanks))
            cur_sec = match.group(1)
            if cur_sec == section:
                section_found = True
            result.append(line)
            continue

        if cur_sec == section and "=" in line and not line.lstrip().startswith((";", "#")):
            key = line.split("=", 1)[0]
            if key in updates:
                result.append(f"{key}={updates[key]}")
                applied.add(key)
                continue

        result.append(line)

    if cur_sec == section:
        _flush_missing()
    elif not section_found:
        if result and result[-1] != "":
            result.append("")
        result.append(f"[{section}]")
        _flush_missing()

    rendered = newline.join(result) + newline
    return ("\ufeff" + rendered) if has_bom else rendered


def atomic_update_ini_file(ini_path: Path, section: str, updates: dict[str, str]) -> Path:
    """Back up ini_path to basic.ini.bak, preserve BOM & EOL, and replace atomically."""
    raw_bytes = ini_path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    encoding = "utf-8-sig" if has_bom else "utf-8"
    original_text = raw_bytes.decode("utf-8-sig")
    if has_bom:
        original_text = "\ufeff" + original_text

    updated_text = update_ini_section_exact(original_text, section, updates)
    # Strip leading \ufeff before encoding with utf-8-sig so BOM is written once, never doubled
    payload_text = updated_text[1:] if updated_text.startswith("\ufeff") else updated_text
    payload_bytes = payload_text.encode(encoding)

    backup_path = ini_path.with_name(f"{ini_path.name}.bak")
    shutil.copy2(ini_path, backup_path)

    fd, tmp_name = tempfile.mkstemp(prefix=".basic_ini_", suffix=".tmp", dir=ini_path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tmp_path.open("wb") as handle:
            handle.write(payload_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, ini_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return backup_path


def sync_obs_profiles(
    *,
    title: str,
    description: str,
    privacy_status: str,
    category_id: str,
    latency: str,
    made_for_kids: bool,
    enable_dvr: bool,
    thumb_path: Path | None,
    force_while_running: bool = False,
    on_progress: Callable[[str], None] | None = None,
    profiles_override: list[Path] | None = None,
    obs_running_override: bool | None = None,
) -> ObsSyncResult:
    """Update [YouTube] broadcast settings across every OBS profile's basic.ini safely."""
    result = ObsSyncResult()

    if profiles_override is not None:
        profiles = list(profiles_override)
        err: str | None = None
    else:
        profiles, err = discover_obs_profiles()

    if err:
        msg = f"Skipping OBS profile sync: {err}"
        result.skipped_reason = msg
        result.warnings.append(msg)
        _emit(on_progress, f"[WARN] {msg}")
        return result

    if not profiles:
        msg = "No OBS profiles with basic.ini found; skipping OBS sync."
        result.skipped_reason = msg
        _emit(on_progress, f"[INFO] {msg}")
        return result

    obs_running = is_obs_running() if obs_running_override is None else obs_running_override
    result.obs_running = obs_running

    if obs_running and not force_while_running:
        msg = (
            "OBS (obs64.exe) is currently running; skipped basic.ini sync so OBS does not "
            "overwrite changes on exit or profile switch. Close OBS and re-sync, or pass "
            "force_while_running=True to override."
        )
        result.skipped_reason = msg
        result.skipped_profiles = [p.name for p in profiles]
        result.warnings.append(msg)
        _emit(on_progress, f"[WARN] {msg}")
        return result

    if obs_running and force_while_running:
        msg = (
            "obs64.exe is running and force_while_running=True was set; OBS may overwrite "
            "the active profile's basic.ini on exit or profile switch."
        )
        result.warnings.append(msg)
        _emit(on_progress, f"[WARN] {msg}")

    safe_thumb_str = ""
    if thumb_path is not None:
        if thumb_path.suffix.lower() in (".jpg", ".jpeg", ".png"):
            safe_thumb_str = thumb_path.as_posix()
        else:
            warn = (
                f"Refusing to write unsupported thumbnail extension '{thumb_path.suffix}' "
                f"into OBS ThumbnailFile=."
            )
            result.warnings.append(warn)
            _emit(on_progress, f"[WARN] {warn}")

    escaped_desc = description.replace("\r\n", "\n").replace("\n", "\\n")
    yt_updates = {
        "Title": title,
        "Description": escaped_desc,
        "Privacy": privacy_status,
        "CategoryID": str(category_id),
        "Latency": latency,
        "MadeForKids": "true" if made_for_kids else "false",
        "DVR": "true" if enable_dvr else "false",
        "ThumbnailFile": safe_thumb_str,
        "RememberSettings": "true",
    }

    for pdir in profiles:
        ini_path = pdir / "basic.ini"
        try:
            atomic_update_ini_file(ini_path, "YouTube", yt_updates)
            result.updated_profiles.append(pdir.name)
        except Exception as exc:
            err_msg = str(exc)
            result.failed_profiles[pdir.name] = err_msg
            _emit(on_progress, f"[WARN] Failed to update OBS profile '{pdir.name}': {err_msg}")

    return result
