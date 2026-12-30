"""YouTube Data API v3 authentication, retries, broadcast lifecycle, and stream listing helpers."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

BASE_DIR = Path(__file__).resolve().parent.parent
CLIENT_SECRET_FILE = BASE_DIR / "client_secret.json"
TOKEN_FILE = BASE_DIR / "token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube"]

HTTP_404_MAX_RETRIES = 2
HTTP_404_RETRY_DELAY_S = 1.5

_T = TypeVar("_T")


def _emit(on_progress: Callable[[str], None] | None, message: str) -> None:
    if on_progress is not None:
        on_progress(message)


def _sanitize_auth_error(exc: BaseException) -> str:
    """Return a concise safe error description without leaking token JSON or secrets."""
    exc_type = type(exc).__name__
    if isinstance(exc, RefreshError):
        return f"{exc_type}: cached token was revoked or expired"
    if isinstance(exc, GoogleAuthError):
        return f"{exc_type}: OAuth credential error"
    return f"{exc_type}: invalid or unreadable token file"


def format_http_error(exc: HttpError) -> str:
    """Extract a concise readable error message from googleapiclient HttpError."""
    try:
        payload = json.loads(exc.content.decode("utf-8", errors="replace"))
        err = payload.get("error", {})
        msg = err.get("message") or str(exc)
        status = err.get("code") or getattr(exc.resp, "status", "unknown")
        return f"HTTP {status}: {msg}"
    except Exception:
        status = getattr(getattr(exc, "resp", None), "status", None)
        return f"HTTP {status}" if status is not None else type(exc).__name__


def _is_http_404(exc: BaseException) -> bool:
    if not isinstance(exc, HttpError):
        return False
    resp_status = getattr(getattr(exc, "resp", None), "status", None)
    if resp_status == 404:
        return True
    try:
        payload = json.loads(exc.content.decode("utf-8", errors="replace"))
        return payload.get("error", {}).get("code") == 404
    except Exception:
        return False


def _retry_on_404(
    step_name: str,
    fn: Callable[[], _T],
    *,
    max_retries: int = HTTP_404_MAX_RETRIES,
    delay_s: float = HTTP_404_RETRY_DELAY_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Callable[[str], None] | None = None,
) -> _T:
    """Retry a post-insert YouTube call only on transient HTTP 404 propagation delays."""
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except HttpError as exc:
            if _is_http_404(exc) and attempt < max_retries:
                _emit(
                    on_progress,
                    f"[INFO] {step_name} returned HTTP 404 (propagation delay); "
                    f"retrying in {delay_s:.1f}s ({attempt + 1}/{max_retries})...",
                )
                sleep_fn(delay_s)
                continue
            raise
    raise RuntimeError(f"Exhausted retry loop for {step_name}")


def _write_token_atomic(token_file: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".token_", suffix=".tmp", dir=token_file.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, token_file)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def authenticate(
    *,
    client_secret_file: Path = CLIENT_SECRET_FILE,
    token_file: Path = TOKEN_FILE,
    on_progress: Callable[[str], None] | None = None,
) -> Any:
    """Authenticate via client_secret.json and cache/refresh credentials in token.json."""
    if not client_secret_file.is_file():
        raise FileNotFoundError(
            f"Missing OAuth client secret file.\n"
            f"Expected path: {client_secret_file}\n"
            f"Download your Desktop App OAuth JSON from Google Cloud Console and save it there."
        )

    creds: Credentials | None = None
    if token_file.is_file():
        try:
            creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
        except Exception as exc:
            _emit(
                on_progress,
                f"[WARN] Could not read token.json ({_sanitize_auth_error(exc)}); re-authenticating.",
            )
            creds = None

    if not creds or not creds.valid:
        refreshed = False
        if creds and creds.expired and creds.refresh_token:
            try:
                _emit(on_progress, "Refreshing cached YouTube OAuth token...")
                creds.refresh(Request())
                refreshed = True
            except (RefreshError, GoogleAuthError) as exc:
                _emit(
                    on_progress,
                    f"[WARN] Token refresh failed ({_sanitize_auth_error(exc)}); opening browser sign-in.",
                )
                creds = None

        if not refreshed:
            _emit(on_progress, "Opening browser for YouTube OAuth sign-in...")
            flow = InstalledAppFlow.from_client_secrets_file(str(client_secret_file), SCOPES)
            creds = flow.run_local_server(port=0)

        try:
            _write_token_atomic(token_file, creds.to_json())
            _emit(on_progress, f"Saved OAuth token cache to: {token_file}")
        except OSError as exc:
            raise RuntimeError(f"Failed to write token cache ({type(exc).__name__}).") from exc

    return build("youtube", "v3", credentials=creds)


def list_live_streams(youtube: Any) -> list[dict[str, Any]]:
    """Return the authenticated channel's reusable YouTube live streams."""
    resp = (
        youtube.liveStreams()
        .list(part="id,snippet,cdn,status", mine=True, maxResults=25)
        .execute()
    )
    return list(resp.get("items", []))


