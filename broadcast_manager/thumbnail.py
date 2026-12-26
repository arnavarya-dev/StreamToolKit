"""Thumbnail path resolution, validation, 16:9 cropping, JPEG compression, and OBS persistence."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

from .models import PreparedThumbnail, ThumbnailError

BASE_DIR = Path(__file__).resolve().parent.parent
THUMBNAILS_DIR = BASE_DIR / "thumbnails"
OBS_LAST_THUMB_STEM = ".obs_last_thumb"

MAX_THUMBNAIL_BYTES = 50 * 1024 * 1024  # Current YouTube thumbnails.set limit (50 MB)
MIN_THUMBNAIL_WIDTH = 640
TARGET_ASPECT = 16.0 / 9.0
ASPECT_TOLERANCE = 0.01
ALLOWED_THUMB_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def clean_dragged_path(raw: str) -> str:
    """Strip surrounding whitespace and quotes from dragged or Copy-as-path strings."""
    text = raw.strip()
    while len(text) >= 2 and (
        (text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")
    ):
        text = text[1:-1].strip()
    return text


def validate_thumbnail_extension(path: Path) -> str:
    """Validate file extension against ALLOWED_THUMB_EXTS in one shared place."""
    ext = path.suffix.lower()
    if ext not in ALLOWED_THUMB_EXTS:
        allowed = ", ".join(sorted(ALLOWED_THUMB_EXTS))
        raise ThumbnailError(f"Unsupported thumbnail format '{ext}'. Expected: {allowed}.")
    return ext


def resolve_thumbnail_path(
    raw_thumb: str,
    *,
    allow_external: bool = False,
    thumbnails_dir: Path = THUMBNAILS_DIR,
) -> Path | None:
    """Resolve an image path from drag/paste (full path or thumbnails/ filename) or preset default.

    Returns None when raw_thumb is blank.
    Raises ThumbnailError if the path is invalid, outside thumbnails/ when restricted, missing, or unsupported.
    """
    cleaned = clean_dragged_path(raw_thumb)
    if not cleaned:
        return None

    raw_path = Path(cleaned)
    thumbs_resolved = thumbnails_dir.resolve()

    if raw_path.is_absolute():
        if not allow_external:
            raise ThumbnailError(f"Absolute preset thumbnail path outside thumbnails/: {cleaned}")
        candidate = raw_path.resolve()
    else:
        in_thumbs = (thumbnails_dir / raw_path).resolve()
        if allow_external:
            candidate = raw_path.resolve() if raw_path.is_file() else in_thumbs
        else:
            try:
                in_thumbs.relative_to(thumbs_resolved)
            except ValueError as exc:
                raise ThumbnailError(f"Thumbnail path escapes thumbnails/: {cleaned}") from exc
            candidate = in_thumbs

    if not candidate.is_file():
        raise ThumbnailError(f"Thumbnail not found: {candidate}")

    validate_thumbnail_extension(candidate)
    return candidate


def _center_crop_to_16x9(img: Image.Image) -> tuple[Image.Image, bool]:
    """Center-crop image to 16:9 if aspect ratio differs beyond tolerance."""
    w, h = img.size
    ratio = w / h
    if abs(ratio - TARGET_ASPECT) <= ASPECT_TOLERANCE:
        return img, False

    if ratio > TARGET_ASPECT:
        new_w = max(1, int(round(h * TARGET_ASPECT)))
        left = (w - new_w) // 2
        box = (left, 0, left + new_w, h)
    else:
        new_h = max(1, int(round(w / TARGET_ASPECT)))
        top = (h - new_h) // 2
        box = (0, top, w, top + new_h)

    return img.crop(box), True


def _to_rgb_for_jpeg(img: Image.Image) -> Image.Image:
    """Convert any image mode cleanly to RGB for JPEG encoding."""
    if img.mode == "RGB":
        return img
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (0, 0, 0))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    return img.convert("RGB")


def _quality_schedule() -> list[int]:
    """Return JPEG quality steps from 92 down to 20 in decrements of 5."""
    steps = list(range(92, 19, -5))
    if steps[-1] != 20:
        steps.append(20)
    return steps


def _save_jpeg_under_limit(
    img: Image.Image,
    out_path: Path,
    max_bytes: int,
    *,
    min_width: int = MIN_THUMBNAIL_WIDTH,
) -> tuple[int, tuple[int, int]]:
    """Save RGB JPEG stepping quality 92->20, then downscaling to min_width if needed.

    Strictly verifies out_path.stat().st_size <= max_bytes before returning.
    Unlinks out_path and raises ThumbnailError if the image cannot fit under max_bytes.
    """
    rgb = _to_rgb_for_jpeg(img)

    for quality in _quality_schedule():
        rgb.save(out_path, format="JPEG", quality=quality, optimize=True)
        if out_path.stat().st_size <= max_bytes:
            return quality, rgb.size

    # Still over max_bytes at quality=20: progressively downscale preserving aspect ratio down to min_width
    cur_img = rgb
    while cur_img.size[0] > min_width:
        cur_w, cur_h = cur_img.size
        next_w = max(min_width, int(round(cur_w * 0.85)))
        if next_w >= cur_w:
            next_w = min_width
        next_h = max(1, int(round(cur_h * (next_w / cur_w))))
        cur_img = cur_img.resize((next_w, next_h), Image.Resampling.LANCZOS)
        cur_img.save(out_path, format="JPEG", quality=20, optimize=True)
        if out_path.stat().st_size <= max_bytes:
            return 20, cur_img.size

    out_path.unlink(missing_ok=True)
    raise ThumbnailError(
        f"Thumbnail could not be compressed under {max_bytes} bytes "
        f"(even at quality=20 and width={cur_img.size[0]}px)."
    )


def prepare_thumbnail(
    src_path: Path,
    *,
    max_bytes: int = MAX_THUMBNAIL_BYTES,
    min_width: int = MIN_THUMBNAIL_WIDTH,
) -> PreparedThumbnail:
    """Validate and prepare a thumbnail for YouTube upload without modifying the original.

    Enforces minimum width both before and after 16:9 center-cropping.
    Guarantees no orphaned temp files are left behind on error.
    """
    ext = validate_thumbnail_extension(src_path)
    orig_size = src_path.stat().st_size

    try:
        with Image.open(src_path) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            orig_w, orig_h = img.size
            if orig_w < min_width:
                raise ThumbnailError(
                    f"Image width ({orig_w}px) is below YouTube's minimum ({min_width}px). "
                    f"Please pick a wider image."
                )

            cropped_img, was_cropped = _center_crop_to_16x9(img)
            new_w, new_h = cropped_img.size
            if new_w < min_width:
                raise ThumbnailError(
                    f"Image width after 16:9 center-crop ({new_w}px from {orig_w}x{orig_h}) "
                    f"is below YouTube's minimum ({min_width}px). Please pick a wider image."
                )

            needs_jpeg_conv = ext == ".webp" or orig_size > max_bytes

            # Passthrough: native 16:9 JPG/PNG, >= min_width, <= max_bytes
            if not was_cropped and not needs_jpeg_conv:
                mime = "image/png" if ext == ".png" else "image/jpeg"
                return PreparedThumbnail(
                    source_path=src_path,
                    upload_path=src_path,
                    mime_type=mime,
                    is_temp_file=False,
                    was_cropped=False,
                    was_converted=False,
                    original_size=(orig_w, orig_h),
                    final_size=(new_w, new_h),
                    file_size_bytes=orig_size,
                    quality_used=None,
                    obs_thumbnail_path=src_path,
                )

            if needs_jpeg_conv:
                fd, tmp_name = tempfile.mkstemp(prefix="yt_thumb_", suffix=".jpg")
                os.close(fd)
                tmp_path = Path(tmp_name)
                try:
                    used_q, final_dims = _save_jpeg_under_limit(
                        cropped_img, tmp_path, max_bytes, min_width=min_width
                    )
                    final_bytes = tmp_path.stat().st_size
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise
                return PreparedThumbnail(
                    source_path=src_path,
                    upload_path=tmp_path,
                    mime_type="image/jpeg",
                    is_temp_file=True,
                    was_cropped=was_cropped,
                    was_converted=True,
                    original_size=(orig_w, orig_h),
                    final_size=final_dims,
                    file_size_bytes=final_bytes,
                    quality_used=used_q,
                )

            # Only cropped (original JPG/PNG was <= max_bytes)
            save_suffix = ".png" if ext == ".png" else ".jpg"
            fd, tmp_name = tempfile.mkstemp(prefix="yt_thumb_", suffix=save_suffix)
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                if save_suffix == ".png":
                    cropped_img.save(tmp_path, format="PNG", optimize=True)
                    png_bytes = tmp_path.stat().st_size
                    if png_bytes <= max_bytes:
                        return PreparedThumbnail(
                            source_path=src_path,
                            upload_path=tmp_path,
                            mime_type="image/png",
                            is_temp_file=True,
                            was_cropped=True,
                            was_converted=False,
                            original_size=(orig_w, orig_h),
                            final_size=(new_w, new_h),
                            file_size_bytes=png_bytes,
                            quality_used=None,
                        )
                    # Cropped PNG exceeded max_bytes: switch to JPEG temp file
                    tmp_path.unlink(missing_ok=True)
                    fd, tmp_name = tempfile.mkstemp(prefix="yt_thumb_", suffix=".jpg")
                    os.close(fd)
                    tmp_path = Path(tmp_name)
                    used_q, final_dims = _save_jpeg_under_limit(
                        cropped_img, tmp_path, max_bytes, min_width=min_width
                    )
                    final_bytes = tmp_path.stat().st_size
                    return PreparedThumbnail(
                        source_path=src_path,
                        upload_path=tmp_path,
                        mime_type="image/jpeg",
                        is_temp_file=True,
                        was_cropped=True,
                        was_converted=True,
                        original_size=(orig_w, orig_h),
                        final_size=final_dims,
                        file_size_bytes=final_bytes,
                        quality_used=used_q,
                    )

                used_q, final_dims = _save_jpeg_under_limit(
                    cropped_img, tmp_path, max_bytes, min_width=min_width
                )
                final_bytes = tmp_path.stat().st_size
                return PreparedThumbnail(
                    source_path=src_path,
                    upload_path=tmp_path,
                    mime_type="image/jpeg",
                    is_temp_file=True,
                    was_cropped=True,
                    was_converted=False,
                    original_size=(orig_w, orig_h),
                    final_size=final_dims,
                    file_size_bytes=final_bytes,
                    quality_used=used_q,
                )
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
    except ThumbnailError:
        raise
    except Exception as exc:
        raise ThumbnailError(f"Could not read image '{src_path}': {exc}") from exc


def persist_obs_thumbnail(
    prepared: PreparedThumbnail,
    *,
    thumbnails_dir: Path = THUMBNAILS_DIR,
) -> Path:
    """Return a persistent JPG/PNG path suitable for OBS ThumbnailFile=.

    Passthrough JPG/PNG files are reused directly. Temp files created from cropping,
    .webp conversion, or compression are atomically copied to thumbnails/.obs_last_thumb.(jpg|png)
    so OBS never points to a deleted temp file or unsupported .webp file.
    """
    src_ext = prepared.source_path.suffix.lower()
    if (
        not prepared.is_temp_file
        and not prepared.was_cropped
        and not prepared.was_converted
        and src_ext in (".jpg", ".jpeg", ".png")
    ):
        prepared.obs_thumbnail_path = prepared.source_path
        return prepared.source_path

    thumbnails_dir.mkdir(parents=True, exist_ok=True)
    target_ext = ".png" if prepared.mime_type == "image/png" else ".jpg"
    other_ext = ".jpg" if target_ext == ".png" else ".png"
    target_path = thumbnails_dir / f"{OBS_LAST_THUMB_STEM}{target_ext}"
    stale_path = thumbnails_dir / f"{OBS_LAST_THUMB_STEM}{other_ext}"

    fd, tmp_name = tempfile.mkstemp(prefix=".obs_thumb_", suffix=target_ext, dir=thumbnails_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(prepared.upload_path, tmp_path)
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    if stale_path.exists():
        stale_path.unlink(missing_ok=True)

    prepared.obs_thumbnail_path = target_path
    return target_path
