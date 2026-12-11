"""
main.py
~~~~~~~
FastAPI application with APScheduler, scan engine, and SQLite-backed history.

Endpoints
---------
    GET  /           – HTML dashboard
    POST /scan       – trigger an immediate scan (background task)
    GET  /api/history – scan history as JSON

Environment variables (see .env.example)
-----------------------------------------
    SMB_HOST, SMB_SHARE, SMB_USER, SMB_PASS, SMB_PORT
    SMB_MOVIES_PATH, SMB_TV_PATH
    DB_HOST, DB_PORT, DB_USER, DB_PASS, DB_NAME
    SCAN_CRON   (default: "0 4 * * *")
    HISTORY_DB  (default: "/data/scan_history.db")
"""

from collections import deque
from dataclasses import dataclass
from itertools import groupby
import logging
import os
import posixpath
import sqlite3
import threading
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

import smbclient

from db_ops import (
    backfill_movie_art_if_missing,
    backfill_tvshow_art_if_missing,
    dedupe_movies,
    delete_file_by_location,
    delete_movie_by_dir,
    delete_tvshow_by_dir,
    ensure_season,
    find_movie_id_by_dir,
    get_connection,
    get_file_id,
    get_movies_missing_artwork,
    get_or_create_tvshow,
    get_tvshows_missing_artwork,
    rebuild_movie_sort_titles,
    reconcile_directory,
    register_movie_extra,
    sync_subtitle_streams,
    upsert_art_batch,
    upsert_episodes_for_file,
    upsert_movie,
)
from nfo_parser import MovieNfo, guess_movie_from_filename, parse_episode_nfos, parse_movie_nfo, parse_tvshow_nfo
from sidecars import classify_art_file, extras_folder_type
from smb_walker import (
    VIDEO_EXTENSIONS,
    VideoFile,
    build_smb_dir_uri,
    build_smb_file_uri,
    build_unc,
    list_smb_files,
    list_smb_files_strict,
    list_smb_subdirs,
    read_smb_file,
    resolve_share_path,
    smb_dir_exists,
    setup_smb_session,
    walk_videos,
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SMB_HOST = os.environ.get("SMB_HOST", "")
SMB_SHARE = os.environ.get("SMB_SHARE", "")
SMB_MOVIES_SHARE = os.environ.get("SMB_MOVIES_SHARE", SMB_SHARE)
SMB_TV_SHARE = os.environ.get("SMB_TV_SHARE", SMB_SHARE)
SMB_USER = os.environ.get("SMB_USER", "guest")
SMB_PASS = os.environ.get("SMB_PASS", "")
SMB_PORT = int(os.environ.get("SMB_PORT", "445"))
SMB_MOVIES_PATH = os.environ.get("SMB_MOVIES_PATH", "Movies")
SMB_TV_PATH = os.environ.get("SMB_TV_PATH", "TV")

DB_HOST = os.environ.get("DB_HOST", "")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_USER = os.environ.get("DB_USER", "kodi")
DB_PASS = os.environ.get("DB_PASS", "")
DB_NAME = os.environ.get("DB_NAME", "MyVideos131")

SCAN_CRON = os.environ.get("SCAN_CRON", "0 4 * * *")
HISTORY_DB = os.environ.get("HISTORY_DB", "/data/scan_history.db")
HISTORY_RETENTION_DAYS = int(os.environ.get("HISTORY_RETENTION_DAYS", "7"))


FULL_SCAN_KEY = "__full_scan__"


@dataclass(frozen=True)
class ScanRequest:
    key: str
    target_path: str | None
    trigger_source: str
    action: str = "scan"          # "scan" | "delete"
    event_type: str = ""          # Sonarr/Radarr eventType for deletes


_scan_state_lock = threading.Lock()
_scan_queue: deque[ScanRequest] = deque()
_queued_scan_keys: set[str] = set()
_active_scan_key: str | None = None
_scan_worker_thread: threading.Thread | None = None


def _queue_state_snapshot() -> dict:
    with _scan_state_lock:
        running = _active_scan_key is not None
        pending = [
            {
                "target_path": req.target_path or "",
                "trigger_source": req.trigger_source,
                "is_full_scan": req.key == FULL_SCAN_KEY,
                "action": req.action,
                "event_type": req.event_type,
            }
            for req in _scan_queue
        ]
        return {
            "running": running,
            "active_key": _active_scan_key or "",
            "queue_depth": len(_scan_queue),
            "pending": pending,
        }


def _normalize_target_path(target_path: str) -> str:
    target_path = target_path.strip().strip('"').strip("'")
    target_path = target_path.split("?", 1)[0].split("#", 1)[0]
    return target_path.replace("\\", "/")


def _is_api_test_target_path(target_path: str | None) -> bool:
    """Return True for known Radarr/Sonarr notifier test paths."""
    if not target_path:
        return False
    normalized = _normalize_target_path(target_path).lower().strip().rstrip("/")
    compact = "".join(ch for ch in normalized if not ch.isspace())

    # Matches common notifier test values and JSON-escaped variants.
    if compact in {"c:/testpath", "c:/test/path", "c:testpath", "/testpath", "testpath"}:
        return True

    # Some JSON payloads send "C:\testpath" as "C:\testpath" where \t becomes a tab.
    return compact.startswith("c:") and compact.endswith("estpath")


def _now_local_iso() -> str:
    """Return current local time with offset in ISO-8601 format."""
    return datetime.now().astimezone().isoformat()


def _to_local_display(ts: str | None) -> str:
    """Format an ISO timestamp as local wall time for dashboard display."""
    if not ts:
        return ""
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return ts
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    else:
        parsed = parsed.astimezone()
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _looks_like_file_path(path_value: str) -> bool:
    filename = posixpath.basename(path_value.rstrip("/"))
    return bool(filename) and bool(posixpath.splitext(filename)[1])


def _relative_path_after_share(target_path: str, share_name: str) -> Optional[str]:
    normalized = _normalize_target_path(target_path)
    parts = [part for part in normalized.split("/") if part]
    share_index = next((idx for idx, part in enumerate(parts) if part.lower() == share_name.lower()), None)
    if share_index is None:
        return None

    rel_parts = parts[share_index + 1 :]
    if rel_parts and _looks_like_file_path(rel_parts[-1]):
        rel_parts = rel_parts[:-1]
    return "/".join(rel_parts)


def _infer_library_type_from_path(target_path: str) -> Optional[str]:
    """Infer 'movies' or 'tv' from a path that doesn't match a share name.

    Sonarr/Radarr sometimes send paths like ``/tv/Show Name`` or
    ``/movies/Foo (2020)`` when the share root is the library root.  Map
    common first-path-segment aliases to the library type.
    """
    parts = [part for part in _normalize_target_path(target_path).split("/") if part]
    if not parts:
        return None
    first = parts[0].lower()
    if first in ("tv", "tvshows", "shows", "series"):
        return "tv"
    if first in ("movies", "movie", "films", "film"):
        return "movies"
    return None


def _find_tv_show_root_rel(tv_share: str, scan_rel: str) -> str:
    current_rel = scan_rel.strip("/\\")
    while True:
        tvshow_nfo_rel = f"{current_rel}/tvshow.nfo" if current_rel else "tvshow.nfo"
        if read_smb_file(build_unc(SMB_HOST, tv_share, tvshow_nfo_rel)):
            return current_rel
        if not current_rel:
            return scan_rel.strip("/\\")
        current_rel = posixpath.dirname(current_rel)
        if current_rel == ".":
            current_rel = ""


def _resolve_scan_target(target_path: str) -> Optional[dict]:
    """Resolve a Sonarr/Radarr/Kodi target path to a library share and scan root.

    Handles both explicit share paths (``/TV_Shows/Show/Season 01``) and
    alias-style paths (``/tv/Show``, ``/movies/Foo``) by inferring the library
    type from the first path segment when the share name doesn't match.
    """
    if not target_path:
        return None

    # First pass: try exact share name matching
    for share_name, library_type in (
        (SMB_MOVIES_SHARE, "movies"),
        (SMB_TV_SHARE, "tv"),
    ):
        if not share_name:
            continue

        rel_path = _relative_path_after_share(target_path, share_name)
        if rel_path is not None:
            scan_rel = rel_path.strip("/\\")
            if scan_rel and _looks_like_file_path(scan_rel):
                scan_rel = posixpath.dirname(scan_rel)
                if scan_rel == ".":
                    scan_rel = ""

            if library_type == "tv":
                show_root_rel = _find_tv_show_root_rel(share_name, scan_rel)
                return {
                    "library_type": library_type,
                    "share": share_name,
                    "scan_rel": scan_rel,
                    "show_root_rel": show_root_rel,
                }

            return {
                "library_type": library_type,
                "share": share_name,
                "scan_rel": scan_rel,
            }

    # Second pass: infer library type from path alias (e.g. /tv/Show -> TV_Shows/Show)
    inferred_type = _infer_library_type_from_path(target_path)
    if inferred_type:
        share_name = SMB_TV_SHARE if inferred_type == "tv" else SMB_MOVIES_SHARE
        if share_name:
            # Strip the alias segment (e.g. remove "tv/" prefix)
            parts = [part for part in _normalize_target_path(target_path).split("/") if part]
            rel_path = "/".join(parts[1:]) if len(parts) > 1 else ""
            scan_rel = rel_path.strip("/\\")
            if scan_rel and _looks_like_file_path(scan_rel):
                scan_rel = posixpath.dirname(scan_rel)
                if scan_rel == ".":
                    scan_rel = ""

            if inferred_type == "tv":
                show_root_rel = _find_tv_show_root_rel(share_name, scan_rel)
                return {
                    "library_type": inferred_type,
                    "share": share_name,
                    "scan_rel": scan_rel,
                    "show_root_rel": show_root_rel,
                }

            return {
                "library_type": inferred_type,
                "share": share_name,
                "scan_rel": scan_rel,
            }

    return None


def _parse_smb_dir_uri(uri: str) -> Optional[tuple[str, str]]:
    """Parse smb://host/share/path/ into (share, relative_path)."""
    normalized = _normalize_target_path(uri)
    if not normalized.lower().startswith("smb://"):
        return None
    parts = [part for part in normalized.split("/") if part]
    # parts: ["smb:", "host", "share", "path", ...]
    if len(parts) < 3:
        return None
    share = parts[2]
    rel = "/".join(parts[3:]).strip("/\\")
    return share, rel


def _pick_art_filename(file_names: list[str], preferred_names: tuple[str, ...]) -> str:
    lower_map = {name.lower(): name for name in file_names}
    for preferred in preferred_names:
        matched = lower_map.get(preferred)
        if matched:
            return matched
    return ""

# ---------------------------------------------------------------------------
# Scan history (SQLite)
# ---------------------------------------------------------------------------

def _ensure_history_dir() -> None:
    db_dir = os.path.dirname(HISTORY_DB)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)