def insert_broadcast(
    youtube: Any,
    *,
    title: str,
    description: str,
    privacy_status: str,
    made_for_kids: bool,
    enable_dvr: bool,
    latency_preference: str,
    enable_auto_start: bool = False,
    enable_auto_stop: bool = False,
    scheduled_start_time: str | None = None,
) -> dict[str, Any]:
    """Insert a manual-only broadcast, including for direct API callers."""
    if enable_auto_start is not False or enable_auto_stop is not False:
        raise ValueError("Automatic broadcast start and stop are not supported.")
    start_time = scheduled_start_time or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "scheduledStartTime": start_time,
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": made_for_kids,
        },
        "contentDetails": {
            "enableDvr": enable_dvr,
            "latencyPreference": latency_preference,
            "enableAutoStart": enable_auto_start,
            "enableAutoStop": enable_auto_stop,
        },
    }
    return (
        youtube.liveBroadcasts()
        .insert(part="snippet,contentDetails,status", body=body)
        .execute()
    )


def update_video_metadata(
    youtube: Any,
    *,
    broadcast_id: str,
    snippet: dict[str, Any],
    on_progress: Callable[[str], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Update YouTube video snippet (part='snippet' only; status is set on insert)."""
    video_body = {
        "id": broadcast_id,
        "snippet": snippet,
    }
    return _retry_on_404(
        "videos.update",
        lambda: youtube.videos().update(part="snippet", body=video_body).execute(),
        sleep_fn=sleep_fn,
        on_progress=on_progress,
    )


def upload_thumbnail(
    youtube: Any,
    *,
    broadcast_id: str,
    upload_path: Path,
    mime_type: str,
    on_progress: Callable[[str], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Upload a prepared thumbnail image for the created broadcast."""

    def _call() -> Any:
        media = MediaFileUpload(str(upload_path), mimetype=mime_type, resumable=False)
        return youtube.thumbnails().set(videoId=broadcast_id, media_body=media).execute()

    return _retry_on_404(
        "thumbnails.set",
        _call,
        sleep_fn=sleep_fn,
        on_progress=on_progress,
    )


def bind_broadcast(
    youtube: Any,
    *,
    broadcast_id: str,
    stream_id: str,
    on_progress: Callable[[str], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Bind a created broadcast to an existing persistent YouTube live stream."""
    return _retry_on_404(
        "liveBroadcasts.bind",
        lambda: youtube.liveBroadcasts()
        .bind(part="id,contentDetails", id=broadcast_id, streamId=stream_id)
        .execute(),
        sleep_fn=sleep_fn,
        on_progress=on_progress,
    )


def delete_broadcast(youtube: Any, broadcast_id: str) -> None:
    """Delete a YouTube broadcast by ID."""
    youtube.liveBroadcasts().delete(id=broadcast_id).execute()
