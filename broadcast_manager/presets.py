"""Preset loading, strict schema validation, rendering, tagging, and channel linting."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .models import Preset, PresetValidationError, RenderedBroadcast

BASE_DIR = Path(__file__).resolve().parent.parent
PRESETS_DIR = BASE_DIR / "presets"

VALID_PRIVACY = ("public", "unlisted", "private")
VALID_LATENCY = ("normal", "low", "ultraLow")
MAX_TITLE_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 5000
MAX_TAG_BUDGET = 500

REQUIRED_PRESET_KEYS = {
    "name",
    "defaultGame",
    "defaultHook",
    "titleTemplate",
    "descriptionTemplate",
    "tags",
    "categoryId",
    "privacyStatus",
    "latencyPreference",
    "enableDvr",
    "madeForKids",
    "defaultLanguage",
    "defaultAudioLanguage",
    "thumbnail",
}

STRING_KEYS = (
    "name",
    "defaultGame",
    "defaultHook",
    "titleTemplate",
    "descriptionTemplate",
    "defaultLanguage",
    "defaultAudioLanguage",
    "thumbnail",
)

BOOL_KEYS = ("enableDvr", "madeForKids")
OPTIONAL_BOOL_KEYS = ("enableAutoStart", "enableAutoStop")

LANGUAGE_TAG_RE = re.compile(
    r"\(\s*(?:hindi(?:\s*[/&,-]\s*english)?|english(?:\s*[/&,-]\s*hindi)?|"
    r"eng\s*[/&,-]\s*hin|hin\s*[/&,-]\s*eng|hin|hindi|eng)\s*\)",
    re.IGNORECASE,
)

DRY_RUN_SAMPLE_GAMES = {
    "03_survival.json": "Green Hell",
    "04_coop_games.json": "Dying Light",
    "05_story_singleplayer.json": "Cyberpunk 2077",
    "06_horror.json": "Resident Evil Village",
    "07_metroidvania_indie.json": "Hollow Knight",
}


def sanitize_text(text: str) -> str:
    """Remove angle brackets (< and >) disallowed by the YouTube Data API."""
    return text.replace("<", "").replace(">", "").strip()


def make_game_tag(game: str) -> str:
    """Convert a game name into an alphanumeric PascalCase hashtag."""
    tokens = re.findall(r"[A-Za-z0-9]+", game)
    if not tokens:
        return "#Gaming"
    parts = [tok if tok.isupper() else tok[0].upper() + tok[1:] for tok in tokens]
    return "#" + "".join(parts)


def youtube_tag_length(tags: list[str]) -> int:
    """Calculate YouTube's 500-char tag budget (commas + quotes around multi-word tags)."""
    if not tags:
        return 0
    total = 0
    for tag in tags:
        total += len(tag) + (2 if " " in tag else 0)
    total += len(tags) - 1
    return total


def trim_tags_to_budget(raw_tags: list[str], budget: int = MAX_TAG_BUDGET) -> tuple[list[str], int]:
    """Deduplicate tags case-insensitively and trim overflow beyond YouTube's budget."""
    deduped: list[str] = []
    seen: set[str] = set()
    for tag in raw_tags:
        clean = sanitize_text(tag)
        if not clean:
            continue
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(clean)

    kept: list[str] = []
    trimmed = 0
    for tag in deduped:
        candidate = kept + [tag]
        if youtube_tag_length(candidate) <= budget:
            kept = candidate
        else:
            trimmed += 1
    return kept, trimmed


def dedupe_hashtags_in_description(description: str) -> str:
    """Deduplicate hashtags on the final hashtag line while preserving order."""
    lines = description.splitlines()
    if not lines:
        return description
    last = lines[-1]
    if last.strip().startswith("#"):
        seen: set[str] = set()
        unique_tags: list[str] = []
        for token in last.split():
            if token.startswith("#"):
                key = token.lower()
                if key not in seen:
                    seen.add(key)
                    unique_tags.append(token)
            else:
                unique_tags.append(token)
        lines[-1] = " ".join(unique_tags)
    return "\n".join(lines)


def clean_dangling_separators(title: str) -> str:
    """Strip leading/trailing dangling separators and collapse repeated delimiter runs."""
    out = re.sub(r"[ \t]+", " ", title).strip()
    out = re.sub(r"^[\s|\-—:]+", "", out)
    out = re.sub(r"[\s|\-—:]+$", "", out)

    def _collapse_run(match: re.Match[str]) -> str:
        seps = re.findall(r"[|\-—:]", match.group(0))
        chosen = "|" if "|" in seps else seps[-1]
        return f" {chosen} "

    out = re.sub(r"(?:\s+[|\-—:]|\s*:\s*(?=[|\-—:]))(?:\s*[|\-—:])+\s+", _collapse_run, out)
    out = re.sub(r"[ \t]+", " ", out).strip()
    out = re.sub(r"^[\s|\-—:]+", "", out)
    out = re.sub(r"[\s|\-—:]+$", "", out)
    return out