def init_history_db() -> None:
    _ensure_history_dir()
    conn = sqlite3.connect(HISTORY_DB)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scan_history (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at     TEXT    NOT NULL,
            finished_at    TEXT,
            status         TEXT    NOT NULL DEFAULT 'running',
            movies_added   INTEGER DEFAULT 0,
            episodes_added INTEGER DEFAULT 0,
            errors         TEXT
        )
        """
    )
    conn.commit()

    cols = {row[1] for row in conn.execute("PRAGMA table_info(scan_history)").fetchall()}
    if "trigger_source" not in cols:
        conn.execute("ALTER TABLE scan_history ADD COLUMN trigger_source TEXT NOT NULL DEFAULT 'unknown'")
    if "trigger_target" not in cols:
        conn.execute("ALTER TABLE scan_history ADD COLUMN trigger_target TEXT NOT NULL DEFAULT ''")
    conn.commit()

    conn.close()
    _prune_history()


def _history_conn() -> sqlite3.Connection:
    return sqlite3.connect(HISTORY_DB)


def _prune_history() -> int:
    """Delete scan history rows older than HISTORY_RETENTION_DAYS.

    Set HISTORY_RETENTION_DAYS to 0 or a negative number to disable pruning.
    """
    if HISTORY_RETENTION_DAYS <= 0:
        return 0

    cutoff = datetime.now().astimezone() - timedelta(days=HISTORY_RETENTION_DAYS)
    cutoff_iso = cutoff.isoformat()

    conn = _history_conn()
    cur = conn.execute(
        "DELETE FROM scan_history WHERE started_at < ?",
        (cutoff_iso,),
    )
    conn.commit()
    deleted = int(cur.rowcount or 0)
    conn.close()

    if deleted:
        logger.info(
            "Pruned %d scan history rows older than %d days",
            deleted,
            HISTORY_RETENTION_DAYS,
        )
    return deleted


def _start_scan_record(trigger_source: str = "unknown", trigger_target: str = "") -> int:
    _prune_history()
    conn = _history_conn()
    cur = conn.execute(
        """
        INSERT INTO scan_history (started_at, status, trigger_source, trigger_target)
        VALUES (?, 'running', ?, ?)
        """,
        (_now_local_iso(), trigger_source, trigger_target),
    )
    conn.commit()
    scan_id = cur.lastrowid
    conn.close()
    return scan_id


def _finish_scan_record(
    scan_id: int,
    status: str,
    movies_added: int,
    episodes_added: int,
    errors: str = "",
) -> None:
    conn = _history_conn()
    conn.execute(
        """
        UPDATE scan_history
        SET finished_at = ?, status = ?, movies_added = ?, episodes_added = ?, errors = ?
        WHERE id = ?
        """,
        (
            _now_local_iso(),
            status,
            movies_added,
            episodes_added,
            errors,
            scan_id,
        ),
    )
    conn.commit()
    conn.close()


def get_history() -> list:
    """Return the 50 most-recent scan records, newest first."""
    conn = _history_conn()
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM scan_history ORDER BY id DESC LIMIT 50"
    ).fetchall()
    conn.close()
    result = [dict(r) for r in rows]
    for row in result:
        row["started_at_display"] = _to_local_display(row.get("started_at"))
        row["finished_at_display"] = _to_local_display(row.get("finished_at"))
    return result


# ---------------------------------------------------------------------------
# Scan engine
# ---------------------------------------------------------------------------

def _legacy_run_scan() -> None:
    """
    Full media-library scan.  Runs synchronously; intended to be called from
    a background thread or the APScheduler executor.

    Flow
    ----
    1. Register SMB session.
    2. Open MariaDB connection.
    3. Walk *SMB_MOVIES_PATH*, parse every .nfo, insert into `movie` table.
    4. Walk *SMB_TV_PATH* top-level dirs (= shows), parse tvshow.nfo, then
       walk each show dir for episode files and insert into `episode` table.
    5. Persist scan summary to SQLite history.
    """
    if not SMB_HOST or not DB_HOST:
        logger.warning("SMB_HOST or DB_HOST not configured – scan skipped.")
        return

    scan_id = _start_scan_record("legacy")
    movies_added = 0
    episodes_added = 0
    errors: list = []

    try:
        # ── SMB session ────────────────────────────────────────────────────
        setup_smb_session(SMB_HOST, SMB_USER, SMB_PASS, SMB_PORT)

        if not SMB_MOVIES_SHARE:
            errors.append("SMB_MOVIES_SHARE (or SMB_SHARE) must be set")
        if not SMB_TV_SHARE:
            errors.append("SMB_TV_SHARE (or SMB_SHARE) must be set")

        movies_path = resolve_share_path(
            SMB_HOST, SMB_MOVIES_SHARE, SMB_MOVIES_PATH, library_type="movies"
        )
        tv_path = resolve_share_path(
            SMB_HOST, SMB_TV_SHARE, SMB_TV_PATH, library_type="tv"
        )

        if movies_path != SMB_MOVIES_PATH:
            logger.info("Using resolved movies path: %s (configured: %s)", movies_path, SMB_MOVIES_PATH)
        if tv_path != SMB_TV_PATH:
            logger.info("Using resolved TV path: %s (configured: %s)", tv_path, SMB_TV_PATH)

        if not smb_dir_exists(build_unc(SMB_HOST, SMB_MOVIES_SHARE, movies_path)):
            msg = f"Movies path not found on share: {movies_path}"
            logger.warning(msg)
            errors.append(msg)
        if not smb_dir_exists(build_unc(SMB_HOST, SMB_TV_SHARE, tv_path)):
            msg = f"TV path not found on share: {tv_path}"
            logger.warning(msg)
            errors.append(msg)

        # ── DB connection ──────────────────────────────────────────────────
        db_conn = get_connection(DB_HOST, DB_PORT, DB_USER, DB_PASS, DB_NAME)

        try:
            # ── Movies ─────────────────────────────────────────────────────
            logger.info(
                "Scanning movies: smb://%s/%s/%s", SMB_HOST, SMB_MOVIES_SHARE, movies_path
            )
            for vf in walk_videos(
                SMB_HOST, SMB_MOVIES_SHARE, movies_path, movie_nfo_fallback=True
            ):
                if vf.is_trailer or vf.is_sample:
                    continue
                try:
                    if _process_movie(db_conn, vf):
                        movies_added += 1
                except Exception as exc:
                    msg = f"Movie {vf.filename}: {exc}"
                    logger.warning(msg)
                    errors.append(msg)

            # ── TV shows ───────────────────────────────────────────────────
            logger.info(
                "Scanning TV: smb://%s/%s/%s", SMB_HOST, SMB_TV_SHARE, tv_path
            )
            tv_unc = build_unc(SMB_HOST, SMB_TV_SHARE, tv_path)
            for show_name in list_smb_subdirs(tv_unc):
                show_rel = f"{tv_path.rstrip('/')}/{show_name}"
                show_uri = build_smb_dir_uri(SMB_HOST, SMB_TV_SHARE, show_rel)
                ep_count = _process_tvshow(db_conn, SMB_TV_SHARE, show_name, show_rel, show_uri, errors)
                episodes_added += ep_count

        finally:
            db_conn.close()

    except Exception as exc:
        msg = f"Fatal scan error: {exc}\n{traceback.format_exc()}"
        logger.error(msg)
        errors.append(msg)
        _finish_scan_record(scan_id, "failed", movies_added, episodes_added, "\n".join(errors))
        return

    status = "completed" if not errors else "completed_with_errors"
    _finish_scan_record(scan_id, status, movies_added, episodes_added, "\n".join(errors))
    logger.info(
        "Scan finished – %d movies, %d episodes added. Status: %s",
        movies_added, episodes_added, status,
    )


def run_scan(target_path: str | None = None, trigger_source: str = "unknown") -> None:
    """Full scan by default, or a targeted scan when *target_path* is provided.

    Webhook-triggered scans (Sonarr/Radarr) with a target path are strictly
    targeted: if the path cannot be resolved to a configured share, the scan
    fails with an error instead of falling back to a full-library scan.
    """
    if not SMB_HOST or not DB_HOST:
        logger.warning("SMB_HOST or DB_HOST not configured – scan skipped.")
        return

    if _is_api_test_target_path(target_path):
        logger.info(
            "Skipping scan for API test target path %r (source=%s)",
            target_path,
            trigger_source,
        )
        scan_id = _start_scan_record(trigger_source, target_path or "")
        _finish_scan_record(scan_id, "completed", 0, 0, "skipped api test target")
        return

    scan_id = _start_scan_record(trigger_source, target_path or "")
    movies_added = 0
    episodes_added = 0
    errors: list = []

    try:
        setup_smb_session(SMB_HOST, SMB_USER, SMB_PASS, SMB_PORT)

        if not SMB_MOVIES_SHARE:
            errors.append("SMB_MOVIES_SHARE (or SMB_SHARE) must be set")
        if not SMB_TV_SHARE:
            errors.append("SMB_TV_SHARE (or SMB_SHARE) must be set")

        target = _resolve_scan_target(target_path) if target_path else None

        # Strict targeting: webhook-provided paths that cannot be resolved
        # must not trigger a full scan.
        if target_path and target is None:
            msg = (
                f"Target path does not map to a configured share "
                f"(Movies={SMB_MOVIES_SHARE!r}, TV={SMB_TV_SHARE!r}): {target_path}"
            )
            logger.error(msg)
            errors.append(msg)
            _finish_scan_record(scan_id, "failed", 0, 0, "\n".join(errors))
            return

        db_conn = get_connection(DB_HOST, DB_PORT, DB_USER, DB_PASS, DB_NAME)
        try:
            if target is None:
                # Full scan (manual/scheduled only – no target_path provided)
                movies_path = resolve_share_path(
                    SMB_HOST, SMB_MOVIES_SHARE, SMB_MOVIES_PATH, library_type="movies"
                )
                tv_path = resolve_share_path(
                    SMB_HOST, SMB_TV_SHARE, SMB_TV_PATH, library_type="tv"
                )

                if movies_path != SMB_MOVIES_PATH:
                    logger.info("Using resolved movies path: %s (configured: %s)", movies_path, SMB_MOVIES_PATH)
                if tv_path != SMB_TV_PATH:
                    logger.info("Using resolved TV path: %s (configured: %s)", tv_path, SMB_TV_PATH)

                if not smb_dir_exists(build_unc(SMB_HOST, SMB_MOVIES_SHARE, movies_path)):
                    msg = f"Movies path not found on share: {movies_path}"
                    logger.warning(msg)
                    errors.append(msg)
                if not smb_dir_exists(build_unc(SMB_HOST, SMB_TV_SHARE, tv_path)):
                    msg = f"TV path not found on share: {tv_path}"
                    logger.warning(msg)
                    errors.append(msg)

                movies_added += _scan_movies_tree(db_conn, SMB_MOVIES_SHARE, movies_path, errors)[0]
                episodes_added += _scan_tv_library(db_conn, SMB_TV_SHARE, tv_path, errors)
            else:
                logger.info("Targeted scan requested: %s", target_path)
                if target["library_type"] == "movies":
                    scan_rel = resolve_share_path(
                        SMB_HOST, target["share"], target["scan_rel"], library_type="movies"
                    )
                    target_unc = build_unc(SMB_HOST, target["share"], scan_rel)
                    if smb_dir_exists(target_unc):
                        added, dirs_seen = _scan_movies_tree(db_conn, target["share"], scan_rel, errors)
                        movies_added += added
                        if dirs_seen == 0:
                            # No videos found – possibly a deletion. Reconcile the
                            # scan root only when the listing genuinely succeeded.
                            _reconcile_empty_scan_root(db_conn, target["share"], scan_rel, errors)
                    else:
                        # Targeted scan: do NOT fall back to a full scan.
                        msg = f"Targeted movie path not found on share: {scan_rel}"
                        logger.warning(msg)
                        errors.append(msg)
                else:
                    scan_rel = resolve_share_path(
                        SMB_HOST, target["share"], target["scan_rel"], library_type="tv"
                    )
                    show_root_rel = target["show_root_rel"]
                    show_name = posixpath.basename(show_root_rel.rstrip("/\\")) if show_root_rel else ""
                    episodes_added += _process_tvshow(
                        db_conn,
                        target["share"],
                        show_name,
                        show_root_rel,
                        scan_rel,
                        build_smb_dir_uri(SMB_HOST, target["share"], show_root_rel),
                        errors,
                    )

        finally:
            db_conn.close()

    except Exception as exc:
        msg = f"Fatal scan error: {exc}\n{traceback.format_exc()}"
        logger.error(msg)
        errors.append(msg)
        _finish_scan_record(scan_id, "failed", movies_added, episodes_added, "\n".join(errors))
        return

    status = "completed" if not errors else "completed_with_errors"
    _finish_scan_record(scan_id, status, movies_added, episodes_added, "\n".join(errors))
    logger.info(
        "Scan finished – %d movies, %d episodes added. Status: %s",
        movies_added, episodes_added, status,
    )


# ---------------------------------------------------------------------------
# Delete events (Sonarr/Radarr webhooks)
# ---------------------------------------------------------------------------

_DELETE_EVENTS = {"moviefiledelete", "episodefiledelete", "moviedelete", "seriesdelete"}
_SKIP_EVENTS = {"test"}


def _is_delete_event(event_type: str) -> bool:
    return (event_type or "").strip().lower() in _DELETE_EVENTS


def _is_skip_event(event_type: str) -> bool:
    return (event_type or "").strip().lower() in _SKIP_EVENTS


def _resolve_delete_target(target_path: str):
    """Resolve a delete webhook path to ``(share, rel_path, is_file)``.

    Unlike :func:`_resolve_scan_target` this keeps the trailing filename –
    file-delete events need it.  Pure string handling; no SMB access (the
    file is usually already gone by the time the webhook arrives).
    """
    normalized = _normalize_target_path(target_path)
    parts = [part for part in normalized.split("/") if part]
    for share_name in (SMB_MOVIES_SHARE, SMB_TV_SHARE):
        if not share_name:
            continue
        share_index = next(
            (idx for idx, part in enumerate(parts) if part.lower() == share_name.lower()),
            None,
        )
        if share_index is None:
            continue
        rel = "/".join(parts[share_index + 1:]).strip("/\\")
        return share_name, rel, _looks_like_file_path(rel)
    return None


def _dispatch_delete(db_conn, target_path: str, event: str, errors: list) -> dict:
    """Execute the DB cascade for one delete event.  Returns removal counts."""
    counts = {"movies": 0, "episodes": 0}
    if not target_path:
        errors.append(f"{event}: no target path in webhook payload")
        return counts

    resolved = _resolve_delete_target(target_path)
    if resolved is None:
        msg = f"{event}: target does not map to a configured share: {target_path}"
        logger.warning(msg)
        errors.append(msg)
        return counts

    share, rel, is_file = resolved

    if event in ("moviefiledelete", "episodefiledelete"):
        if not is_file:
            errors.append(f"{event}: target is not a file path: {target_path}")
            return counts
        directory_uri = build_smb_dir_uri(SMB_HOST, share, posixpath.dirname(rel))
        filename = posixpath.basename(rel)
        if delete_file_by_location(db_conn, directory_uri, filename):
            logger.info("Deleted %s%s (event=%s)", directory_uri, filename, event)
            counts["movies" if event == "moviefiledelete" else "episodes"] = 1
        else:
            logger.info("%s: %s not present in DB – nothing to delete", event, target_path)
        return counts

    if event == "moviedelete":
        counts["movies"] = delete_movie_by_dir(db_conn, build_smb_dir_uri(SMB_HOST, share, rel))
        logger.info("MovieDelete under %s removed %d movie(s)", rel, counts["movies"])
        return counts

    if event == "seriesdelete":
        removed = delete_tvshow_by_dir(db_conn, build_smb_dir_uri(SMB_HOST, share, rel))
        counts["episodes"] = 1 if removed else 0
        logger.info("SeriesDelete for %s: show %s", rel, "removed" if removed else "not found")
        return counts

    errors.append(f"Unhandled delete event: {event}")
    return counts


def run_delete(target_path: str | None, event_type: str, trigger_source: str) -> None:
    """Process a Sonarr/Radarr delete webhook (DB-only; no SMB reads)."""
    event = (event_type or "").strip().lower()
    scan_id = _start_scan_record(f"{trigger_source}:{event}", target_path or "")
    counts = {"movies": 0, "episodes": 0}
    errors: list = []

    try:
        db_conn = get_connection(DB_HOST, DB_PORT, DB_USER, DB_PASS, DB_NAME)
        try:
            counts = _dispatch_delete(db_conn, target_path or "", event, errors)
        finally:
            db_conn.close()
    except Exception as exc:
        msg = f"Fatal delete error: {exc}\n{traceback.format_exc()}"
        logger.error(msg)
        errors.append(msg)
        _finish_scan_record(scan_id, "failed", 0, 0, "\n".join(errors))
        return

    status = "completed" if not errors else "completed_with_errors"
    _finish_scan_record(scan_id, status, counts["movies"], counts["episodes"], "\n".join(errors))
    logger.info(
        "Delete finished – event=%s target=%r movies=%d episodes=%d status=%s",
        event, target_path, counts["movies"], counts["episodes"], status,
    )


async def _extract_webhook_payload(request: Request) -> tuple:
    """Extract ``(target_path, event_type)`` from query params or a JSON body.

    Sonarr/Radarr put ``eventType`` at the top level of the JSON body; the
    path can be nested (movieFile.path, episodeFile.path, series.path, ...).
    """
    for key in ("path", "directory", "file", "target"):
        value = request.query_params.get(key)
        if value:
            return value, ""

    try:
        payload = await request.json()
    except Exception:
        return None, ""

    if not isinstance(payload, dict):
        return None, ""

    # Radarr/Sonarr payloads often nest the useful path under movie/movieFile/series.
    candidate_keys = (
        "path",
        "directory",
        "file",
        "target",
        "folderPath",
        "folder",
        "relativePath",
    )

    def _find_path(value) -> Optional[str]:
        if isinstance(value, dict):
            for key in candidate_keys:
                maybe = value.get(key)
                if isinstance(maybe, str) and maybe.strip():
                    return maybe
            for nested in value.values():
                found = _find_path(nested)
                if found:
                    return found
        elif isinstance(value, list):
            for nested in value:
                found = _find_path(nested)
                if found:
                    return found
        return None

    event_type = payload.get("eventType")
    if not isinstance(event_type, str):
        event_type = ""
    return _find_path(payload), event_type.strip()


def _normalize_trigger_source(request: Request) -> str:
    source = (request.query_params.get("source") or "").strip().lower()
    if source:
        return source

    user_agent = (request.headers.get("user-agent") or "").lower()
    if "radarr" in user_agent:
        return "radarr"
    if "sonarr" in user_agent:
        return "sonarr"
    if "kodi" in user_agent:
        return "kodi"
    return "api_scan"


def _scan_key_for_target(target_path: str | None, action: str = "scan") -> str:
    prefix = "" if action == "scan" else f"{action}:"
    if not target_path:
        return f"{prefix}{FULL_SCAN_KEY}" if prefix else FULL_SCAN_KEY
    normalized = _normalize_target_path(target_path).lower().rstrip("/")
    return f"{prefix}{normalized}" if normalized else f"{prefix}{FULL_SCAN_KEY}"


def _scan_worker_loop() -> None:
    global _active_scan_key
    global _scan_worker_thread

    while True:
        with _scan_state_lock:
            if not _scan_queue:
                _scan_worker_thread = None
                return
            request = _scan_queue.popleft()
            _queued_scan_keys.discard(request.key)
            _active_scan_key = request.key
            remaining = len(_scan_queue)

        logger.info(
            "Starting queued %s: source=%s target=%r queue_remaining=%d",
            request.action,
            request.trigger_source,
            request.target_path,
            remaining,
        )
        try:
            if request.action == "delete":
                run_delete(request.target_path, request.event_type, request.trigger_source)
            else:
                run_scan(request.target_path, request.trigger_source)
        finally:
            with _scan_state_lock:
                _active_scan_key = None


def _enqueue_scan(
    target_path: str | None,
    trigger_source: str,
    action: str = "scan",
    event_type: str = "",
) -> dict:
    global _scan_worker_thread

    key = _scan_key_for_target(target_path, action)
    worker_should_start = False

    with _scan_state_lock:
        is_running = _active_scan_key is not None
        is_same_path_running = _active_scan_key == key
        has_same_path_pending = key in _queued_scan_keys

        # Consolidate only with *pending* queued entries for the same key.
        # A currently-running same-path scan does not block adding one queued retry.
        if has_same_path_pending:
            payload = {
                "status": f"{action} already queued",
                "trigger_source": trigger_source,
                "consolidated": True,
                "currently_running": is_running,
                "same_path_running": is_same_path_running,
                "queue_depth": len(_scan_queue),
            }
        else:
            _scan_queue.append(
                ScanRequest(
                    key=key,
                    target_path=target_path,
                    trigger_source=trigger_source,
                    action=action,
                    event_type=event_type,
                )
            )
            _queued_scan_keys.add(key)
            payload = {
                "status": f"{action} queued",
                "trigger_source": trigger_source,
                "consolidated": False,
                "currently_running": is_running,
                "same_path_running": is_same_path_running,
                "queue_depth": len(_scan_queue),
            }
            if _scan_worker_thread is None or not _scan_worker_thread.is_alive():
                _scan_worker_thread = threading.Thread(
                    target=_scan_worker_loop,
                    name="scan-worker",
                    daemon=True,
                )
                worker_should_start = True

    if target_path:
        payload["target_path"] = target_path
    if action != "scan":
        payload["action"] = action
        payload["event_type"] = event_type

    if worker_should_start:
        _scan_worker_thread.start()

    logger.info(
        "Enqueued %s request: source=%s target=%r status=%s queue_depth=%s",
        action,
        trigger_source,
        target_path,
        payload.get("status"),
        payload.get("queue_depth"),
    )

    return payload


def _present_video_names(dir_files) -> list:
    """Filter a directory listing down to video filenames."""
    return [n for n in dir_files if os.path.splitext(n)[1].lower() in VIDEO_EXTENSIONS]


def _reconcile_scanned_dir(db_conn, vf: VideoFile, errors: list) -> None:
    """Purge DB file rows under *vf.directory_uri* that vanished from the share.

    Only called with a directory that was successfully listed (the walker's
    scandir for it succeeded, otherwise no VideoFile would exist).
    """
    try:
        purged = reconcile_directory(db_conn, vf.directory_uri, _present_video_names(vf.dir_files))
        if purged:
            logger.info("Reconcile: purged %d stale file(s) under %s", purged, vf.directory_uri)
    except Exception as exc:
        msg = f"Reconcile failed for {vf.directory_uri}: {exc}"
        logger.warning(msg)
        errors.append(msg)


def _parent_dir_uri(directory_uri: str) -> str:
    return directory_uri.rstrip("/").rsplit("/", 1)[0] + "/"


def _reconcile_empty_scan_root(db_conn, share: str, scan_rel: str, errors: list) -> None:
    """Reconcile a targeted scan root that yielded no videos at all.

    This is the "file(s) deleted" case: the walker found nothing, so no
    per-directory reconcile ran.  Guarded by a strict listing – when the
    directory cannot be listed (error), nothing is deleted.
    """
    listing = list_smb_files_strict(build_unc(SMB_HOST, share, scan_rel))
    if listing is None:
        logger.info("Skip reconcile of %s: directory listing failed", scan_rel)
        return
    dir_uri = build_smb_dir_uri(SMB_HOST, share, scan_rel)
    try:
        purged = reconcile_directory(db_conn, dir_uri, _present_video_names(listing))
        if purged:
            logger.info("Reconcile: purged %d stale file(s) under %s", purged, dir_uri)
    except Exception as exc:
        msg = f"Reconcile failed for {dir_uri}: {exc}"
        logger.warning(msg)
        errors.append(msg)


def _process_trailer(db_conn, vf: VideoFile, errors: list) -> None:
    """Register a '<stem>-trailer' file as a movie extra (videoversion)."""
    try:
        id_movie = find_movie_id_by_dir(db_conn, vf.directory_uri)
        if id_movie is None:
            logger.info("Trailer %r skipped: no movie row under %s", vf.filename, vf.directory_uri)
            return
        if register_movie_extra(db_conn, vf.directory_uri, vf.filename, id_movie, "Trailer"):
            logger.info("Registered trailer %r as extra for idMovie=%d", vf.filename, id_movie)
    except Exception as exc:
        msg = f"Trailer {vf.filename}: {exc}"
        logger.warning(msg)
        errors.append(msg)


def _process_extras_dir(db_conn, videos: list, extras_type: str, errors: list) -> None:
    """Register all videos inside an extras folder as extras of the parent movie."""
    parent_uri = _parent_dir_uri(videos[0].directory_uri)
    try:
        id_movie = find_movie_id_by_dir(db_conn, parent_uri)
    except Exception as exc:
        msg = f"Extras lookup failed for {parent_uri}: {exc}"
        logger.warning(msg)
        errors.append(msg)
        return
    if id_movie is None:
        logger.info(
            "Extras dir %s skipped: no movie row in parent folder",
            videos[0].directory_uri,
        )
        return

    for vf in videos:
        if vf.is_sample:
            continue
        type_name = "Trailer" if vf.is_trailer else extras_type
        try:
            if register_movie_extra(db_conn, vf.directory_uri, vf.filename, id_movie, type_name):
                logger.info(
                    "Registered extra %r (%s) for idMovie=%d", vf.filename, type_name, id_movie
                )
        except Exception as exc:
            msg = f"Extra {vf.filename}: {exc}"
            logger.warning(msg)
            errors.append(msg)


def _scan_movies_tree(db_conn, movies_share: str, movies_path: str, errors: list) -> tuple:
    """Walk a movies tree; returns ``(movies_added, dirs_seen)``.

    Per directory: reconcile stale DB rows first (handles upgrades/deletes),
    then movies, then trailers/extras registration.
    """
    logger.info("Scanning movies: smb://%s/%s/%s", SMB_HOST, movies_share, movies_path)
    movies_added = 0
    dirs_seen = 0
    for unc_dir, group in groupby(
        walk_videos(SMB_HOST, movies_share, movies_path, movie_nfo_fallback=True),
        key=lambda v: v.unc_dir
    ):
        videos = sorted(group, key=lambda v: v.filename.lower())
        dirs_seen += 1
        _reconcile_scanned_dir(db_conn, videos[0], errors)

        dir_name = unc_dir.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        extras_type = extras_folder_type(dir_name)
        if extras_type:
            _process_extras_dir(db_conn, videos, extras_type, errors)
            continue

        trailers = []
        for vf in videos:
            if vf.is_sample:
                continue
            if vf.is_trailer:
                trailers.append(vf)
                continue
            try:
                if _process_movie(db_conn, vf):
                    movies_added += 1
            except Exception as exc:
                msg = f"Movie {vf.filename}: {exc}"
                logger.warning(msg)
                errors.append(msg)

        for trailer in trailers:
            _process_trailer(db_conn, trailer, errors)

    return movies_added, dirs_seen


def _scan_tv_library(db_conn, tv_share: str, tv_path: str, errors: list) -> int:
    logger.info("Scanning TV: smb://%s/%s/%s", SMB_HOST, tv_share, tv_path)
    episodes_added = 0
    tv_unc = build_unc(SMB_HOST, tv_share, tv_path)
    for show_name in list_smb_subdirs(tv_unc):
        show_rel = f"{tv_path.rstrip('/')}/{show_name}"
        show_uri = build_smb_dir_uri(SMB_HOST, tv_share, show_rel)
        ep_count = _process_tvshow(db_conn, tv_share, show_name, show_rel, show_rel, show_uri, errors)
        episodes_added += ep_count
    return episodes_added


def _art_url_for(directory_uri: str, filename: str) -> str:
    """Build the smb:// URL for *filename* living in *directory_uri*."""
    parsed = _parse_smb_dir_uri(directory_uri)
    if not parsed:
        return ""
    share, rel = parsed
    return build_smb_file_uri(SMB_HOST, share, f"{rel}/{filename}" if rel else filename)


