"""Interactive CLI frontend for the modular YouTube broadcast preset manager."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from googleapiclient.errors import HttpError

from . import core, presets as preset_mod, thumbnail as thumb_mod, youtube_api
from .models import (
    BroadcastRequest,
    PartialBroadcastError,
    PreparedThumbnail,
    Preset,
    ThumbnailError,
)


def prompt_select_preset(loaded_presets: list[Preset]) -> Preset | None:
    """Display numbered preset menu sorted alphabetically and return user selection."""
    print("\n=== YouTube Broadcast Presets (Thekedaar) ===")
    for idx, preset in enumerate(loaded_presets, start=1):
        print(f"  {idx}. {preset.name}  [{preset.privacy_status}]  ({preset.path.name})")
    print("  0. Cancel / Exit")

    while True:
        choice = input("\nSelect preset number: ").strip()
        if choice in ("0", "q", "Q"):
            return None
        if choice.isdigit():
            num = int(choice)
            if 1 <= num <= len(loaded_presets):
                return loaded_presets[num - 1]
        print(f"Please enter a number between 1 and {len(loaded_presets)}, or 0 to exit.")


def prompt_title(default_title: str) -> str:
    """Prompt for optional title override, rejecting empty or >100-char titles immediately."""
    while True:
        raw = input("\nTitle override [Enter to accept]: ").strip()
        title = preset_mod.sanitize_text(raw) if raw else preset_mod.sanitize_text(default_title)
        if not title:
            print("[WARN] Stream title cannot be empty. Please enter a title.")
            continue
        if len(title) > preset_mod.MAX_TITLE_LENGTH:
            print(
                f"[WARN] Title is {len(title)} chars (YouTube max is {preset_mod.MAX_TITLE_LENGTH}). "
                f"Please shorten it."
            )
            continue
        if len(title) > 70:
            print(f"  [WARN] Final title is {len(title)} chars (over 70; mobile may truncate).")
        return title


def prompt_privacy(default_privacy: str) -> str:
    """Prompt for optional privacy override."""
    valid = preset_mod.VALID_PRIVACY
    while True:
        raw = input(
            f"Privacy override ({'/'.join(valid)}) [Enter to keep '{default_privacy}']: "
        ).strip().lower()
        if not raw:
            return default_privacy
        if raw in valid:
            return raw
        print(f"Invalid privacy status. Choose from: {', '.join(valid)}")


def prompt_for_thumbnail(preset_default_raw: str) -> PreparedThumbnail | None:
    """Prompt interactively for a thumbnail path (drag/paste) with preset default fallback."""
    while True:
        raw_input = input(
            "Thumbnail path [drag/paste image, or Enter for preset default/skip]: "
        )
        cleaned = thumb_mod.clean_dragged_path(raw_input)
        is_default = not cleaned

        try:
            if is_default:
                src = thumb_mod.resolve_thumbnail_path(preset_default_raw, allow_external=False)
                if src is None:
                    return None
            else:
                src = thumb_mod.resolve_thumbnail_path(cleaned, allow_external=True)
                if src is None:
                    return None

            prepared = thumb_mod.prepare_thumbnail(src)
        except ThumbnailError as exc:
            print(f"[WARN] {exc}")
            if is_default:
                print("[INFO] Skipping invalid preset default thumbnail.")
                return None
            print("Please try another image, or press Enter to skip.")
            continue

        if prepared.was_cropped:
            ow, oh = prepared.original_size
            nw, nh = prepared.final_size
            print(
                f"[INFO] Center-cropped thumbnail to 16:9: {ow}x{oh} -> {nw}x{nh} "
                f"(original untouched)."
            )
        if prepared.was_converted:
            size_mb = prepared.file_size_bytes / (1024 * 1024)
            q_info = f"quality={prepared.quality_used}, " if prepared.quality_used is not None else ""
            print(f"[INFO] Prepared JPEG thumbnail ({q_info}size={size_mb:.2f} MB).")
        return prepared


def prompt_select_stream(streams: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """Prompt user to pick a persistent YouTube live stream to bind (or skip)."""
    if not streams:
        print("[INFO] No reusable YouTube live streams found; skipping bind step.")
        return None, None

    default_stream = next(
        (s for s in streams if "default" in str(s.get("snippet", {}).get("title", "")).lower()),
        None,
    )
    if len(streams) == 1:
        stream = streams[0]
        st_title = str(stream.get("snippet", {}).get("title", stream["id"]))
        ans = input(f"\nBind broadcast to stream '{st_title}' ({stream['id']})? [Y/n]: ").strip().lower()
        return (str(stream["id"]), st_title) if ans in ("", "y", "yes") else (None, None)

    print("\nAvailable YouTube Live Streams:")
    for idx, stream in enumerate(streams, start=1):
        st_title = str(stream.get("snippet", {}).get("title", stream["id"]))
        marker = " (default)" if default_stream and stream["id"] == default_stream["id"] else ""
        print(f"  {idx}. {st_title}{marker}  [{stream['id']}]")
    print("  0. Skip binding")

    default_hint = ""
    if default_stream:
        def_idx = next(i for i, s in enumerate(streams, 1) if s["id"] == default_stream["id"])
        default_hint = f" [Enter = {def_idx}]"

    while True:
        choice = input(f"Select stream to bind{default_hint}: ").strip()
        if choice == "" and default_stream:
            return str(default_stream["id"]), str(
                default_stream.get("snippet", {}).get("title", default_stream["id"])
            )
        if choice == "0":
            return None, None
        if choice.isdigit():
            num = int(choice)
            if 1 <= num <= len(streams):
                picked = streams[num - 1]
                return str(picked["id"]), str(picked.get("snippet", {}).get("title", picked["id"]))
        print(f"Please enter 0-{len(streams)}.")


def print_dry_run_report(report: Any) -> None:
    """Render DryRunReport to stdout."""
    mode = "GENERIC + CHANNEL LINT" if report.lint_channel else "GENERIC"
    print(f"=== DRY-RUN VALIDATION ({len(report.items)} presets, {mode}, NO API or file writes) ===\n")

    for err in report.load_errors:
        print(f"[FAIL] Load/schema error: {err}")
    if report.load_errors:
        print()

    for idx, item in enumerate(report.items, start=1):
        status = "PASS" if item.passed else "FAIL"
        print(f"{idx}. [{status}] {item.filename}")
        print(f"   Title ({item.title_length} chars): {item.title}")
        print(
            f"   Cat={item.category_id} | defaultLanguage={item.default_language} | "
            f"defaultAudioLanguage_omitted={item.default_audio_language_omitted} | "
            f"Privacy={item.privacy_status} | "
            f"AutoStart={item.enable_auto_start} | AutoStop={item.enable_auto_stop}"
        )
        print(f"   Opening ({item.opening_length} chars): {item.opening_line}")
        print(f"   Hashtags ({len(item.hashtags)}): {' '.join(item.hashtags)}")
        print(
            f"   Tags ({len(item.tags)}, {item.tags_length}/500 chars, trimmed={item.tags_trimmed}): "
            f"{', '.join(item.tags)}"
        )
        if item.issues:
            print(f"   ISSUES: {'; '.join(item.issues)}")
        print()

    print("=== SELF-TESTS ===")
    for line in report.self_test_results:
        print(f"  - {line}")
    for line in report.self_test_failures:
        print(f"  [FAIL] {line}")

    print("\n=== OBS PROFILE SYNC TARGETS ===")
    if report.obs_discovery_error:
        print(f"  [WARN] {report.obs_discovery_error}")
    else:
        state = "unknown" if report.obs_running is None else str(report.obs_running)
        print(f"  OBS running (obs64.exe): {state}")
        print(f"  Detected {len(report.obs_profiles)} profile(s):")
        for profile in report.obs_profiles:
            print(f"    - {profile.name}  ({profile / 'basic.ini'})")

    if not report.passed:
        print(f"\nDRY_RUN_FAILED: {report.failures} check(s) failed.")
    else:
        print(f"\nDRY_RUN_PASSED: All {len(report.items)} preset(s) and self-tests valid.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local YouTube Live broadcast preset manager.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and preview all presets + self-tests + OBS targets without API or file writes.",
    )
    parser.add_argument(
        "--lint-channel",
        action="store_true",
        help="Enable personal channel lint rules (EN/HI opening, title < 70, hashtag/tag counts).",
    )
    args = parser.parse_args(argv)

    if args.dry_run or args.lint_channel:
        report = core.run_dry_run(lint_channel=args.lint_channel)
        print_dry_run_report(report)
        return 0 if report.passed else 1

    prepared_thumb: PreparedThumbnail | None = None
    try:
        loaded_presets, load_errors = preset_mod.load_presets()
        for err in load_errors:
            print(f"[WARN] Skipping invalid preset: {err}")
        if not loaded_presets:
            print(f"[ERROR] No valid .json presets found in: {preset_mod.PRESETS_DIR}")
            return 1

        preset = prompt_select_preset(loaded_presets)
        if preset is None:
            print("Cancelled.")
            return 0

        game_name = ""
        if preset.needs_game:
            default_game = preset.default_game.strip()
            while True:
                prompt_msg = (
                    f"\nGame name [Enter for '{default_game}']: "
                    if default_game
                    else "\nGame name (required): "
                )
                entered = input(prompt_msg).strip()
                game_name = entered if entered else default_game
                if game_name:
                    break
                print("Please enter a game name.")

        default_hook = preset.default_hook.strip()
        hook_input = input(f"Stream hook / episode [Enter for '{default_hook}']: ").strip()
        hook_text = hook_input if hook_input else default_hook

        rendered = preset_mod.render_preset(preset, game_name, hook_text)
        audio_lang_display = preset.default_audio_language.strip() or "auto-detect (omitted)"

        thumb_preview_label = "Skipped (not set)"
        if preset.thumbnail.strip():
            try:
                resolved = thumb_mod.resolve_thumbnail_path(preset.thumbnail, allow_external=False)
                if resolved is not None:
                    thumb_preview_label = resolved.name
            except ThumbnailError as exc:
                thumb_preview_label = f"Invalid default ({exc})"

        print(f"\n--- Preview: {preset.name} ({preset.path.name}) ---")
        print(f"  Title ({len(rendered.title)} chars): {rendered.title}")
        if len(rendered.title) > 70:
            print("  [WARN] Title is over 70 characters; YouTube mobile may truncate it.")
        print(f"  Privacy:     {preset.privacy_status}")
        print(f"  Category ID: {preset.category_id}")
        print(f"  Languages:   {preset.default_language} (audio: {audio_lang_display})")
        print(
            f"  Latency/DVR: {preset.latency_preference} / DVR={preset.enable_dvr} "
            f"/ AutoStart={preset.enable_auto_start} / AutoStop={preset.enable_auto_stop}"
        )
        print(
            f"  Tags:        {len(rendered.tags)} tags "
            f"({rendered.tags_length}/500 chars, trimmed={rendered.tags_trimmed})"
        )
        print(f"  Thumbnail:   {thumb_preview_label}")

        # 1. Validate title immediately inside prompt loop
        title = prompt_title(rendered.title)

        # 2. Validate description length before any further API or temp-file work
        if len(rendered.description) > preset_mod.MAX_DESCRIPTION_LENGTH:
            print(
                f"[ERROR] Description is {len(rendered.description)} chars "
                f"(YouTube max is {preset_mod.MAX_DESCRIPTION_LENGTH})."
            )
            return 1

        # 3. Privacy override & thumbnail preparation BEFORE liveBroadcasts().insert()
        privacy_status = prompt_privacy(preset.privacy_status)
        prepared_thumb = prompt_for_thumbnail(preset.thumbnail)

        # 4. Authenticate and select stream to bind BEFORE liveBroadcasts().insert()
        youtube = youtube_api.authenticate(on_progress=print)
        stream_id: str | None = None
        stream_title: str | None = None
        try:
            streams = youtube_api.list_live_streams(youtube)
            stream_id, stream_title = prompt_select_stream(streams)
        except HttpError as exc:
            print(f"[WARN] Could not list live streams to bind: {youtube_api.format_http_error(exc)}")

        stream_label = f"{stream_title} ({stream_id})" if stream_id else "None (bind manually)"
        confirm = input(
            f"\nCreate '{title}' as [{privacy_status}] on YouTube (stream: {stream_label})? [Y/n]: "
        ).strip().lower()
        if confirm not in ("", "y", "yes"):
            print("Cancelled.")
            return 0

        request = BroadcastRequest(
            preset=preset,
            rendered=rendered,
            title=title,
            privacy_status=privacy_status,
            prepared_thumbnail=prepared_thumb,
            stream_id=stream_id,
            stream_title=stream_title,
        )

        try:
            result = core.create_broadcast(youtube, request, on_progress=print)
        except PartialBroadcastError as exc:
            print("\n=== PARTIAL BROADCAST CREATED ===")
            print(f"  ID:          {exc.broadcast_id}")
            print(f"  Studio URL:  {exc.studio_url}")
            print(f"  Failed step: {exc.failed_step}")
            print(f"  Error:       {exc.cause}")
            del_ans = input("\nDelete this partial broadcast from YouTube? [y/N]: ").strip().lower()
            if del_ans in ("y", "yes"):
                try:
                    core.delete_broadcast(youtube, exc.broadcast_id, on_progress=print)
                except HttpError as del_exc:
                    print(f"[ERROR] Failed to delete broadcast: {youtube_api.format_http_error(del_exc)}")
            return 1

        sync = result.obs_sync
        if sync.updated_profiles:
            obs_status = ", ".join(sync.updated_profiles)
        elif sync.skipped_reason:
            obs_status = f"Skipped ({sync.skipped_reason})"
        else:
            obs_status = "None"

        print("\n=== Broadcast Ready ===")
        print(f"  ID:          {result.broadcast_id}")
        print(f"  Title:       {result.title} ({len(result.title)} chars)")
        print(f"  Privacy:     {result.privacy_status}")
        print(f"  AutoStart:   {result.enable_auto_start} / AutoStop: {result.enable_auto_stop}")
        print(
            f"  Stream:      {f'{result.stream_title} ({result.stream_id})' if result.stream_id else 'None (bind manually in YouTube Studio)'}"
        )
        print(f"  Studio URL:  {result.studio_url}")
        print(f"  Watch URL:   {result.watch_url}")
        print(f"  OBS Synced:  {obs_status}")
        if sync.failed_profiles:
            print(f"  OBS Failed:  {', '.join(sync.failed_profiles.keys())}")
        print(
            "\n[NOTE] Select this existing broadcast in OBS (or stream to the bound key) "
            "instead of clicking 'Create Broadcast' again."
        )
        return 0

    except FileNotFoundError as exc:
        print(f"\n[ERROR] {exc}")
        return 1
    except HttpError as exc:
        print(f"\n[YOUTUBE API ERROR] {youtube_api.format_http_error(exc)}")
        return 1
    except KeyboardInterrupt:
        print("\nCancelled by user.")
        return 130
    except Exception as exc:
        print(f"\n[ERROR] {exc}")
        return 1
    finally:
        if prepared_thumb is not None:
            prepared_thumb.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
