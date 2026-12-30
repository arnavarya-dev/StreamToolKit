# Architectural Decisions & Constraints (`StreamToolKit` / `broadcast-presets`)

This file captures durable architectural decisions, guardrails, and future plans so new agents/contributors do not re-litigate resolved choices.

## 2026-12-26 — Modular Package Architecture & UI-Agnostic Core
- **Decision:** Keep `create_broadcast.py` as a thin `sys.exit(main())` shim delegating to `broadcast_manager/` (`__init__.py`, `models.py`, `presets.py`, `thumbnail.py`, `youtube_api.py`, `obs_sync.py`, `core.py`, `cli.py`).
- **Constraint:** Zero `print()` and zero `input()` calls outside `broadcast_manager/cli.py`. Use `on_progress: Callable[[str], None] | None = None` callbacks and typed dataclasses/exceptions (`PresetValidationError`, `ThumbnailError`, `PartialBroadcastError`).
- **Deferred:** Consider a PySide6 desktop UI (`broadcast_manager/gui.py`) running `core.py` inside `QThread` / `QRunnable` workers, only if requested. OBS plugin evaluation is also deferred.

## 2026-12-26 — Manual Go Live & YouTube API Safety
- **Decision:** Default `enableAutoStart` and `enableAutoStop` to `false` in preset schema validation, all presets, and `liveBroadcasts.insert()` `contentDetails` for manual operation. Custom presets can override these defaults. Keep both flags false for manual start and stop.
- **Decision:** Complete all prompts and validations (title `1..100`, description `<= 5000`, thumbnail preparation, OAuth, `list_live_streams()`, stream selection) before calling `liveBroadcasts.insert()`.
- **Decision:** Send `part="snippet"` only on `videos().update()` (status is already set on insert).
- **Decision:** Retry post-insert YouTube calls (`videos.update`, `thumbnails.set`, `liveBroadcasts.bind`) up to 2 times with a 1.5s delay strictly on transient `HTTP 404` propagation errors; wrap any post-insert failure in `PartialBroadcastError` and offer optional deletion in the CLI.
- **Constraint:** Sanitize OAuth/token exceptions before emitting them; write `token.json` atomically; never read, log, commit, or push `client_secret*.json` or `token*.json`.
- **Workflow Constraint:** Because broadcasts are created via API, select the existing broadcast in OBS (or stream to the bound stream key) instead of clicking Create Broadcast again in OBS.

## 2026-12-26 — Strict Preset Schema & Channel Lint Separation
- **Decision:** Validate preset JSON files strictly (`isinstance(v, bool)` for booleans, `list[str]` for `tags`, allowed enums for `privacyStatus`/`latencyPreference`, non-empty numeric string `categoryId`, `str` for string fields). Never coerce `"false"` via `bool()`.
- **Decision:** Keep generic validation/self-tests in `--dry-run` and isolate personal channel SEO/formatting checks (mixed English/Hindi opening line, title `< 70`, opening `< 125`, 4–5 hashtags, 7–10 tags, empty `defaultAudioLanguage`, no `#HindiLive`) behind `--lint-channel`.
- **Decision:** Keep `defaultAudioLanguage` as `""` and omit it from `videos.update` when empty so YouTube auto-detects mixed English/Hindi commentary. Avoid language tags like `(Hindi)` in titles.
- **Decision:** Clean dangling leading/trailing separators and repeated delimiter runs on titles only when `[HOOK]` renders empty, preserving internal punctuation inside game names.
- **Decision:** Keep presets free of placeholder URLs (`[Add Twitch URL]`, `[Add Discord URL]`) and avoid hardcoding unrelated game tags into generic category presets.

## 2026-12-26 — Thumbnail Processing & OBS Persistence
- **Decision:** Keep `MAX_THUMBNAIL_BYTES = 50 * 1024 * 1024` (50 MB project cap). Do NOT reduce to 2 MB.
- **Decision:** Share extension validation via `ALLOWED_THUMB_EXTS` (`.jpg`, `.jpeg`, `.png`, `.webp`), apply EXIF transpose, center-crop to 16:9, enforce minimum `640px` width both BEFORE and AFTER cropping, step JPEG quality `92 -> 20 (-=5)`, downscale preserving aspect ratio down to `640px` if needed, verify `size <= max_bytes`, and unlink temp files on every exit path.
- **Decision:** Never write `.webp` or ephemeral temp paths into OBS `ThumbnailFile=`. Persist converted/cropped copies atomically to `thumbnails/.obs_last_thumb.(jpg|png)`, and treat `OSError` during OBS thumbnail caching as a non-fatal warning (`obs_thumb_path = None`) so it never masks a created YouTube broadcast.

## 2026-12-26 — Safe OBS `basic.ini` Sync
- **Decision:** Update `[YouTube]` keys (`Title`, `Description`, `Privacy`, `CategoryID`, `Latency`, `MadeForKids`, `DVR`, `ThumbnailFile`, `RememberSettings=true`) across all OBS profiles using a line-preserving updater that preserves UTF-8 BOM, original EOL (`\r\n` vs `\n`), and all unrelated sections/keys (including `RefreshToken`, `Token`, `AutoStart`, `AutoStop`).
- **Decision:** Back up each `basic.ini` to `basic.ini.bak`, write atomically via same-directory temp file + `os.fsync()` + `os.replace()`, and skip syncing whenever `obs64.exe` is running (never use the override).
- **Compatibility:** Preserve comments, key case and unrelated settings during updates. OBS profile auto-start and auto-stop settings are independent of the preset payload and are left unchanged. Check them separately.
- **Known limitation:** The programmatic request flag `obs_force_while_running` bypasses the running-process check. Close OBS before syncing.
- **Deferred:** Evaluate OBS WebSocket if live updates become necessary.

## Repository hygiene and verification

- Exclude credentials, local OBS files, generated thumbnails, backups, virtual environments and review bundles from version control.
- Keep minimum dependency versions in `requirements.txt`. The Windows launcher resolves `.venv/Scripts/python.exe` relative to its own directory.
- Run `--dry-run` to validate presets and run offline self-tests. Add `--lint-channel` for channel-specific checks. Profile discovery does not verify live writes or YouTube integration.