def _collect_movie_art(vf: VideoFile) -> dict:
    """Classify extended artwork next to a movie file -> {art_type: url}.

    Folder-level poster/fanart are skipped here (handled by the existing
    poster_unc/fanart_unc + NFO logic); stem-prefixed variants and all
    extended types (clearlogo, banner, landscape, clearart, characterart,
    discart) are included.  First candidate per type wins.
    """
    handled = set()
    for sidecar_unc in (vf.poster_unc, vf.fanart_unc):
        if sidecar_unc:
            handled.add(sidecar_unc.replace("\\", "/").rsplit("/", 1)[-1].lower())

    stem = os.path.splitext(vf.filename)[0]
    art: dict = {}
    for name in vf.dir_files:
        if name.lower() in handled:
            continue
        classified = classify_art_file(name, video_stem=stem)
        if not classified or classified.season is not None:
            continue
        if classified.art_type == "thumb":
            continue  # movies use poster; 'thumb' only applies to episodes
        if classified.art_type in art:
            continue
        url = _art_url_for(vf.directory_uri, classified.filename)
        if url:
            art[classified.art_type] = url
    return art


def _sync_file_subtitles(db_conn, vf: VideoFile) -> None:
    """Sync external subtitle streamdetails rows for a video file."""
    if not vf.subtitles:
        return
    id_file = get_file_id(db_conn, vf.directory_uri, vf.filename)
    if id_file is None:
        return
    inserted = sync_subtitle_streams(db_conn, id_file, vf.subtitles)
    if inserted:
        logger.info("Subtitles: %d language row(s) for %r", inserted, vf.filename)


