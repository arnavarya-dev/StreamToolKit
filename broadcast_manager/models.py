"""Dataclasses and custom exceptions for the broadcast manager package."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


class PresetValidationError(ValueError):
    """Raised when a preset JSON file fails schema or type validation."""

    def __init__(self, message: str, *, preset_name: str | None = None, issues: list[str] | None = None) -> None:
        super().__init__(message)
        self.preset_name = preset_name
        self.issues = list(issues) if issues is not None else []


class ThumbnailError(ValueError):
    """Raised when a thumbnail cannot be resolved, validated, cropped, or compressed."""


class PartialBroadcastError(RuntimeError):
    """Raised when a YouTube broadcast was created but a subsequent API step failed."""

    def __init__(
        self,
        *,
        broadcast_id: str,
        studio_url: str,
        failed_step: str,
        cause: BaseException | str,
    ) -> None:
        self.broadcast_id = broadcast_id
        self.studio_url = studio_url
        self.failed_step = failed_step
        self.cause = cause
        super().__init__(
            f"Broadcast {broadcast_id} was created, but '{failed_step}' failed: {cause} "
            f"(Studio: {studio_url})"
        )


@dataclass(frozen=True)
class Preset:
    """Validated broadcast preset configuration loaded from JSON."""

    path: Path
    name: str
    default_game: str
    default_hook: str
    title_template: str
    description_template: str
    tags: list[str]
    category_id: str
    privacy_status: str
    latency_preference: str
    enable_dvr: bool
    made_for_kids: bool
    default_language: str
    default_audio_language: str
    thumbnail: str
    enable_auto_start: bool = False
    enable_auto_stop: bool = False

    @property
    def needs_game(self) -> bool:
        """Return True if any template field references the [GAME] placeholder."""
        return (
            "[GAME]" in self.title_template
            or "[GAME]" in self.description_template
            or any("[GAME]" in tag for tag in self.tags)
        )


@dataclass(frozen=True)
class RenderedBroadcast:
    """Rendered metadata produced from a Preset with placeholders substituted."""

    title: str
    description: str
    tags: list[str]
    tags_length: int
    tags_trimmed: int


@dataclass
class PreparedThumbnail:
    """Thumbnail validated and ready for YouTube API upload."""

    source_path: Path
    upload_path: Path
    mime_type: str
    is_temp_file: bool
    was_cropped: bool = False
    was_converted: bool = False
    original_size: tuple[int, int] = (0, 0)
    final_size: tuple[int, int] = (0, 0)
    file_size_bytes: int = 0
    quality_used: int | None = None
    obs_thumbnail_path: Path | None = None

    def cleanup(self) -> bool:
        """Delete the temporary upload file if one was created. Returns True if deleted."""
        if self.is_temp_file and self.upload_path.exists():
            self.upload_path.unlink(missing_ok=True)
            return True
        return False


@dataclass
class BroadcastRequest:
    """Inputs required for UI-agnostic broadcast creation and OBS sync."""

    preset: Preset
    rendered: RenderedBroadcast
    title: str
    privacy_status: str
    prepared_thumbnail: PreparedThumbnail | None = None
    stream_id: str | None = None
    stream_title: str | None = None
    obs_force_while_running: bool = False


@dataclass
class ObsSyncResult:
    """Outcome of syncing broadcast metadata into local OBS Studio profiles."""

    updated_profiles: list[str] = field(default_factory=list)
    skipped_profiles: list[str] = field(default_factory=list)
    failed_profiles: dict[str, str] = field(default_factory=dict)
    skipped_reason: str | None = None
    warnings: list[str] = field(default_factory=list)
    obs_running: bool = False


@dataclass
class BroadcastResult:
    """Outcome of a completed YouTube broadcast creation flow."""

    broadcast_id: str
    title: str
    privacy_status: str
    studio_url: str
    watch_url: str
    stream_id: str | None
    stream_title: str | None
    category_id: str
    default_language: str
    default_audio_language: str | None
    tags_count: int
    tags_length: int
    enable_auto_start: bool
    enable_auto_stop: bool
    thumbnail_uploaded: bool
    obs_sync: ObsSyncResult


@dataclass
class DryRunItem:
    """Validation and preview result for a single preset."""

    filename: str
    preset_name: str
    passed: bool
    title: str
    title_length: int
    category_id: str
    default_language: str
    default_audio_language_omitted: bool
    privacy_status: str
    opening_line: str
    opening_length: int
    hashtags: list[str]
    tags: list[str]
    tags_length: int
    tags_trimmed: int
    enable_auto_start: bool
    enable_auto_stop: bool
    issues: list[str] = field(default_factory=list)


@dataclass
class DryRunReport:
    """Aggregated non-API dry-run validation report."""

    items: list[DryRunItem] = field(default_factory=list)
    load_errors: list[str] = field(default_factory=list)
    self_test_results: list[str] = field(default_factory=list)
    self_test_failures: list[str] = field(default_factory=list)
    obs_profiles: list[Path] = field(default_factory=list)
    obs_discovery_error: str | None = None
    obs_running: bool = False
    lint_channel: bool = False
    failures: int = 0

    @property
    def passed(self) -> bool:
        """Return True when zero validation or self-test failures occurred."""
        return self.failures == 0
