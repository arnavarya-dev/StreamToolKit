"""UI-agnostic orchestration for broadcast creation, deletion, dry-run validation, and self-tests."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from googleapiclient.errors import HttpError
from PIL import Image

from . import obs_sync, presets as preset_mod, thumbnail as thumb_mod, youtube_api
from .models import (
    BroadcastRequest,
    BroadcastResult,
    DryRunItem,
    DryRunReport,
    PartialBroadcastError,
    PresetValidationError,
    ThumbnailError,
)


def _emit(on_progress: Callable[[str], None] | None, message: str) -> None:
    if on_progress is not None:
        on_progress(message)


def create_broadcast(
    youtube: Any,
    request: BroadcastRequest,
    *,
    on_progress: Callable[[str], None] | None = None,
    thumbnails_dir: Path = thumb_mod.THUMBNAILS_DIR,
    obs_profiles_override: list[Path] | None = None,
    obs_running_override: bool | None = None,
) -> BroadcastResult:
    """Create a YouTube Live broadcast, update metadata, upload thumbnail, bind stream, and sync OBS.

    Validates limits and prepares any missing thumbnail BEFORE calling liveBroadcasts().insert().
    Cleans up temporary thumbnail files in a finally block on all exit paths.
    Raises PartialBroadcastError if any step fails after liveBroadcasts().insert() succeeds.
    """
    preset = request.preset
    title = preset_mod.sanitize_text(request.title)
    description = preset_mod.sanitize_text(request.rendered.description)
    tags, trimmed = preset_mod.trim_tags_to_budget(request.rendered.tags)

    if trimmed:
        _emit(
            on_progress,
            f"[INFO] Trimmed {trimmed} overflow tag(s) to stay within YouTube's 500-char limit.",
        )

    if not title:
        raise ValueError("Stream title cannot be empty.")
    if len(title) > preset_mod.MAX_TITLE_LENGTH:
        raise ValueError(
            f"Title is {len(title)} chars (YouTube max is {preset_mod.MAX_TITLE_LENGTH}). "
            f"Shorten it and retry."
        )
    if len(description) > preset_mod.MAX_DESCRIPTION_LENGTH:
        raise ValueError(
            f"Description is {len(description)} chars (YouTube max is {preset_mod.MAX_DESCRIPTION_LENGTH})."
        )
    if request.privacy_status not in preset_mod.VALID_PRIVACY:
        raise ValueError(
            f"Invalid privacyStatus '{request.privacy_status}'. "
            f"Expected one of {preset_mod.VALID_PRIVACY}."
        )
    if preset.latency_preference not in preset_mod.VALID_LATENCY:
        raise ValueError(
            f"Invalid latencyPreference '{preset.latency_preference}'. "
            f"Expected one of {preset_mod.VALID_LATENCY}."
        )

    prepared = request.prepared_thumbnail
    try:
        # Resolve & prepare preset fallback thumbnail before insert if caller did not supply one
        if prepared is None and preset.thumbnail.strip():
            fallback_src = thumb_mod.resolve_thumbnail_path(
                preset.thumbnail,
                allow_external=False,
                thumbnails_dir=thumbnails_dir,
            )
            if fallback_src is not None:
                prepared = thumb_mod.prepare_thumbnail(fallback_src)

        _emit(
            on_progress,
            f"Creating broadcast (enableAutoStart={preset.enable_auto_start}, "
            f"enableAutoStop={preset.enable_auto_stop})...",
        )
        broadcast = youtube_api.insert_broadcast(
            youtube,
            title=title,
            description=description,
            privacy_status=request.privacy_status,
            made_for_kids=preset.made_for_kids,
            enable_dvr=preset.enable_dvr,
            latency_preference=preset.latency_preference,
            enable_auto_start=preset.enable_auto_start,
            enable_auto_stop=preset.enable_auto_stop,
        )
        broadcast_id = str(broadcast["id"])
        studio_url = f"https://studio.youtube.com/video/{broadcast_id}/livestreaming"
        watch_url = f"https://www.youtube.com/watch?v={broadcast_id}"
        _emit(on_progress, f"[OK] Broadcast created: {broadcast_id}")

        video_snippet = preset_mod.build_video_snippet(
            title=title,
            description=description,
            tags=tags,
            category_id=preset.category_id,
            default_lang=preset.default_language,
            default_audio_lang=preset.default_audio_language,
        )
        audio_info = video_snippet.get("defaultAudioLanguage")

        current_step = "videos.update"
        try:
            youtube_api.update_video_metadata(
                youtube,
                broadcast_id=broadcast_id,
                snippet=video_snippet,
                on_progress=on_progress,
            )
            audio_label = audio_info if audio_info is not None else "<omitted/auto-detect>"
            _emit(
                on_progress,
                f"[OK] Metadata updated (categoryId={preset.category_id}, "
                f"defaultLanguage={preset.default_language}, defaultAudioLanguage={audio_label}, "
                f"{len(tags)} tags, {preset_mod.youtube_tag_length(tags)}/500 chars).",
            )

            thumbnail_uploaded = False
            if prepared is not None:
                current_step = "thumbnails.set"
                youtube_api.upload_thumbnail(
                    youtube,
                    broadcast_id=broadcast_id,
                    upload_path=prepared.upload_path,
                    mime_type=prepared.mime_type,
                    on_progress=on_progress,
                )
                thumbnail_uploaded = True
                _emit(
                    on_progress,
                    f"[OK] Thumbnail uploaded: {prepared.source_path.name} ({prepared.mime_type})",
                )

            if request.stream_id:
                current_step = "liveBroadcasts.bind"
                youtube_api.bind_broadcast(
                    youtube,
                    broadcast_id=broadcast_id,
                    stream_id=request.stream_id,
                    on_progress=on_progress,
                )
                bound_label = request.stream_title or request.stream_id
                _emit(on_progress, f"[OK] Bound to stream: {bound_label} ({request.stream_id})")
        except Exception as exc:
            formatted = youtube_api.format_http_error(exc) if isinstance(exc, HttpError) else str(exc)
            raise PartialBroadcastError(
                broadcast_id=broadcast_id,
                studio_url=studio_url,
                failed_step=current_step,
                cause=formatted,
            ) from exc

        obs_thumb_path: Path | None = None
        if prepared is not None:
            try:
                obs_thumb_path = thumb_mod.persist_obs_thumbnail(
                    prepared,
                    thumbnails_dir=thumbnails_dir,
                )
            except OSError as exc:
                _emit(
                    on_progress,
                    f"[WARN] Could not cache OBS thumbnail ({exc}); syncing OBS without thumbnail.",
                )
                obs_thumb_path = None

        sync_result = obs_sync.sync_obs_profiles(
            title=title,
            description=description,
            privacy_status=request.privacy_status,
            category_id=preset.category_id,
            latency=preset.latency_preference,
            made_for_kids=preset.made_for_kids,
            enable_dvr=preset.enable_dvr,
            thumb_path=obs_thumb_path,
            force_while_running=request.obs_force_while_running,
            on_progress=on_progress,
            profiles_override=obs_profiles_override,
            obs_running_override=obs_running_override,
        )

        return BroadcastResult(
            broadcast_id=broadcast_id,
            title=title,
            privacy_status=request.privacy_status,
            studio_url=studio_url,
            watch_url=watch_url,
            stream_id=request.stream_id,
            stream_title=request.stream_title,
            category_id=preset.category_id,
            default_language=preset.default_language,
            default_audio_language=audio_info,
            tags_count=len(tags),
            tags_length=preset_mod.youtube_tag_length(tags),
            enable_auto_start=preset.enable_auto_start,
            enable_auto_stop=preset.enable_auto_stop,
            thumbnail_uploaded=thumbnail_uploaded,
            obs_sync=sync_result,
        )
    finally:
        if prepared is not None and prepared.cleanup():
            _emit(on_progress, f"[INFO] Cleaned up temporary thumbnail file: {prepared.upload_path.name}")


def delete_broadcast(
    youtube: Any,
    broadcast_id: str,
    *,
    on_progress: Callable[[str], None] | None = None,
) -> None:
    """Delete a YouTube broadcast by ID."""
    _emit(on_progress, f"Deleting broadcast {broadcast_id}...")
    youtube_api.delete_broadcast(youtube, broadcast_id)
    _emit(on_progress, f"[OK] Deleted broadcast: {broadcast_id}")


def run_self_tests() -> tuple[list[str], list[str]]:
    """Run synthetic non-destructive self-tests across thumbnails, presets, and INI sync."""
    passed: list[str] = []
    failed: list[str] = []

    def _check(label: str, fn: Callable[[], None]) -> None:
        try:
            fn()
            passed.append(f"{label}: PASS")
        except Exception as exc:
            failed.append(f"{label}: FAIL ({exc})")

    with tempfile.TemporaryDirectory(prefix="yt_bm_selftest_") as td:
        tdir = Path(td)
        ok_jpg = tdir / "ok_16x9.jpg"
        Image.new("RGB", (1280, 720), (40, 80, 140)).save(ok_jpg, format="JPEG", quality=92)

        # 1. Path quote/whitespace stripping & external full path resolution
        def _test_path_parsing() -> None:
            assert thumb_mod.clean_dragged_path(f'  "{ok_jpg}"  ') == str(ok_jpg)
            assert thumb_mod.clean_dragged_path(f" '{ok_jpg}' ") == str(ok_jpg)
            assert thumb_mod.resolve_thumbnail_path(f'"{ok_jpg}"', allow_external=True) == ok_jpg.resolve()

        _check("Path parsing (quotes/whitespace/full path)", _test_path_parsing)

        # 2. 16:9 JPG passthrough (no re-encode)
        def _test_passthrough() -> None:
            prep = thumb_mod.prepare_thumbnail(ok_jpg)
            assert prep.upload_path == ok_jpg
            assert prep.mime_type == "image/jpeg"
            assert prep.is_temp_file is False

        _check("16:9 JPG passthrough (no re-encode)", _test_passthrough)

        # 3. 21:9 -> 16:9 center-crop (3440x1440 -> 2560x1440) & temp cleanup
        def _test_ultrawide_crop() -> None:
            uw_png = tdir / "uw_21x9.png"
            Image.new("RGB", (3440, 1440), (180, 60, 40)).save(uw_png, format="PNG")
            prep = thumb_mod.prepare_thumbnail(uw_png)
            try:
                assert prep.is_temp_file is True and prep.mime_type == "image/png"
                with Image.open(uw_png) as orig_im, Image.open(prep.upload_path) as crop_im:
                    assert orig_im.size == (3440, 1440)
                    assert crop_im.size == (2560, 1440)
            finally:
                prep.cleanup()
            assert not prep.upload_path.exists()

        _check("21:9 -> 16:9 center-crop (3440x1440 -> 2560x1440) & temp cleanup", _test_ultrawide_crop)

        # 4. .webp -> .jpg conversion (RGBA safe) & temp cleanup
        def _test_webp_conv() -> None:
            wp = tdir / "shot.webp"
            Image.new("RGBA", (1280, 720), (20, 120, 90, 200)).save(wp, format="WEBP")
            prep = thumb_mod.prepare_thumbnail(wp)
            try:
                assert prep.is_temp_file is True and prep.mime_type == "image/jpeg"
                assert prep.upload_path.suffix == ".jpg"
                with Image.open(prep.upload_path) as conv_im:
                    assert conv_im.format == "JPEG" and conv_im.size == (1280, 720)
                # Ensure persistent OBS copy is a .jpg inside temp thumbs dir (never .webp)
                obs_copy = thumb_mod.persist_obs_thumbnail(prep, thumbnails_dir=tdir / "thumbs")
                assert obs_copy.suffix == ".jpg" and obs_copy.is_file()
            finally:
                prep.cleanup()
            assert not prep.upload_path.exists()

        _check(".webp -> .jpg conversion (RGBA safe), OBS copy & temp cleanup", _test_webp_conv)

        # 5. Width < 640px rejection BEFORE crop AND AFTER crop (800x300 -> 533x300)
        def _test_min_width() -> None:
            tiny = tdir / "tiny.jpg"
            Image.new("RGB", (480, 270), (10, 10, 10)).save(tiny, format="JPEG")
            try:
                thumb_mod.prepare_thumbnail(tiny)
                raise AssertionError("Expected pre-crop <640px image to raise ThumbnailError")
            except ThumbnailError:
                pass

            wide_short = tdir / "wide_short.jpg"
            Image.new("RGB", (800, 300), (10, 20, 30)).save(wide_short, format="JPEG")
            try:
                thumb_mod.prepare_thumbnail(wide_short)
                raise AssertionError("Expected post-crop 533x300 image to raise ThumbnailError")
            except ThumbnailError:
                pass

        _check("Width < 640px rejection (pre-crop 480x270 & post-crop 800x300 -> 533x300)", _test_min_width)

        # 6. Strict byte-limit JPEG compression, downscale fallback & impossible-limit cleanup
        def _test_jpeg_limit_and_downscale() -> None:
            assert thumb_mod.MAX_THUMBNAIL_BYTES == 50 * 1024 * 1024

            noisy = tdir / "big_noisy.jpg"
            Image.effect_noise((1280, 720), 90).convert("RGB").save(noisy, format="JPEG", quality=95)
            # First test standard quality step-down
            limit_q = noisy.stat().st_size - 1
            prep_q = thumb_mod.prepare_thumbnail(noisy, max_bytes=limit_q)
            try:
                assert prep_q.is_temp_file is True and prep_q.mime_type == "image/jpeg"
                assert prep_q.upload_path.stat().st_size <= limit_q
            finally:
                prep_q.cleanup()
            assert not prep_q.upload_path.exists()

            # Force downscale fallback: measure size at quality=20 full-res, set limit strictly below it
            probe_q20 = tdir / "probe_q20.jpg"
            with Image.open(noisy) as im:
                im.save(probe_q20, format="JPEG", quality=20, optimize=True)
            downscale_limit = probe_q20.stat().st_size - 5000
            assert downscale_limit > 10000
            prep_ds = thumb_mod.prepare_thumbnail(noisy, max_bytes=downscale_limit)
            try:
                assert prep_ds.upload_path.stat().st_size <= downscale_limit
                assert prep_ds.final_size[0] < 1280
                assert prep_ds.final_size[0] >= 640
            finally:
                prep_ds.cleanup()
            assert not prep_ds.upload_path.exists()

            # Impossible limit must raise ThumbnailError and leave zero yt_thumb_* temp files
            sys_tmp = Path(tempfile.gettempdir())
            before_tmp = set(sys_tmp.glob("yt_thumb_*"))
            try:
                thumb_mod.prepare_thumbnail(noisy, max_bytes=100)
                raise AssertionError("Expected impossible 100-byte limit to raise ThumbnailError")
            except ThumbnailError:
                pass
            after_tmp = set(sys_tmp.glob("yt_thumb_*"))
            assert after_tmp == before_tmp, f"Leaked temp file(s): {after_tmp - before_tmp}"

        _check("50MB limit constant, strict JPEG compression, downscale fallback & error cleanup", _test_jpeg_limit_and_downscale)

        # 7. Empty [HOOK] dangling separator cleanup
        def _test_empty_hook_cleanup() -> None:
            base = {
                "name": "Test",
                "defaultGame": "Elden Ring Nightreign",
                "defaultHook": "",
                "titleTemplate": "[HOOK] | [GAME] Live",
                "descriptionTemplate": "[GAME] live",
                "tags": ["[GAME]"],
                "categoryId": "20",
                "privacyStatus": "unlisted",
                "latencyPreference": "ultraLow",
                "enableDvr": True,
                "madeForKids": False,
                "defaultLanguage": "en",
                "defaultAudioLanguage": "",
                "thumbnail": "",
            }
            p1 = preset_mod.parse_preset(tdir / "p1.json", base)
            assert preset_mod.render_preset(p1, "Elden Ring Nightreign", "").title == "Elden Ring Nightreign Live"
            assert preset_mod.render_preset(p1, "Elden Ring Nightreign", "   ").title == "Elden Ring Nightreign Live"

            p2 = preset_mod.parse_preset(tdir / "p2.json", {**base, "titleTemplate": "[GAME]: [HOOK] | Live"})
            assert preset_mod.render_preset(p2, "Elden Ring", "").title == "Elden Ring | Live"

            p3 = preset_mod.parse_preset(tdir / "p3.json", {**base, "titleTemplate": "[GAME] — [HOOK]"})
            assert preset_mod.render_preset(p3, "Spider-Man: Miles Morales", "").title == "Spider-Man: Miles Morales"

        _check("Empty [HOOK] dangling separator cleanup", _test_empty_hook_cleanup)

        # 8. Strict preset validation rejects "enableDvr": "false" and non-list tags
        def _test_strict_validation() -> None:
            valid = {
                "name": "Valid",
                "defaultGame": "",
                "defaultHook": "Hook",
                "titleTemplate": "[HOOK] | [GAME]",
                "descriptionTemplate": "Desc",
                "tags": ["[GAME]"],
                "categoryId": "20",
                "privacyStatus": "unlisted",
                "latencyPreference": "ultraLow",
                "enableDvr": True,
                "madeForKids": False,
                "defaultLanguage": "en",
                "defaultAudioLanguage": "",
                "thumbnail": "",
            }
            bad_dvr = {**valid, "enableDvr": "false"}
            try:
                preset_mod.parse_preset(tdir / "bad_dvr.json", bad_dvr)
                raise AssertionError("Expected string enableDvr to be rejected")
            except PresetValidationError:
                pass

            bad_tags = {**valid, "tags": "tag1, tag2"}
            try:
                preset_mod.parse_preset(tdir / "bad_tags.json", bad_tags)
                raise AssertionError("Expected non-list tags to be rejected")
            except PresetValidationError:
                pass

            bad_auto = {**valid, "enableAutoStart": "true"}
            try:
                preset_mod.parse_preset(tdir / "bad_auto.json", bad_auto)
                raise AssertionError("Expected non-bool enableAutoStart to be rejected")
            except PresetValidationError:
                pass

            parsed_defaults = preset_mod.parse_preset(tdir / "defaults.json", valid)
            assert parsed_defaults.enable_auto_start is False
            assert parsed_defaults.enable_auto_stop is False

        _check("Strict preset validation (bool enableDvr/autoStart, list tags)", _test_strict_validation)

        # 9. update_ini_section_exact() preserves UTF-8 BOM, CRLF, unrelated sections, writes RememberSettings=true
        def _test_ini_sync() -> None:
            prof_dir = tdir / "obs_profile"
            prof_dir.mkdir()
            ini_file = prof_dir / "basic.ini"
            orig_bytes = (
                "\ufeff[General]\r\nName=Test\r\n\r\n"
                "[YouTube]\r\nTitle=Old\r\nAutoStart=false\r\n\r\n"
                "[Video]\r\nBaseCX=2560\r\n"
            ).encode("utf-8")
            ini_file.write_bytes(orig_bytes)

            # Verify skip when OBS running
            skipped = obs_sync.sync_obs_profiles(
                title="New Title",
                description="Line 1\nLine 2",
                privacy_status="unlisted",
                category_id="20",
                latency="ultraLow",
                made_for_kids=False,
                enable_dvr=True,
                thumb_path=None,
                profiles_override=[prof_dir],
                obs_running_override=True,
            )
            assert skipped.updated_profiles == [] and skipped.skipped_profiles == ["obs_profile"]
            assert ini_file.read_bytes() == orig_bytes

            # Verify atomic update preserves BOM, CRLF, unrelated sections, RememberSettings=true, and writes .bak
            synced = obs_sync.sync_obs_profiles(
                title="New Title",
                description="Line 1\nLine 2",
                privacy_status="unlisted",
                category_id="20",
                latency="ultraLow",
                made_for_kids=False,
                enable_dvr=True,
                thumb_path=None,
                profiles_override=[prof_dir],
                obs_running_override=False,
            )
            assert synced.updated_profiles == ["obs_profile"]
            new_raw = ini_file.read_bytes()
            assert new_raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM was lost"
            assert b"\r\n" in new_raw and b"\n" not in new_raw.replace(b"\r\n", b""), "CRLF not preserved"
            decoded = new_raw.decode("utf-8-sig")
            assert "[General]\r\nName=Test" in decoded
            assert "[Video]\r\nBaseCX=2560" in decoded
            assert "AutoStart=false" in decoded
            assert "Title=New Title" in decoded
            assert "Description=Line 1\\nLine 2" in decoded
            assert "RememberSettings=true" in decoded
            assert (prof_dir / "basic.ini.bak").read_bytes() == orig_bytes

        _check("INI sync (UTF-8 BOM, CRLF, unrelated sections, RememberSettings=true, .bak & skip-when-running)", _test_ini_sync)

    return passed, failed


def run_dry_run(
    *,
    presets_dir: Path = preset_mod.PRESETS_DIR,
    lint_channel: bool = False,
) -> DryRunReport:
    """Validate and preview all presets, run self-tests, and inspect OBS sync targets."""
    report = DryRunReport(lint_channel=lint_channel)
    loaded_presets, load_errors = preset_mod.load_presets(presets_dir)
    report.load_errors = load_errors
    report.failures += len(load_errors)

    for preset in loaded_presets:
        sample_game = preset.default_game.strip() or preset_mod.DRY_RUN_SAMPLE_GAMES.get(preset.path.name, "")
        sample_hook = preset.default_hook.strip()
        rendered = preset_mod.render_preset(preset, sample_game, sample_hook)

        api_snippet = preset_mod.build_video_snippet(
            title=rendered.title,
            description=rendered.description,
            tags=rendered.tags,
            category_id=preset.category_id,
            default_lang=preset.default_language,
            default_audio_lang=preset.default_audio_language,
        )
        audio_omitted = "defaultAudioLanguage" not in api_snippet
        opening = rendered.description.splitlines()[0] if rendered.description else ""
        hashtags = preset_mod.extract_hashtags(rendered.description)

        issues = preset_mod.validate_rendered_limits(
            rendered.title,
            rendered.description,
            rendered.tags,
        )
        if lint_channel:
            issues.extend(
                preset_mod.lint_channel_preset(
                    preset,
                    rendered,
                    audio_lang_omitted=audio_omitted,
                )
            )

        passed = not issues
        if not passed:
            report.failures += 1

        report.items.append(
            DryRunItem(
                filename=preset.path.name,
                preset_name=preset.name,
                passed=passed,
                title=rendered.title,
                title_length=len(rendered.title),
                category_id=preset.category_id,
                default_language=preset.default_language,
                default_audio_language_omitted=audio_omitted,
                privacy_status=preset.privacy_status,
                opening_line=opening,
                opening_length=len(opening),
                hashtags=hashtags,
                tags=rendered.tags,
                tags_length=rendered.tags_length,
                tags_trimmed=rendered.tags_trimmed,
                enable_auto_start=preset.enable_auto_start,
                enable_auto_stop=preset.enable_auto_stop,
                issues=issues,
            )
        )

    passed_tests, failed_tests = run_self_tests()
    report.self_test_results = passed_tests
    report.self_test_failures = failed_tests
    report.failures += len(failed_tests)

    profiles, err = obs_sync.discover_obs_profiles()
    report.obs_profiles = profiles
    report.obs_discovery_error = err
    report.obs_running = obs_sync.is_obs_running() if not err else False

    return report