def _process_movie(db_conn, vf: VideoFile) -> bool:
    """Parse .nfo and upsert movie + sidecars.  Returns True when newly added."""
    nfo = None

    if vf.nfo_unc:
        content = read_smb_file(vf.nfo_unc)
        if content:
            nfo = parse_movie_nfo(content)

    if not nfo or not nfo.title:
        guessed = guess_movie_from_filename(vf.filename) or guess_movie_from_filename(vf.directory_uri.rstrip("/").rsplit("/", 1)[-1])
        if not guessed:
            return False
        nfo = MovieNfo(title=guessed.title, year=guessed.year)

    if vf.poster_unc:
        parts = vf.directory_uri.rstrip("/").split("/")
        share_name = parts[3] if len(parts) > 3 else SMB_MOVIES_SHARE
        directory_name = parts[-1]
        nfo.thumb = build_smb_file_uri(SMB_HOST, share_name, f"{directory_name}/poster.jpg")

    if vf.fanart_unc:
        parts = vf.directory_uri.rstrip("/").split("/")
        share_name = parts[3] if len(parts) > 3 else SMB_MOVIES_SHARE
        directory_name = parts[-1]
        fanart_name = vf.fanart_unc.replace("\\", "/").rsplit("/", 1)[-1]
        nfo.fanart = build_smb_file_uri(SMB_HOST, share_name, f"{directory_name}/{fanart_name}")

    outcome = upsert_movie(db_conn, vf.directory_uri, vf.filename, vf.smb_uri, nfo)
    if outcome.created:
        logger.info("Added movie: %r", nfo.title)

    _sync_file_subtitles(db_conn, vf)

    movie_art = _collect_movie_art(vf)
    if movie_art:
        changed = upsert_art_batch(db_conn, "movie", outcome.media_id, movie_art)
        if changed:
            logger.info("Artwork: %d extended art row(s) for %r", changed, nfo.title)

    return outcome.created