def validate_preset_data(data: Any) -> list[str]:
    """Validate required keys and strict Python types for a raw preset JSON object."""
    if not isinstance(data, dict):
        return ["Root JSON value must be an object."]

    issues: list[str] = []
    missing = sorted(REQUIRED_PRESET_KEYS - set(data.keys()))
    if missing:
        issues.append(f"Missing required key(s): {', '.join(missing)}")

    for key in STRING_KEYS:
        if key in data and not isinstance(data[key], str):
            issues.append(f"'{key}' must be a str, got {type(data[key]).__name__}")

    for key in BOOL_KEYS:
        if key in data and not isinstance(data[key], bool):
            issues.append(f"'{key}' must be a bool, got {type(data[key]).__name__}")

    for key in OPTIONAL_BOOL_KEYS:
        if key in data and not isinstance(data[key], bool):
            issues.append(f"'{key}' must be a bool, got {type(data[key]).__name__}")
        elif data.get(key) is True:
            issues.append(f"'{key}' must be false for manual broadcast control.")

    for key in ("autoStart", "autoStop"):
        if key in data:
            issues.append(f"Unsupported '{key}'. Omit this key for manual control.")

    if "tags" in data:
        tags_val = data["tags"]
        if not isinstance(tags_val, list):
            issues.append(f"'tags' must be a list of str, got {type(tags_val).__name__}")
        elif not all(isinstance(item, str) for item in tags_val):
            issues.append("'tags' must contain only str items")

    if "privacyStatus" in data:
        priv = data["privacyStatus"]
        if not isinstance(priv, str) or priv not in VALID_PRIVACY:
            issues.append(f"'privacyStatus' must be one of {VALID_PRIVACY}, got {priv!r}")

    if "latencyPreference" in data:
        lat = data["latencyPreference"]
        if not isinstance(lat, str) or lat not in VALID_LATENCY:
            issues.append(f"'latencyPreference' must be one of {VALID_LATENCY}, got {lat!r}")

    if "categoryId" in data:
        cat = data["categoryId"]
        if not isinstance(cat, str) or not cat.strip() or not cat.strip().isdigit():
            issues.append(f"'categoryId' must be a non-empty numeric str, got {cat!r}")

    return issues


def parse_preset(path: Path, data: Any) -> Preset:
    """Validate and convert raw JSON data into a typed Preset dataclass."""
    issues = validate_preset_data(data)
    if issues:
        raise PresetValidationError(
            f"Invalid preset '{path.name}': {'; '.join(issues)}",
            preset_name=path.name,
            issues=issues,
        )

    return Preset(
        path=path,
        name=data["name"],
        default_game=data["defaultGame"],
        default_hook=data["defaultHook"],
        title_template=data["titleTemplate"],
        description_template=data["descriptionTemplate"],
        tags=list(data["tags"]),
        category_id=data["categoryId"].strip(),
        privacy_status=data["privacyStatus"],
        latency_preference=data["latencyPreference"],
        enable_dvr=data["enableDvr"],
        made_for_kids=data["madeForKids"],
        default_language=data["defaultLanguage"],
        default_audio_language=data["defaultAudioLanguage"],
        thumbnail=data["thumbnail"],
        enable_auto_start=data.get("enableAutoStart", False),
        enable_auto_stop=data.get("enableAutoStop", False),
    )


def load_preset_file(path: Path) -> Preset:
    """Load and strictly validate a single preset JSON file."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PresetValidationError(
            f"Invalid JSON in '{path.name}': {exc}",
            preset_name=path.name,
            issues=[str(exc)],
        ) from exc
    return parse_preset(path, raw)


def load_presets(presets_dir: Path = PRESETS_DIR, *, strict: bool = False) -> tuple[list[Preset], list[str]]:
    """Load all .json presets in presets_dir sorted alphabetically.

    Returns (valid_presets, validation_errors). When strict=True, raises PresetValidationError
    on the first invalid preset encountered.
    """
    if not presets_dir.is_dir():
        raise FileNotFoundError(f"Missing presets folder: {presets_dir}")

    loaded: list[Preset] = []
    errors: list[str] = []
    for path in sorted(presets_dir.glob("*.json"), key=lambda p: p.name.lower()):
        try:
            loaded.append(load_preset_file(path))
        except (PresetValidationError, OSError) as exc:
            if strict:
                raise
            errors.append(str(exc))
    return loaded, errors


def render_preset(preset: Preset, game: str, hook: str) -> RenderedBroadcast:
    """Render [GAME], [HOOK], and #GAME_TAG placeholders across title, description, and tags."""
    game_clean = sanitize_text(game)
    hook_clean = sanitize_text(hook)
    game_tag = make_game_tag(game_clean)

    def _sub(text: str) -> str:
        out = text
        if game_clean:
            out = out.replace("[GAME]", game_clean).replace("#GAME_TAG", game_tag)
        out = out.replace("[HOOK]", hook_clean)
        return sanitize_text(out)

    title = _sub(preset.title_template)
    if not hook_clean:
        title = clean_dangling_separators(title)

    description = dedupe_hashtags_in_description(_sub(preset.description_template))
    raw_tags = [_sub(tag) for tag in preset.tags]
    tags, trimmed_count = trim_tags_to_budget(raw_tags)

    return RenderedBroadcast(
        title=title,
        description=description,
        tags=tags,
        tags_length=youtube_tag_length(tags),
        tags_trimmed=trimmed_count,
    )


