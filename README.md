# YouTube Broadcast Preset Manager

Local Python CLI tool that creates YouTube Live broadcasts from game-specific JSON presets, prepares thumbnails, and safely synchronizes metadata across local OBS Studio profiles.

## Architecture

- `create_broadcast.py` — Thin backward-compatible CLI shim (`sys.exit(main())`).
- `broadcast_manager/`
  - `models.py` — Dataclasses (`Preset`, `RenderedBroadcast`, `PreparedThumbnail`, `BroadcastRequest`, `BroadcastResult`, `ObsSyncResult`, `DryRunItem`, `DryRunReport`) and custom exceptions (`PresetValidationError`, `ThumbnailError`, `PartialBroadcastError`).
  - `presets.py` — Strict JSON schema/type validation, placeholder rendering (`[GAME]`, `[HOOK]`, `#GAME_TAG`), empty-hook dangling separator cleanup, tag/hashtag deduplication & YouTube 500-char budget trimming, and optional `--lint-channel` rules.
  - `thumbnail.py` — Path cleaning/resolution, shared extension check (`ALLOWED_THUMB_EXTS`), EXIF transpose, 16:9 center-crop, pre- and post-crop minimum width validation (`>= 640 px`), strict JPEG byte-limit compression (`50 MB` limit with quality step-down and downscale fallback), temp-file cleanup, and persistent OBS thumbnail caching (`thumbnails/.obs_last_thumb.(jpg|png)`).
  - `youtube_api.py` — OAuth authentication (`client_secret.json` / `token.json` with sanitized error messages), stream listing, broadcast insert (`enableAutoStart` / `enableAutoStop`), `videos().update(part="snippet")`, thumbnail upload, binding, deletion, and bounded retries (up to 2 retries, 1.5s delay) on transient `HTTP 404` propagation delays.
  - `obs_sync.py` — OBS profile discovery, running-process check (`obs64.exe`), line-preserving INI section updates (preserving UTF-8 BOM, CRLF/LF endings, and unrelated sections), `basic.ini.bak` backup creation, atomic temp-file replacement via `os.replace()`, and `RememberSettings=true`.
  - `core.py` — UI-agnostic orchestration (`create_broadcast`, `delete_broadcast`, `run_dry_run`, `run_self_tests`) with zero `print()` or `input()` calls; supports an optional `on_progress` callback for CLI or future PySide6 workers.
  - `cli.py` — Interactive prompts, immediate input validation loops, `--dry-run`, `--lint-channel`, and `PartialBroadcastError` deletion prompt.

## Usage

Run using the local virtual environment:

```powershell
# Interactive broadcast setup
.\.venv\Scripts\python.exe create_broadcast.py

# Generic dry-run validation + self-tests + OBS target check (no API/file writes)
.\.venv\Scripts\python.exe create_broadcast.py --dry-run

# Dry-run including personal channel lint rules (EN/HI opening, title < 70, tag/hashtag counts)
.\.venv\Scripts\python.exe create_broadcast.py --dry-run --lint-channel
```

## Manual Go Live Behavior

Both `enableAutoStart` and `enableAutoStop` default to `false` across all presets (and in the API payload if omitted from custom presets). You remain in full control and click **Go Live** and **End Stream** manually in YouTube Studio / OBS.

> **Workflow Warning:** Because this tool creates the YouTube Live broadcast via the Data API, select the **existing broadcast** in OBS (or stream directly to the bound stream key) instead of clicking **Create Broadcast** again inside OBS.

## OBS Studio Sync Behavior

- **Close OBS before syncing:** When `obs64.exe` is running, `obs_sync.py` skips writing `basic.ini` by default so OBS does not overwrite changes on exit or profile switch. Close OBS before running (or pass `obs_force_while_running=True` programmatically if you explicitly want to override).
- Each profile's `basic.ini` is backed up to `basic.ini.bak` and updated atomically via a temp file + `os.fsync()` + `os.replace()`, preserving UTF-8 BOM, line endings, and all non-`[YouTube]` sections.
- Writes `RememberSettings=true` alongside `Title`, `Description`, `Privacy`, `CategoryID`, `Latency`, `MadeForKids`, `DVR`, and `ThumbnailFile`.
- Cropped or converted (`.webp` / oversize) thumbnails are copied to `thumbnails/.obs_last_thumb.(jpg|png)` so OBS never points to a deleted temp file or unsupported `.webp` path.

## Security Hygiene

- Place your Google Cloud Desktop OAuth file at `client_secret.json`; cached credentials are stored in `token.json`.
- `.gitignore` excludes `client_secret*.json`, `credentials*.json`, `token*.json`, `token.pickle`, `.env*`, `.venv/`, `review_bundle/`, `thumbnails/.obs_last_thumb.*`, and `*.bak`.