def _process_tvshow_art(db_conn, tv_share: str, show_root_rel: str, idShow: int, show_nfo) -> None:
    """Upsert show-level and season artwork found in the show root directory."""
    show_unc = build_unc(SMB_HOST, tv_share, show_root_rel)
    file_names = list_smb_files(show_unc)

    show_art: dict = {}
    season_art: dict = {}
    for name in sorted(file_names):
        classified = classify_art_file(name)
        if not classified:
            continue
        url = build_smb_file_uri(
            SMB_HOST, tv_share, f"{show_root_rel.strip('/')}/{classified.filename}".strip("/")
        )
        if classified.season is None:
            show_art.setdefault(classified.art_type, url)
        else:
            season_art.setdefault(classified.season, {}).setdefault(classified.art_type, url)

    # NFO fallback: only when no local poster/fanart was found.
    if "poster" not in show_art and show_nfo.thumb:
        show_art["poster"] = show_nfo.thumb
    if "fanart" not in show_art and show_nfo.fanart:
        show_art["fanart"] = show_nfo.fanart

    if show_art:
        changed = upsert_art_batch(db_conn, "tvshow", idShow, show_art)
        if changed:
            logger.info("Artwork: %d show art row(s) for idShow=%d", changed, idShow)

    for season_num, art in sorted(season_art.items()):
        id_season = ensure_season(db_conn, idShow, season_num)
        changed = upsert_art_batch(db_conn, "season", id_season, art)
        if changed:
            logger.info(
                "Artwork: %d season art row(s) for idShow=%d season=%d",
                changed, idShow, season_num,
            )