def build_video_snippet(
    *,
    title: str,
    description: str,
    tags: list[str],
    category_id: str,
    default_lang: str,
    default_audio_lang: str,
) -> dict[str, Any]:
    """Build videos.update snippet; omit defaultAudioLanguage when empty so YouTube auto-detects."""
    snippet: dict[str, Any] = {
        "title": title,
        "description": description,
        "tags": tags,
        "categoryId": str(category_id),
        "defaultLanguage": default_lang,
    }
    audio_lang = default_audio_lang.strip()
    if audio_lang:
        snippet["defaultAudioLanguage"] = audio_lang
    return snippet


def extract_hashtags(text: str) -> list[str]:
    """Extract all #hashtag tokens from text."""
    return re.findall(r"#[A-Za-z0-9_]+", text)


def validate_rendered_limits(title: str, description: str, tags: list[str]) -> list[str]:
    """Validate generic YouTube API constraints and placeholder completeness."""
    issues: list[str] = []
    if not title.strip():
        issues.append("title is empty")
    if len(title) > MAX_TITLE_LENGTH:
        issues.append(f"title exceeds {MAX_TITLE_LENGTH} chars ({len(title)})")
    if len(description) > MAX_DESCRIPTION_LENGTH:
        issues.append(f"description exceeds {MAX_DESCRIPTION_LENGTH} chars ({len(description)})")
    if "[" in title or "]" in title:
        issues.append("unrendered placeholder in title")
    if "[GAME]" in description or "[HOOK]" in description or "#GAME_TAG" in description:
        issues.append("unrendered placeholder in description")
    if "<" in title or ">" in title or "<" in description or ">" in description:
        issues.append("contains disallowed < or > character")

    tag_len = youtube_tag_length(tags)
    if tag_len > MAX_TAG_BUDGET:
        issues.append(f"tag budget exceeded ({tag_len}/{MAX_TAG_BUDGET})")

    hashtags = extract_hashtags(description)
    lowered = [h.lower() for h in hashtags]
    dup_hashtags = sorted({h for h in lowered if lowered.count(h) > 1})
    if dup_hashtags:
        issues.append(f"duplicate hashtags: {dup_hashtags}")

    return issues


def lint_channel_preset(
    preset: Preset,
    rendered: RenderedBroadcast,
    *,
    audio_lang_omitted: bool,
) -> list[str]:
    """Apply personal channel SEO/formatting lint rules (enabled via --lint-channel)."""
    issues: list[str] = []
    title = rendered.title
    desc = rendered.description
    opening = desc.splitlines()[0] if desc else ""
    hashtags = extract_hashtags(desc)
    tags = rendered.tags

    if LANGUAGE_TAG_RE.search(title):
        issues.append("language tag found in title")
    if len(title) >= 70:
        issues.append(f"title >= 70 chars ({len(title)})")
    if len(opening) >= 125:
        issues.append(f"opening line >= 125 chars ({len(opening)})")
    if "english" not in opening.lower() or "hindi" not in opening.lower():
        issues.append("opening line missing English & Hindi mention")
    if not audio_lang_omitted:
        issues.append("defaultAudioLanguage was NOT omitted when preset value is empty")
    if preset.default_audio_language != "":
        issues.append("defaultAudioLanguage should be ''")
    if "#hindilive" in [h.lower() for h in hashtags]:
        issues.append("#HindiLive still present")
    if not (4 <= len(hashtags) <= 5):
        issues.append(f"expected 4-5 hashtags, got {len(hashtags)}")
    if not (7 <= len(tags) <= 10):
        issues.append(f"expected 7-10 tags, got {len(tags)}")

    return issues