def _process_episode_art(db_conn, vf: VideoFile, outcomes: list) -> None:
    """Upsert a local episode thumb ('<stem>-thumb.jpg' / '<stem>.tbn') if present."""
    if not outcomes:
        return
    stem = os.path.splitext(vf.filename)[0]
    for name in vf.dir_files:
        classified = classify_art_file(name, video_stem=stem)
        if not classified or classified.season is not None or classified.art_type != "thumb":
            continue
        url = _art_url_for(vf.directory_uri, classified.filename)
        if not url:
            continue
        for outcome in outcomes:
            upsert_art_batch(db_conn, "episode", outcome.media_id, {"thumb": url})
        return  # one thumb per video file


def _process_tvshow(
    db_conn,
    tv_share: str,
    show_name: str,
    show_root_rel: str,
    scan_rel: str,
    show_uri: str,
    errors: list,
) -> int:
    """Process a single TV show directory.  Returns number of new episodes."""
    # Read tvshow.nfo
    tvshow_nfo_unc = build_unc(SMB_HOST, tv_share, f"{show_root_rel}/tvshow.nfo")
    content = read_smb_file(tvshow_nfo_unc)
    if not content:
        logger.debug("No tvshow.nfo in %s – skipping", show_root_rel)
        return 0

    show_nfo = parse_tvshow_nfo(content)
    if not show_nfo or not show_nfo.title:
        logger.debug("Invalid tvshow.nfo in %s – skipping", show_root_rel)
        return 0

    try:
        idShow = get_or_create_tvshow(db_conn, show_uri, show_nfo)
    except Exception as exc:
        msg = f"TV show {show_name}: {exc}"
        logger.warning(msg)
        errors.append(msg)
        return 0

    logger.info("TV show: %r (idShow=%d)", show_nfo.title, idShow)

    try:
        _process_tvshow_art(db_conn, tv_share, show_root_rel, idShow, show_nfo)
    except Exception as exc:
        msg = f"TV show artwork {show_name}: {exc}"
        logger.warning(msg)
        errors.append(msg)

    episodes_added = 0
    for unc_dir, group in groupby(
        walk_videos(SMB_HOST, tv_share, scan_rel), key=lambda v: v.unc_dir
    ):
        videos = sorted(group, key=lambda v: v.filename.lower())
        _reconcile_scanned_dir(db_conn, videos[0], errors)

        for vf in videos:
            if vf.is_sample or vf.is_trailer:
                continue
            try:
                if not vf.nfo_unc:
                    continue
                ep_content = read_smb_file(vf.nfo_unc)
                if not ep_content:
                    continue
                ep_nfos = [n for n in parse_episode_nfos(ep_content) if n.title]
                if not ep_nfos:
                    continue
                outcomes = upsert_episodes_for_file(
                    db_conn, vf.directory_uri, vf.filename, vf.smb_uri, idShow, ep_nfos
                )
                for nfo, outcome in zip(ep_nfos, outcomes):
                    if outcome.created:
                        episodes_added += 1
                        logger.info(
                            "Added episode: %r S%sE%s", nfo.title, nfo.season, nfo.episode
                        )
                _sync_file_subtitles(db_conn, vf)
                _process_episode_art(db_conn, vf, outcomes)
            except Exception as exc:
                msg = f"Episode {vf.filename}: {exc}"
                logger.warning(msg)
                errors.append(msg)

    return episodes_added


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

scheduler = AsyncIOScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_history_db()
    _schedule_scan()
    scheduler.start()
    yield
    scheduler.shutdown(wait=False)


def _schedule_scan() -> None:
    """Register the cron-triggered scan job if SCAN_CRON is valid."""
    parts = SCAN_CRON.split()
    if len(parts) != 5:
        logger.warning("SCAN_CRON=%r is not a 5-field cron expression – scheduler disabled.", SCAN_CRON)
        return
    trigger = CronTrigger(
        minute=parts[0],
        hour=parts[1],
        day=parts[2],
        month=parts[3],
        day_of_week=parts[4],
    )
    scheduler.add_job(_async_scan, trigger, id="scheduled_scan", replace_existing=True)
    logger.info("Scheduled scan with cron: %s", SCAN_CRON)


async def _async_scan() -> None:
    """Scheduler callback: enqueue a scan without running in parallel."""
    _enqueue_scan(None, "scheduled")


def run_movie_dedupe_maintenance() -> int:
    """Run movie dedupe as an explicit dashboard maintenance task."""
    if not DB_HOST:
        raise RuntimeError("DB_HOST not configured")

    db_conn = get_connection(DB_HOST, DB_PORT, DB_USER, DB_PASS, DB_NAME)
    try:
        removed = dedupe_movies(db_conn)
        logger.info("Maintenance dedupe complete: removed=%d", removed)
        return removed
    finally:
        db_conn.close()


def run_movie_sort_title_rebuild_maintenance() -> dict:
    """Rebuild movie sort titles as an explicit dashboard maintenance task."""
    if not DB_HOST:
        raise RuntimeError("DB_HOST not configured")

    db_conn = get_connection(DB_HOST, DB_PORT, DB_USER, DB_PASS, DB_NAME)
    try:
        result = rebuild_movie_sort_titles(db_conn)
        logger.info(
            "Maintenance sort-title rebuild complete: updated=%d total=%d",
            result.get("updated", 0),
            result.get("total", 0),
        )
        return result
    finally:
        db_conn.close()


def run_missing_artwork_backfill_maintenance() -> dict:
    """Backfill missing poster/fanart for movies and tvshows from local sidecars/NFO."""
    if not DB_HOST:
        raise RuntimeError("DB_HOST not configured")

    db_conn = get_connection(DB_HOST, DB_PORT, DB_USER, DB_PASS, DB_NAME)
    summary = {
        "movies_examined": 0,
        "movies_updated": 0,
        "tvshows_examined": 0,
        "tvshows_updated": 0,
        "skipped": 0,
    }
    try:
        movie_rows = get_movies_missing_artwork(db_conn)
        for row in movie_rows:
            summary["movies_examined"] += 1
            parsed = _parse_smb_dir_uri(row.get("strPath") or "")
            if not parsed:
                summary["skipped"] += 1
                continue

            share, rel = parsed
            scan_rel = resolve_share_path(SMB_HOST, share, rel, library_type="movies")
            if not smb_dir_exists(build_unc(SMB_HOST, share, scan_rel)):
                summary["skipped"] += 1
                continue

            for vf in walk_videos(SMB_HOST, share, scan_rel):
                if vf.directory_uri.rstrip("/") != build_smb_dir_uri(SMB_HOST, share, scan_rel).rstrip("/"):
                    continue
                poster_url = ""
                fanart_url = ""
                if vf.poster_unc:
                    art_name = vf.poster_unc.replace("\\", "/").rsplit("/", 1)[-1]
                    poster_url = build_smb_file_uri(SMB_HOST, share, f"{scan_rel}/{art_name}".strip("/"))
                if vf.fanart_unc:
                    art_name = vf.fanart_unc.replace("\\", "/").rsplit("/", 1)[-1]
                    fanart_url = build_smb_file_uri(SMB_HOST, share, f"{scan_rel}/{art_name}".strip("/"))
                if backfill_movie_art_if_missing(db_conn, vf.directory_uri, vf.filename, poster_url, fanart_url):
                    summary["movies_updated"] += 1
                break

        tv_rows = get_tvshows_missing_artwork(db_conn)
        for row in tv_rows:
            summary["tvshows_examined"] += 1
            parsed = _parse_smb_dir_uri(row.get("strPath") or "")
            if not parsed:
                summary["skipped"] += 1
                continue

            share, rel = parsed
            scan_rel = resolve_share_path(SMB_HOST, share, rel, library_type="tv")
            show_uri = build_smb_dir_uri(SMB_HOST, share, scan_rel)
            show_unc = build_unc(SMB_HOST, share, scan_rel)
            if not smb_dir_exists(show_unc):
                summary["skipped"] += 1
                continue

            file_names = list_smb_files(show_unc)
            poster_name = _pick_art_filename(file_names, ("poster.jpg", "poster.jpeg", "folder.jpg", "folder.jpeg"))
            fanart_name = _pick_art_filename(file_names, ("fanart.jpg", "fanart.jpeg", "backdrop.jpg", "backdrop.jpeg"))
            poster_url = build_smb_file_uri(SMB_HOST, share, f"{scan_rel}/{poster_name}".strip("/")) if poster_name else ""
            fanart_url = build_smb_file_uri(SMB_HOST, share, f"{scan_rel}/{fanart_name}".strip("/")) if fanart_name else ""

            if not poster_url or not fanart_url:
                tvshow_nfo_unc = build_unc(SMB_HOST, share, f"{scan_rel}/tvshow.nfo")
                content = read_smb_file(tvshow_nfo_unc)
                if content:
                    show_nfo = parse_tvshow_nfo(content)
                    if show_nfo:
                        if not poster_url:
                            poster_url = show_nfo.thumb
                        if not fanart_url:
                            fanart_url = show_nfo.fanart

            if backfill_tvshow_art_if_missing(db_conn, show_uri, poster_url, fanart_url):
                summary["tvshows_updated"] += 1

        logger.info(
            "Missing artwork backfill complete: movies %d/%d, tvshows %d/%d, skipped=%d",
            summary["movies_updated"],
            summary["movies_examined"],
            summary["tvshows_updated"],
            summary["tvshows_examined"],
            summary["skipped"],
        )
        return summary
    finally:
        db_conn.close()


app = FastAPI(title="Kodi Only Scans", lifespan=lifespan)
templates = Jinja2Templates(directory="templates")


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    history = get_history()
    return templates.TemplateResponse(
        "index.html", {"request": request, "history": history}
    )


@app.post("/scan")
@app.get("/scan")
async def trigger_scan(request: Request):
    """Queue a scan (or delete) request; work runs one-at-a-time in FIFO order.

    Sonarr/Radarr delete events (MovieFileDelete, EpisodeFileDelete,
    MovieDelete, SeriesDelete) are routed to the DB cascade; Test events are
    acknowledged without work; everything else triggers a scan as before.
    """
    target_path, event_type = await _extract_webhook_payload(request)
    trigger_source = _normalize_trigger_source(request)

    client_host = request.client.host if request.client else "unknown"
    logger.info(
        "Incoming /scan trigger: method=%s source=%s client=%s target=%r event=%r",
        request.method,
        trigger_source,
        client_host,
        target_path,
        event_type,
    )

    if _is_skip_event(event_type):
        logger.info("Skipping webhook Test event from %s", trigger_source)
        return JSONResponse({"status": "test event acknowledged"}, status_code=200)

    if _is_delete_event(event_type):
        payload = _enqueue_scan(
            target_path, trigger_source, action="delete", event_type=event_type
        )
        return JSONResponse(payload, status_code=202)

    payload = _enqueue_scan(target_path, trigger_source)
    return JSONResponse(payload, status_code=202)


@app.post("/dashboard/maintenance/dedupe")
async def trigger_movie_dedupe(background_tasks: BackgroundTasks):
    """Dashboard-only trigger for movie dedupe maintenance."""
    background_tasks.add_task(run_movie_dedupe_maintenance)
    return JSONResponse({"status": "movie dedupe triggered"}, status_code=202)


@app.post("/dashboard/maintenance/rebuild-sort-titles")
async def trigger_movie_sort_title_rebuild(background_tasks: BackgroundTasks):
    """Dashboard-only trigger for movie sort-title rebuild maintenance."""
    background_tasks.add_task(run_movie_sort_title_rebuild_maintenance)
    return JSONResponse({"status": "movie sort-title rebuild triggered"}, status_code=202)


@app.post("/dashboard/maintenance/backfill-missing-artwork")
async def trigger_missing_artwork_backfill(background_tasks: BackgroundTasks):
    """Dashboard-only trigger for missing poster/fanart backfill."""
    background_tasks.add_task(run_missing_artwork_backfill_maintenance)
    return JSONResponse({"status": "missing artwork backfill triggered"}, status_code=202)


@app.post("/jsonrpc")
async def kodi_jsonrpc(request: Request):
    """Kodi-compatible JSON-RPC surface for VideoLibrary.Scan."""
    payload = await request.json()
    method = payload.get("method")
    request_id = payload.get("id")

    if method != "VideoLibrary.Scan":
        return JSONResponse(
            {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}},
            status_code=200,
        )

    params = payload.get("params") or {}
    target_path = params.get("directory") or params.get("path") or params.get("file") or params.get("target")
    client_host = request.client.host if request.client else "unknown"
    logger.info(
        "Incoming /jsonrpc VideoLibrary.Scan: client=%s target=%r",
        client_host,
        target_path,
    )
    _enqueue_scan(target_path, "jsonrpc")
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": "OK"}, status_code=200)


@app.get("/api/history")
async def api_history():
    return {"history": get_history()}


@app.get("/api/queue")
async def api_queue():
    return {"queue": _queue_state_snapshot()}


# ---------------------------------------------------------------------------
# Entry point (for direct execution)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8282, reload=False)
