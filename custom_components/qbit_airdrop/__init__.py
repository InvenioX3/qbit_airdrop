from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
from datetime import timedelta
from urllib.parse import unquote_plus

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import remux
from . import opensubtitles
from .const import (
    DOMAIN,
    CONF_BASE_PATH,
    CONF_DOWNLOAD_PATH,
    CONF_MOVIE_PATH,
    CONF_TEMP_HA_PATH,
    CONF_SSH_PORT,
    CONF_SSH_USERNAME,
    CONF_MKVMERGE_PATH,
    CONF_NAS_USERNAME,
    CONF_NAS_PASSWORD,
    CONF_RETAIN_LANGUAGES,
    DEFAULT_RETAIN_LANGUAGES,
    CONF_RETAIN_SUBTITLE_LANGUAGES,
    DEFAULT_RETAIN_SUBTITLE_LANGUAGES,
    CONF_OPENSUBTITLES_USERNAME,
    CONF_OPENSUBTITLES_PASSWORD,
    CONF_PAUSE_SUBTITLES_ON_QUOTA,
    CONF_MKVMERGE_HOST_OS,
    DEFAULT_MKVMERGE_HOST_OS,
    LANGUAGE_CHOICES,
    TAG_REMUXED,
    TAG_BLURAY_COPIED,
)
from .store import TorrentStore
from .util import (
    EPISODE_NUM_RE as _EPISODE_NUM_RE,
    detect_episode as _detect_episode,
    is_bluray_structure,
    is_subtitle_file as _is_subtitle_file,
    is_video as _is_video,
    resolve_base as _resolve_base,
    subtitle_episode_code as _subtitle_episode_code,
)

_LOGGER = logging.getLogger(__name__)

_POLL_INTERVAL = timedelta(seconds=15)
_COMMAND_DELAY = 0.25

_LAGGARD_THRESHOLD = timedelta(minutes=10)
_LAGGARD_INTERVAL = timedelta(minutes=30)

_BTIH_HEX_RE = re.compile(r"btih:([A-Fa-f0-9]{40})")
_BTIH_B32_RE = re.compile(r"btih:([A-Za-z2-7]{32})")
_MAGNET_DN_RE = re.compile(r"[?&]dn=([^&]+)")
_INVALID_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

_SEASON_TOKEN_RE = re.compile(r"\bS(\d{1,2})\b(?!-\d)", re.I)
_SEASON_WORD_RE = re.compile(r"\bSeason\s*(\d{1,2})\b", re.I)

_LANG_CODE2_BY_CODE = {c["code"]: c["code2"] for c in LANGUAGE_CHOICES}
_LANG_CODE3_BY_CODE2 = {c["code2"]: c["code"] for c in LANGUAGE_CHOICES}
_LANG_CODE_SET = set(_LANG_CODE2_BY_CODE) | set(_LANG_CODE3_BY_CODE2)
# Subtitle filenames sometimes spell the language out ("2_English.srt")
# rather than use a short code — matched separately since these are whole
# words, not codes that happen to also appear as filename segments.
_LANG_CODE_BY_LABEL = {c["label"].lower(): c["code"] for c in LANGUAGE_CHOICES}


def _resolve_base_path(entry: ConfigEntry) -> str:
    data = entry.options or entry.data or {}
    return (data.get(CONF_BASE_PATH) or "").strip()


def _resolve_download_path(entry: ConfigEntry) -> str:
    data = entry.options or entry.data or {}
    return (data.get(CONF_DOWNLOAD_PATH) or "").strip()


def _resolve_movie_path(entry: ConfigEntry) -> str:
    data = entry.options or entry.data or {}
    return (data.get(CONF_MOVIE_PATH) or "").strip()


def _resolve_temp_ha_path(entry: ConfigEntry) -> str:
    data = entry.options or entry.data or {}
    return (data.get(CONF_TEMP_HA_PATH) or "").strip()


def _resolve_ssh_host(entry: ConfigEntry) -> str:
    # SSH targets the same machine that hosts qBittorrent (and mkvmerge) —
    # reuse the connection host field, stripped of any scheme/port the user
    # may have included there for the WebUI connection.
    data = entry.options or entry.data or {}
    host = (data.get("host") or "").strip().strip("/")
    if "://" in host:
        host = host.split("://", 1)[1]
    return host.split(":", 1)[0]


def _resolve_ssh_port(entry: ConfigEntry) -> int:
    data = entry.options or entry.data or {}
    try:
        return int(data.get(CONF_SSH_PORT) or 22)
    except (TypeError, ValueError):
        return 22


def _resolve_ssh_username(entry: ConfigEntry) -> str:
    data = entry.options or entry.data or {}
    return (data.get(CONF_SSH_USERNAME) or "").strip()


def _resolve_mkvmerge_path(entry: ConfigEntry) -> str:
    data = entry.options or entry.data or {}
    return (data.get(CONF_MKVMERGE_PATH) or "").strip()


def _resolve_nas_username(entry: ConfigEntry) -> str:
    data = entry.options or entry.data or {}
    return (data.get(CONF_NAS_USERNAME) or "").strip()


def _resolve_nas_password(entry: ConfigEntry) -> str:
    data = entry.options or entry.data or {}
    return data.get(CONF_NAS_PASSWORD) or ""


def _resolve_retain_languages(entry: ConfigEntry) -> list[str]:
    data = entry.options or entry.data or {}
    return list(data.get(CONF_RETAIN_LANGUAGES) or DEFAULT_RETAIN_LANGUAGES)


def _resolve_retain_subtitle_languages(entry: ConfigEntry) -> list[str]:
    data = entry.options or entry.data or {}
    return list(data.get(CONF_RETAIN_SUBTITLE_LANGUAGES) or DEFAULT_RETAIN_SUBTITLE_LANGUAGES)


def _resolve_opensubtitles_config(entry: ConfigEntry) -> tuple[str, str]:
    data = entry.options or entry.data or {}
    return (
        (data.get(CONF_OPENSUBTITLES_USERNAME) or "").strip(),
        data.get(CONF_OPENSUBTITLES_PASSWORD) or "",
    )


def _resolve_pause_subtitles_on_quota(entry: ConfigEntry) -> bool:
    data = entry.options or entry.data or {}
    return bool(data.get(CONF_PAUSE_SUBTITLES_ON_QUOTA, False))


def _resolve_is_windows(entry: ConfigEntry) -> bool:
    data = entry.options or entry.data or {}
    return (data.get(CONF_MKVMERGE_HOST_OS) or DEFAULT_MKVMERGE_HOST_OS) == "windows"


def _cleanup_temp_folders_sync(temp_root: str, existing_names: set[str]) -> dict:
    """Blocking filesystem work — must be run via hass.async_add_executor_job.
    Returns diagnostic counts plus the list of folder paths actually removed.
    A folder is a removal candidate once no torrent — in any state — still
    exists with that exact name; as long as qBittorrent still tracks it at
    all (even just seeding), its folder is left alone. No further content
    check beyond that: once a torrent's gone from qBittorrent entirely,
    whatever's left behind (including leftovers from qBittorrent itself
    occasionally failing to fully clean up on delete) is removed too."""
    result = {
        "scanned": 0,
        "orphaned": 0,
        "removed": [],
    }

    try:
        entries = os.listdir(temp_root)
    except OSError:
        _LOGGER.exception("[QBIT] temp cleanup: could not list %s", temp_root)
        return result

    for name in entries:
        folder_path = os.path.join(temp_root, name)
        if not os.path.isdir(folder_path):
            continue

        result["scanned"] += 1

        if name in existing_names:
            continue  # still tracked by qBittorrent, in any state

        result["orphaned"] += 1

        try:
            shutil.rmtree(folder_path)
            result["removed"].append(folder_path)
        except OSError:
            _LOGGER.exception("[QBIT] temp cleanup: could not remove %s", folder_path)

    return result


def _magnet_display_name(magnet: str) -> str:
    match = _MAGNET_DN_RE.search(magnet)
    if not match:
        return ""

    name = unquote_plus(match.group(1)).strip()
    name = _INVALID_PATH_CHARS_RE.sub(" ", name).strip(" .")
    return name


def _extract_hash(magnet: str) -> str:
    match = _BTIH_HEX_RE.search(magnet)
    if match:
        return match.group(1).lower()

    match = _BTIH_B32_RE.search(magnet)
    if match:
        return base64.b32decode(match.group(1).upper()).hex()

    return ""


def _detect_season(name: str) -> str:
    match = _SEASON_TOKEN_RE.search(name)
    if not match:
        match = _SEASON_WORD_RE.search(name)
    return f"S{int(match.group(1)):02d}" if match else ""


def _subtitle_search_params(category: str, season: str, token_type: str, file_rel_path: str, clean_title: str) -> dict | None:
    """Builds the structured OpenSubtitles search parameters from data we
    already know to be correct — never anything guessed or looked up.
    Movies use the title+year already embedded in clean_title ("Title
    (Year)"); TV uses the show name plus season/episode numbers, with
    "complete" packs deriving season from the file's own (already
    normalized) parent folder rather than the record's season field, which
    is only populated for the single-season token types."""
    if not category:
        m = re.match(r"^(.*?)\s*\((\d{4})\)\s*$", clean_title or "")
        if not m:
            return None
        return {"query": m.group(1), "year": int(m.group(2))}

    episode_code = _detect_episode(os.path.basename(file_rel_path))
    if not episode_code:
        return None
    episode_nums = _EPISODE_NUM_RE.findall(episode_code)
    if not episode_nums:
        return None

    if token_type == "complete":
        parent_leaf = file_rel_path.rsplit("/", 1)[0].rsplit("/", 1)[-1] if "/" in file_rel_path else ""
        season_str = _detect_season(parent_leaf)
    else:
        season_str = season

    season_digits = re.sub(r"\D", "", season_str or "")
    if not season_digits:
        return None

    return {
        "query": category,
        "season_number": int(season_digits),
        "episode_number": int(episode_nums[0]),
    }


def _detect_filename_language(basename: str) -> str:
    """Looks for a known language code, or the full spelled-out language
    name, as its own delimited segment in a subtitle's filename (e.g.
    "...EDGE2020.eng.srt" -> "eng", "...en.srt[eztv.re]" -> "eng",
    "2_English.srt" -> "eng"). Falls back to English when nothing
    recognizable is found, same as the assumption used elsewhere when a
    track's language can't be determined."""
    segments = re.split(r"[.\s_\[\]()-]+", basename.lower())
    for seg in segments:
        if seg in _LANG_CODE_SET:
            return _LANG_CODE3_BY_CODE2.get(seg, seg)
        if seg in _LANG_CODE_BY_LABEL:
            return _LANG_CODE_BY_LABEL[seg]
    return "eng"


def _find_external_subtitles(index_files: list[dict], video_rel_path: str, category: str) -> list[dict]:
    """.srt/.ass files already present in the torrent that belong to this
    specific video — matched by episode code for TV (the same
    _detect_episode used for renaming, so it's just as tolerant of odd
    filenames, checking the subtitle's parent folder too when its own
    filename doesn't carry the code), or any subtitle present at all for
    movies, since a movie torrent is effectively always a single video file
    with nothing else it could belong to."""
    candidates = [f for f in index_files if _is_subtitle_file(f["path"])]
    if not candidates:
        return []

    if not category:
        return candidates

    video_episode = _detect_episode(os.path.basename(video_rel_path))
    if not video_episode:
        return []

    return [f for f in candidates if _subtitle_episode_code(f["path"]) == video_episode]


def _file_in_season_folder(path: str) -> bool:
    if "/" not in path:
        return False
    parent_leaf = path.rsplit("/", 1)[0].rsplit("/", 1)[-1]
    return bool(_detect_season(parent_leaf))


def _root_folder(folders: list[str]) -> str:
    return next((f for f in folders if "/" not in f), "")


def _is_due(meta: dict, now) -> bool:
    added_at = meta.get("added_at")
    if added_at is None:
        return True

    if now - added_at < _LAGGARD_THRESHOLD:
        return True

    last_checked_at = meta.get("last_checked_at")
    if last_checked_at is None:
        return True

    return now - last_checked_at >= _LAGGARD_INTERVAL


def _sibling_path(path: str, new_name: str) -> str:
    if "/" in path:
        parent = path.rsplit("/", 1)[0]
        return f"{parent}/{new_name}"
    return new_name


def _build_location(base_path: str, *parts: str, is_windows: bool = True) -> str:
    sep = "\\" if is_windows else "/"
    other = "/" if is_windows else "\\"
    normalized = base_path.strip().replace(other, sep).rstrip(sep)
    segments = [normalized] + [p.strip("\\/ ") for p in parts if p]
    return sep.join(segments) + sep


async def _fetch_index(session, base, torrent_hash: str) -> dict | None:
    try:
        async with session.get(
            f"{base}/api/v2/torrents/files",
            params={"hash": torrent_hash},
            timeout=15,
        ) as resp:
            if resp.status != 200:
                return None
            files_raw = await resp.json(content_type=None)
    except Exception:
        _LOGGER.exception("[QBIT] fetch index request error hash=%s", torrent_hash)
        return None

    if not files_raw:
        return None

    files = []
    folders = set()

    for entry in files_raw:
        path = str(entry.get("name") or "")
        if not path:
            continue

        files.append({
            "id": entry.get("index"),
            "path": path,
            "size": entry.get("size"),
            "priority": entry.get("priority"),
        })

        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            folders.add("/".join(parts[:i]))

    return {
        "files": files,
        "folders": sorted(folders),
    }


async def _cleanup_temp_folders(hass, session, base, temp_ha_path) -> None:
    if not temp_ha_path:
        return

    try:
        async with session.get(
            f"{base}/api/v2/torrents/info",
            params={"filter": "all"},
            timeout=10,
        ) as resp:
            if resp.status != 200:
                return
            live = await resp.json(content_type=None)
    except Exception:
        _LOGGER.exception("[QBIT] temp cleanup: torrent list fetch failed")
        return

    if not isinstance(live, list):
        return

    # The temp folder name and qBittorrent's own tracked torrent name are the
    # same string permanently — our renames only touch content inside that
    # folder, never the folder itself or qBittorrent's own tracked name. A
    # folder is only a removal candidate once no torrent, in any state,
    # still exists with that name — state doesn't matter, only whether it's
    # still tracked at all.
    existing_names = {str(t.get("name") or "") for t in live}
    _LOGGER.warning(
        "[QBIT] temp cleanup: %d torrents currently tracked",
        len(existing_names),
    )

    # qBittorrent answered with 200 but reported zero torrents — never trust
    # this enough to proceed. A momentary startup race, a transient bug, or
    # any other reason the response undercounts would otherwise make every
    # folder look orphaned and wipe them all. Skip this pass entirely rather
    # than risk it; the next scheduled run (or a manual trigger) tries again.
    if not existing_names:
        _LOGGER.warning(
            "[QBIT] temp cleanup: qBittorrent reported zero torrents — "
            "treating as a suspicious response and skipping this pass "
            "rather than risk mass-deleting folders"
        )
        return

    result = await hass.async_add_executor_job(
        _cleanup_temp_folders_sync, temp_ha_path, existing_names,
    )
    _LOGGER.warning(
        "[QBIT] temp cleanup: %d folder(s) scanned, %d orphaned (no matching "
        "torrent left), %d removed",
        result["scanned"], result["orphaned"], len(result["removed"]),
    )
    for path in result["removed"]:
        _LOGGER.debug("[QBIT] temp cleanup removed %s", path)


async def _qbit_command(session, base, endpoint, data, *, timeout=10) -> bool:
    try:
        async with session.post(
            f"{base}/api/v2/torrents/{endpoint}",
            data=data,
            timeout=timeout,
        ) as resp:
            if resp.status >= 400:
                _LOGGER.warning(
                    "[QBIT] %s failed status=%s data=%s",
                    endpoint, resp.status, data,
                )
                return False
    except Exception:
        _LOGGER.exception("[QBIT] %s request error data=%s", endpoint, data)
        return False

    _LOGGER.debug("[QBIT] %s ok data=%s", endpoint, data)
    await asyncio.sleep(_COMMAND_DELAY)
    return True


async def _rename_folder(session, base, torrent_hash, old_path, new_path) -> bool:
    if not old_path or not new_path or old_path == new_path:
        _LOGGER.debug("[QBIT] renameFolder skipped old=%r new=%r", old_path, new_path)
        return True

    return await _qbit_command(
        session, base, "renameFolder",
        {"hash": torrent_hash, "oldPath": old_path, "newPath": new_path},
        timeout=30,
    )


async def _rename_file(session, base, torrent_hash, old_path, new_path) -> bool:
    if not old_path or not new_path or old_path == new_path:
        _LOGGER.debug("[QBIT] renameFile skipped old=%r new=%r", old_path, new_path)
        return True

    return await _qbit_command(
        session, base, "renameFile",
        {"hash": torrent_hash, "oldPath": old_path, "newPath": new_path},
        timeout=30,
    )


async def _add_tags(session, base, torrent_hash, tags: str) -> bool:
    return await _qbit_command(
        session, base, "addTags",
        {"hashes": torrent_hash, "tags": tags},
    )


async def _set_file_priority(session, base, torrent_hash, file_ids, priority) -> bool:
    if not file_ids:
        return True

    return await _qbit_command(
        session, base, "filePrio",
        {
            "hash": torrent_hash,
            "id": "|".join(str(i) for i in file_ids),
            "priority": priority,
        },
    )


async def _start_torrent(session, base, torrent_hash) -> bool:
    return await _qbit_command(session, base, "start", {"hashes": torrent_hash})


async def _apply_file_priorities(session, base, torrent_hash, files, keep_ids) -> bool:
    drop_ids = [f["id"] for f in files if f["id"] not in keep_ids]
    return await _set_file_priority(session, base, torrent_hash, drop_ids, 0)


async def _rename_single_file_target(
    session, base, torrent_hash, files, largest, root_folder, file_rel_name,
) -> bool:
    """Movie and single-episode ("se") torrents both boil down to: rename the
    one video file to file_rel_name, relative to the torrent's own root —
    which is never itself renamed or relocated. That root stays exactly
    qBittorrent's own permanently unique torrent name/location, which is
    what prevents any collision between different torrents outright; any
    category/season structure is created as a nested subfolder within it
    via file_rel_name itself, not by touching the root."""
    ok = True

    if largest:
        ext = os.path.splitext(largest["path"])[1]
        new_path = (
            f"{root_folder}/{file_rel_name}{ext}"
            if root_folder else f"{file_rel_name}{ext}"
        )
        ok &= await _rename_file(session, base, torrent_hash, largest["path"], new_path)

    subtitle_ids = {f["id"] for f in files if _is_subtitle_file(f["path"])}
    keep_ids = ({largest["id"]} if largest else set()) | subtitle_ids
    ok &= await _apply_file_priorities(session, base, torrent_hash, files, keep_ids)

    return ok


async def _process_queue_item(session, base, torrent_hash, meta, index) -> tuple[bool, bool]:
    """Renames per the existing classification pipeline. The torrent's own
    root folder is never renamed or relocated — it stays exactly
    qBittorrent's own permanently unique torrent name and location, which
    alone is what prevents any collision between different torrents.
    Category/season structure is created purely as a nested subfolder
    *within* that unchanged root (via each file's own relative rename
    target), never by touching or moving the root itself.

    No cross-torrent dedup is needed for the same reason: two torrents can
    never collide on disk if they always live in separate root folders — a
    later-finishing duplicate (a repack, a second copy of the same episode)
    simply overwrites the earlier one's output once the remux pass reaches
    the shared final destination, which is the desired behavior.

    Returns (done, next_stage); next_stage is None for an unrecognized token
    type (nothing for a later pass to do), "awaiting_bluray_copy" for a raw
    Blu-ray disc structure (skips rename/remux — copied wholesale to the
    Movies location once complete instead), or "awaiting_remux" otherwise."""
    token_type = meta["token_type"]
    category = meta["category"]
    season = meta["season"]
    rename_name = meta["rename_name"]

    files = index["files"]
    folders = index["folders"]
    root_folder = _root_folder(folders)

    videos = [f for f in files if _is_video(f["path"])]
    largest = max(videos, key=lambda f: f["size"]) if videos else None
    is_bluray = is_bluray_structure(folders)

    _LOGGER.debug(
        "[QBIT] process hash=%s token_type=%r category=%r videos=%s largest=%r root_folder=%r is_bluray=%s",
        torrent_hash, token_type, category, len(videos),
        largest["path"] if largest else None, root_folder, is_bluray,
    )

    if is_bluray:
        # Raw Blu-ray disc dump (BDMV/STREAM structure) — the individual
        # stream files don't carry episode/title info of their own, and
        # discs vary too much to classify without running the actual index
        # through mkvmerge, which isn't possible until the whole thing has
        # downloaded. Treated as a single opaque unit: keep every file,
        # rename nothing, skip remux entirely, and copy the whole folder to
        # the Movies location once complete instead (_run_bluray_copy_pass).
        ok = await _apply_file_priorities(session, base, torrent_hash, files, {f["id"] for f in files})
        ok &= await _start_torrent(session, base, torrent_hash)
        _LOGGER.warning(
            "[QBIT] hash=%s is a Blu-ray disc structure — keeping all files untouched, "
            "will copy to Movies location once complete",
            torrent_hash,
        )
        return ok, "awaiting_bluray_copy"

    ok = True

    if not category:
        # Movie (token_type "year", or unclassified — no season signal at
        # all). Stays flat within the untouched root — no subfolder needed.
        ok &= await _rename_single_file_target(
            session, base, torrent_hash, files, largest, root_folder,
            rename_name,
        )

    elif token_type == "se":
        # Single episode — nests under a season subfolder within the
        # torrent's own untouched root.
        ok &= await _rename_single_file_target(
            session, base, torrent_hash, files, largest, root_folder,
            f"{season}/{rename_name}",
        )

    elif token_type in ("s", "season"):
        # Single-season pack — every episode file normalizes into the same
        # season subfolder within the untouched root, regardless of
        # whatever folder structure it originally shipped in.
        subtitle_ids = {f["id"] for f in files if _is_subtitle_file(f["path"])}

        # The season is already known from the title, so a file only has to
        # carry its own episode code — not sit in a folder that names the
        # season. That folder requirement silently deselected every episode
        # whenever the root folder was range-named ("Show.S02E08-13.1080p"),
        # the files were bare top-level, or the folder name was foreign. Two
        # files sharing one episode code (a sample, a duplicate) can't be
        # renamed onto the same target, so the largest one wins.
        best_by_episode: dict[str, dict] = {}
        for f in videos:
            code = _detect_episode(os.path.basename(f["path"]))
            if code and (
                code not in best_by_episode
                or (f["size"] or 0) > (best_by_episode[code]["size"] or 0)
            ):
                best_by_episode[code] = f
        keep_ids = {f["id"] for f in best_by_episode.values()} | subtitle_ids

        for f in videos:
            if f["id"] not in keep_ids:
                _LOGGER.debug(
                    "[QBIT] episode rename skipped (not a recognized episode, or a smaller duplicate) path=%s",
                    f["path"],
                )
                continue
            episode = _detect_episode(os.path.basename(f["path"]))
            ext = os.path.splitext(f["path"])[1]
            new_path = f"{season}/{category} {episode}{ext}"
            ok &= await _rename_file(session, base, torrent_hash, f["path"], new_path)

        ok &= await _apply_file_priorities(session, base, torrent_hash, files, keep_ids)

    elif token_type == "complete":
        # Full-series pack — each episode stays under its own already-
        # nested season subfolder (normalized below), which the remux pass
        # reads directly off each file's parent folder.
        subtitle_ids = {f["id"] for f in files if _is_subtitle_file(f["path"])}
        keep_ids = {
            f["id"] for f in videos
            if _file_in_season_folder(f["path"])
            and _detect_episode(os.path.basename(f["path"]))
        } | subtitle_ids

        for f in videos:
            if f["id"] not in keep_ids:
                _LOGGER.debug(
                    "[QBIT] episode rename skipped (not a recognized episode) path=%s",
                    f["path"],
                )
                continue
            episode = _detect_episode(os.path.basename(f["path"]))
            ext = os.path.splitext(f["path"])[1]
            new_path = _sibling_path(f["path"], f"{category} {episode}{ext}")
            ok &= await _rename_file(session, base, torrent_hash, f["path"], new_path)

        # Normalize nested season subfolders (e.g. "Season 1" -> "S01") so
        # the remux pass can reliably read each file's season straight off
        # its own parent folder. The root folder itself stays untouched.
        for folder in folders:
            if folder == root_folder:
                continue
            leaf = folder.rsplit("/", 1)[-1]
            normalized = _detect_season(leaf)
            if not normalized or normalized == leaf:
                continue
            parent = folder.rsplit("/", 1)[0]
            new_path = f"{parent}/{normalized}"
            ok &= await _rename_folder(session, base, torrent_hash, folder, new_path)

        ok &= await _apply_file_priorities(session, base, torrent_hash, files, keep_ids)

    else:
        _LOGGER.warning(
            "[QBIT] unrecognized token_type=%s hash=%s — skipping rename pipeline",
            token_type, torrent_hash,
        )
        return True, None

    ok &= await _start_torrent(session, base, torrent_hash)
    return ok, "awaiting_remux"


# qBittorrent 5.x renamed pausedUP -> stoppedUP (the stoppedDL handling
# elsewhere already relies on the 5.x names); both are kept so either version
# works. A complete torrent that qBittorrent leaves stopped — e.g. a re-added
# one whose files already existed, stopped by the stop condition once the
# recheck finished — reports stoppedUP and must still count as finished.
_COMPLETE_STATES = {
    "uploading", "stalledup", "forcedup", "pausedup", "stoppedup", "queuedup", "checkingup",
}


async def _resume_if_stopped(hass, entry, session, base, torrent_hash: str, state: str) -> None:
    """Starts a complete-but-stopped torrent once per HA session. The stop
    condition exists so this integration can rename before anything
    downloads, with _process_queue_item starting the torrent afterward — but
    on a re-add that start can land while qBittorrent is still rechecking,
    and the stop condition then fires after the check and leaves the torrent
    stopped. Starting it again here puts it back to seeding like any other
    finished torrent."""
    if state != "stoppedup":
        return
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    restarted = entry_data.setdefault("restarted", set())
    if torrent_hash in restarted:
        return
    restarted.add(torrent_hash)
    _LOGGER.warning("[QBIT] hash=%s is complete but stopped (stoppedUP) — starting it", torrent_hash)
    await _start_torrent(session, base, torrent_hash)


def _remux_dest_dir(tv_shows_path, movie_path, category, token_type, season, file_rel_path, is_windows) -> str:
    """Where a given (already-relocated-by-setLocation) file's remuxed
    output should land. TV nests under category[\\season]; "complete" packs
    detect the season from the file's own current parent folder, since
    multi-season torrents nest episodes under normalized season-code
    subfolders rather than a single fixed season.

    file_rel_path is qBittorrent's own torrent-internal relative path, which
    is always forward-slash regardless of host OS (BitTorrent's own
    convention, not a filesystem path) — only the _build_location calls
    below touch a real host path and need is_windows."""
    if not category:
        return movie_path

    if token_type == "complete":
        parent_leaf = file_rel_path.rsplit("/", 1)[0].rsplit("/", 1)[-1] if "/" in file_rel_path else ""
        season_seg = _detect_season(parent_leaf)
        return (
            _build_location(tv_shows_path, category, season_seg, is_windows=is_windows)
            if season_seg else _build_location(tv_shows_path, category, is_windows=is_windows)
        )

    return _build_location(tv_shows_path, category, season, is_windows=is_windows)


async def _run_remux_pass(hass, entry, session, base, store) -> None:
    pending_remux = {h: rec for h, rec in store.torrents.items() if rec.get("stage") == "awaiting_remux"}
    if not pending_remux:
        return

    ssh_host = _resolve_ssh_host(entry)
    ssh_username = _resolve_ssh_username(entry)
    mkvmerge_path = _resolve_mkvmerge_path(entry)
    if not (ssh_host and ssh_username and mkvmerge_path):
        _LOGGER.warning(
            "[QBIT] remux pass: SSH not fully configured (host=%r user=%r mkvmerge_path=%r) — "
            "%d torrent(s) waiting in awaiting_remux, none will be processed until all three are set",
            ssh_host, ssh_username, mkvmerge_path, len(pending_remux),
        )
        return

    tv_shows_path = _resolve_base_path(entry)
    movie_path = _resolve_movie_path(entry)
    nas_username = _resolve_nas_username(entry)
    nas_password = _resolve_nas_password(entry)
    retain_languages = _resolve_retain_languages(entry)
    retain_subtitle_languages = _resolve_retain_subtitle_languages(entry)
    os_username, os_password = _resolve_opensubtitles_config(entry)
    pause_on_quota = _resolve_pause_subtitles_on_quota(entry)
    os_state = {"token": None, "attempted": False}
    is_windows = _resolve_is_windows(entry)
    sep = "\\" if is_windows else "/"

    # Quota-exhaustion pause is deliberately in-memory only (not persisted) —
    # the only consequence of losing it on an HA restart is one wasted retry
    # that immediately re-detects the exhaustion and backs off again, which
    # doesn't justify the overhead of a persistent store for something this
    # low-stakes and self-correcting.
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    remuxing_hashes = entry_data.setdefault("remuxing", set())
    quota_exhausted_until = entry_data.get("subtitle_quota_exhausted_until")
    subtitles_paused = bool(
        pause_on_quota and quota_exhausted_until and dt_util.utcnow() < quota_exhausted_until
    )
    if subtitles_paused:
        _LOGGER.debug(
            "[QBIT] remux pass: subtitle fetching paused until %s (quota previously exhausted)",
            quota_exhausted_until,
        )

    try:
        async with session.get(
            f"{base}/api/v2/torrents/info",
            params={"filter": "all"},
            timeout=10,
        ) as resp:
            if resp.status != 200:
                _LOGGER.warning("[QBIT] remux pass: torrent list fetch status=%s", resp.status)
                return
            live = await resp.json(content_type=None)
    except Exception:
        _LOGGER.exception("[QBIT] remux pass: torrent list fetch failed")
        return

    if not isinstance(live, list):
        return

    live_by_hash = {str(t.get("hash") or "").lower(): t for t in live}
    ssh_port = _resolve_ssh_port(entry)
    private_key, _public_key = await remux.get_or_create_keypair(hass, entry.entry_id)

    _LOGGER.debug("[QBIT] remux pass: %d torrent(s) currently awaiting remux", len(pending_remux))

    changed = False

    for torrent_hash, rec in pending_remux.items():
        t = live_by_hash.get(torrent_hash)
        if not t:
            _LOGGER.warning(
                "[QBIT] remux pass: hash=%s no longer in qBittorrent, dropping from tracking",
                torrent_hash,
            )
            store.torrents.pop(torrent_hash, None)
            changed = True
            continue

        state = str(t.get("state") or "").lower()
        if state not in _COMPLETE_STATES:
            _LOGGER.debug("[QBIT] remux pass: hash=%s not complete yet (state=%s)", torrent_hash, state)
            continue

        await _resume_if_stopped(hass, entry, session, base, torrent_hash, state)

        tag_set = {tg.strip() for tg in str(t.get("tags") or "").split(",") if tg.strip()}
        if TAG_REMUXED in tag_set:
            _LOGGER.warning("[QBIT] remux pass: hash=%s already tagged %s, skipping", torrent_hash, tag_set)
            continue

        category = rec.get("category") or ""
        token_type = rec.get("token_type") or ""
        season = rec.get("season") or ""

        if not category and not movie_path:
            _LOGGER.warning("[QBIT] remux pass: hash=%s is a movie but Movies save path isn't configured", torrent_hash)
            continue
        if category and not tv_shows_path:
            _LOGGER.warning("[QBIT] remux pass: hash=%s is TV but TV Shows save path isn't configured", torrent_hash)
            continue

        index = await _fetch_index(session, base, torrent_hash)
        if not index:
            _LOGGER.warning("[QBIT] remux pass: hash=%s file index fetch failed", torrent_hash)
            continue

        save_path = str(t.get("save_path") or "").rstrip("\\/")
        all_video_files = [f for f in index["files"] if _is_video(f["path"])]
        videos = [f for f in all_video_files if f.get("priority") != 0]
        if not videos:
            _LOGGER.warning(
                "[QBIT] remux pass: hash=%s no eligible (kept) video files — all video files priority=0? %s",
                torrent_hash, [(f["path"], f.get("priority")) for f in all_video_files],
            )
            continue

        _LOGGER.warning(
            "[QBIT] remux pass: starting hash=%s category=%r token_type=%r files=%d save_path=%s",
            torrent_hash, category, token_type, len(videos), save_path,
        )

        # In-memory only — read by the active-torrents endpoint so the card
        # can show "Remuxing" instead of the torrent's seeding/complete state.
        remuxing_hashes.add(torrent_hash)
        conn = None
        try:
            conn = await remux.open_connection(ssh_host, ssh_port, ssh_username, private_key)
            if conn is None:
                _LOGGER.warning(
                    "[QBIT] remux pass: hash=%s could not establish SSH connection, will retry next pass",
                    torrent_hash,
                )
                continue

            all_succeeded = True

            for f in videos:
                # Disc images are copied as-is, never remuxed: their contents
                # vary too much for mkvmerge, and feeding one in produced
                # runaway output that filled the destination disk.
                is_iso = os.path.splitext(f["path"])[1].lower() == ".iso"
                file_name = (
                    os.path.basename(f["path"]) if is_iso
                    else os.path.splitext(os.path.basename(f["path"]))[0] + ".mkv"
                )
                source_path = f"{save_path}{sep}{f['path'].replace('/', sep)}"
                dest_dir = _remux_dest_dir(
                    tv_shows_path, movie_path, category, token_type, season, f["path"], is_windows,
                )
                dest_path = f"{dest_dir.rstrip(sep)}{sep}{file_name}"

                _LOGGER.warning(
                    "[QBIT] remux pass: hash=%s attempting %s file=%s source=%s dest=%s",
                    torrent_hash, "COPY (disc image)" if is_iso else "remux", file_name, source_path, dest_path,
                )

                if is_iso:
                    if await remux.copy_file(conn, source_path, dest_path, nas_username, nas_password, is_windows):
                        _LOGGER.warning(
                            "[QBIT] remux pass: hash=%s file=%s COPIED -> %s",
                            torrent_hash, file_name, dest_path,
                        )
                    else:
                        _LOGGER.warning(
                            "[QBIT] remux pass: hash=%s file=%s copy FAILED — will retry next pass",
                            torrent_hash, file_name,
                        )
                        all_succeeded = False
                    continue

                clean_title = (rec.get("clean_title") or "").strip()
                video_title = clean_title if not category else ""

                identify = await remux.identify_tracks(conn, mkvmerge_path, source_path)
                if identify is None:
                    _LOGGER.warning(
                        "[QBIT] remux pass: hash=%s file=%s identify FAILED — will retry next pass",
                        torrent_hash, file_name,
                    )
                    all_succeeded = False
                    continue

                plan = remux.plan_tracks(identify, retain_languages, retain_subtitle_languages)

                subtitle_fetches = []
                still_missing_langs = list(plan["missing_subtitle_langs"])

                # Bundled files are checked for every language without an
                # embedded SDH track, not just missing ones: a bundled SDH
                # file beats an embedded non-SDH track.
                non_sdh_langs = [
                    c for c in (retain_subtitle_languages or DEFAULT_RETAIN_SUBTITLE_LANGUAGES)
                    if c not in plan["sdh_subtitle_langs"]
                ]
                if non_sdh_langs:
                    external_subs = _find_external_subtitles(index["files"], f["path"], category)
                    external_by_lang: dict[str, list[dict]] = {}
                    for sub_f in external_subs:
                        lang = _detect_filename_language(os.path.basename(sub_f["path"]))
                        external_by_lang.setdefault(lang, []).append(sub_f)

                    for lang_code in non_sdh_langs:
                        matches = external_by_lang.get(lang_code)
                        if not matches:
                            continue
                        sdh_matches = [
                            s for s in matches if remux.is_sdh_filename(s["path"], lang_code)
                        ]
                        if sdh_matches:
                            matches = sdh_matches
                            remux.drop_embedded_subtitles(plan, identify, lang_code)
                        elif lang_code not in still_missing_langs:
                            continue
                        # Multiple torrent-provided files can resolve to the same
                        # language (e.g. differently-numbered .srt files inside a
                        # per-episode folder) — all of them get injected rather
                        # than silently picking one, distinguished by a numbered
                        # suffix on the track name when there's more than one.
                        multiple = len(matches) > 1
                        for i, sub_f in enumerate(matches, start=1):
                            sub_source_path = f"{save_path}{sep}{sub_f['path'].replace('/', sep)}"
                            track_name = remux.injected_subtitle_track_name("torrent")
                            if multiple:
                                track_name = f"{track_name} #{i}"
                            subtitle_fetches.append({
                                "lang": lang_code,
                                "track_name": track_name,
                                "remote_path": sub_source_path,
                            })
                            _LOGGER.warning(
                                "[QBIT] remux pass: hash=%s using torrent-provided subtitle lang=%s for file=%s (%s)",
                                torrent_hash, lang_code, file_name, sub_f["path"],
                            )
                        if lang_code in still_missing_langs:
                            still_missing_langs.remove(lang_code)

                if still_missing_langs and os_username and os_password and not subtitles_paused:
                    if os_state["token"] is None and not os_state["attempted"]:
                        os_state["attempted"] = True
                        os_state["token"] = await opensubtitles.login(session, os_username, os_password)
                        if os_state["token"] is None:
                            _LOGGER.warning(
                                "[QBIT] remux pass: OpenSubtitles login failed — skipping subtitle fetch this pass",
                            )

                    search_params = _subtitle_search_params(category, season, token_type, f["path"], clean_title)
                    if os_state["token"] and search_params:
                        for lang_code in still_missing_langs:
                            lang2 = _LANG_CODE2_BY_CODE.get(lang_code, lang_code)
                            try:
                                attrs = await opensubtitles.search(
                                    session, os_state["token"], language=lang2, **search_params,
                                )
                                files_found = (attrs or {}).get("files") or []
                                file_id = files_found[0].get("file_id") if files_found else None
                                if not file_id:
                                    _LOGGER.debug(
                                        "[QBIT] remux pass: no OpenSubtitles match lang=%s params=%s",
                                        lang_code, search_params,
                                    )
                                    continue
                                url = await opensubtitles.request_download(
                                    session, os_state["token"], file_id,
                                )
                            except opensubtitles.QuotaExceededError:
                                if pause_on_quota:
                                    entry_data["subtitle_quota_exhausted_until"] = (
                                        dt_util.utcnow() + timedelta(hours=24)
                                    )
                                    _LOGGER.warning(
                                        "[QBIT] remux pass: OpenSubtitles quota exceeded — pausing "
                                        "subtitle fetching for 24h, rest of remux proceeds normally",
                                    )
                                subtitles_paused = True
                                break
                            if not url:
                                continue
                            subtitle_fetches.append({
                                "lang": lang_code,
                                "track_name": remux.injected_subtitle_track_name(),
                                "url": url,
                            })
                            _LOGGER.warning(
                                "[QBIT] remux pass: hash=%s fetched subtitle lang=%s for file=%s",
                                torrent_hash, lang_code, file_name,
                            )
                    elif not search_params:
                        _LOGGER.debug(
                            "[QBIT] remux pass: hash=%s could not build subtitle search params for file=%s",
                            torrent_hash, file_name,
                        )

                success = await remux.write_remuxed_file(
                    conn, mkvmerge_path, source_path, dest_path, identify, plan, video_title or None,
                    subtitle_fetches, nas_username, nas_password, is_windows,
                )

                if success:
                    _LOGGER.warning(
                        "[QBIT] remux pass: hash=%s file=%s SUCCEEDED -> %s",
                        torrent_hash, file_name, dest_path,
                    )
                else:
                    _LOGGER.warning(
                        "[QBIT] remux pass: hash=%s file=%s FAILED — will retry next pass",
                        torrent_hash, file_name,
                    )
                    all_succeeded = False

            if all_succeeded:
                await _add_tags(session, base, torrent_hash, TAG_REMUXED)
                _LOGGER.warning("[QBIT] remux pass: hash=%s all files remuxed, tagged %r", torrent_hash, TAG_REMUXED)
                store.torrents.pop(torrent_hash, None)
                changed = True
            else:
                _LOGGER.warning(
                    "[QBIT] remux pass: hash=%s had at least one failure — leaving untagged, will retry next pass",
                    torrent_hash,
                )
        except Exception:
            _LOGGER.exception(
                "[QBIT] remux pass: unexpected error processing hash=%s — moving on to next torrent",
                torrent_hash,
            )
            continue
        finally:
            remuxing_hashes.discard(torrent_hash)
            if conn is not None:
                await remux.close_connection(conn, ssh_host)

    if changed:
        await store.async_save()


async def _run_bluray_copy_pass(hass, entry, session, base, store) -> None:
    """Raw Blu-ray disc torrents (awaiting_bluray_copy) skip renaming and
    remuxing entirely — the whole folder is left exactly as the torrent
    shipped it and copied wholesale to the Movies location once complete,
    under a folder named after the parsed clean title."""
    pending_copy = {h: rec for h, rec in store.torrents.items() if rec.get("stage") == "awaiting_bluray_copy"}
    if not pending_copy:
        return

    ssh_host = _resolve_ssh_host(entry)
    ssh_username = _resolve_ssh_username(entry)
    if not (ssh_host and ssh_username):
        _LOGGER.warning(
            "[QBIT] bluray copy pass: SSH not fully configured (host=%r user=%r) — "
            "%d torrent(s) waiting, none will be processed until both are set",
            ssh_host, ssh_username, len(pending_copy),
        )
        return

    movie_path = _resolve_movie_path(entry)
    if not movie_path:
        _LOGGER.warning(
            "[QBIT] bluray copy pass: Movies save path isn't configured — %d torrent(s) waiting",
            len(pending_copy),
        )
        return

    nas_username = _resolve_nas_username(entry)
    nas_password = _resolve_nas_password(entry)
    is_windows = _resolve_is_windows(entry)
    sep = "\\" if is_windows else "/"
    copying_hashes = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {}).setdefault("copying", set())

    try:
        async with session.get(
            f"{base}/api/v2/torrents/info",
            params={"filter": "all"},
            timeout=10,
        ) as resp:
            if resp.status != 200:
                _LOGGER.warning("[QBIT] bluray copy pass: torrent list fetch status=%s", resp.status)
                return
            live = await resp.json(content_type=None)
    except Exception:
        _LOGGER.exception("[QBIT] bluray copy pass: torrent list fetch failed")
        return

    if not isinstance(live, list):
        return

    live_by_hash = {str(t.get("hash") or "").lower(): t for t in live}
    ssh_port = _resolve_ssh_port(entry)
    private_key, _public_key = await remux.get_or_create_keypair(hass, entry.entry_id)

    changed = False

    for torrent_hash, rec in pending_copy.items():
        t = live_by_hash.get(torrent_hash)
        if not t:
            _LOGGER.warning(
                "[QBIT] bluray copy pass: hash=%s no longer in qBittorrent, dropping from tracking",
                torrent_hash,
            )
            store.torrents.pop(torrent_hash, None)
            changed = True
            continue

        state = str(t.get("state") or "").lower()
        if state not in _COMPLETE_STATES:
            _LOGGER.debug("[QBIT] bluray copy pass: hash=%s not complete yet (state=%s)", torrent_hash, state)
            continue

        await _resume_if_stopped(hass, entry, session, base, torrent_hash, state)

        tag_set = {tg.strip() for tg in str(t.get("tags") or "").split(",") if tg.strip()}
        if TAG_BLURAY_COPIED in tag_set:
            _LOGGER.warning("[QBIT] bluray copy pass: hash=%s already tagged %s, skipping", torrent_hash, tag_set)
            continue

        index = await _fetch_index(session, base, torrent_hash)
        if not index:
            _LOGGER.warning("[QBIT] bluray copy pass: hash=%s file index fetch failed", torrent_hash)
            continue

        root_folder = _root_folder(index["folders"])
        if not root_folder:
            _LOGGER.warning("[QBIT] bluray copy pass: hash=%s has no root folder to copy — skipping", torrent_hash)
            continue

        save_path = str(t.get("save_path") or "").rstrip("\\/")
        source_dir = f"{save_path}{sep}{root_folder}"
        dest_name = (rec.get("clean_title") or rec.get("rename_name") or root_folder).strip()
        dest_dir = _build_location(movie_path, dest_name, is_windows=is_windows).rstrip(sep)

        _LOGGER.warning(
            "[QBIT] bluray copy pass: starting hash=%s source=%s dest=%s",
            torrent_hash, source_dir, dest_dir,
        )

        # In-memory only — read by the active-torrents endpoint so the card
        # can show "Copying" instead of the torrent's seeding/complete state.
        copying_hashes.add(torrent_hash)
        conn = None
        try:
            conn = await remux.open_connection(ssh_host, ssh_port, ssh_username, private_key)
            if conn is None:
                _LOGGER.warning(
                    "[QBIT] bluray copy pass: hash=%s could not establish SSH connection, will retry next pass",
                    torrent_hash,
                )
                continue

            ok = await remux.copy_bluray_folder(
                conn, source_dir, dest_dir, nas_username, nas_password, is_windows,
            )
            if ok:
                await _add_tags(session, base, torrent_hash, TAG_BLURAY_COPIED)
                _LOGGER.warning(
                    "[QBIT] bluray copy pass: hash=%s copied successfully, tagged %r",
                    torrent_hash, TAG_BLURAY_COPIED,
                )
                store.torrents.pop(torrent_hash, None)
                changed = True
            else:
                _LOGGER.warning(
                    "[QBIT] bluray copy pass: hash=%s copy FAILED — will retry next pass",
                    torrent_hash,
                )
        except Exception:
            _LOGGER.exception(
                "[QBIT] bluray copy pass: unexpected error processing hash=%s — moving on to next torrent",
                torrent_hash,
            )
            continue
        finally:
            copying_hashes.discard(torrent_hash)
            if conn is not None:
                await remux.close_connection(conn, ssh_host)

    if changed:
        await store.async_save()


async def async_setup(
    hass: HomeAssistant,
    config,
) -> bool:
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    from .http import (
        QbitAirdropActiveView,
        QbitAirdropDeleteView,
        QbitAirdropForceStartView,
        QbitAirdropStatsView,
        QbitAirdropSshKeyView,
        QbitAirdropFilesView,
    )

    hass.http.register_view(
        QbitAirdropActiveView(
            hass,
            entry,
        )
    )

    hass.http.register_view(
        QbitAirdropDeleteView(
            hass,
            entry,
        )
    )

    hass.http.register_view(
        QbitAirdropForceStartView(
            hass,
            entry,
        )
    )

    hass.http.register_view(
        QbitAirdropStatsView(
            hass,
            entry,
        )
    )

    hass.http.register_view(
        QbitAirdropSshKeyView(
            hass,
            entry,
        )
    )

    hass.http.register_view(
        QbitAirdropFilesView(
            hass,
            entry,
        )
    )

    session = aiohttp_client.async_get_clientsession(hass)
    poll_lock = asyncio.Lock()

    store = TorrentStore(hass, entry.entry_id)
    await store.async_load()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "store": store,
    }

    # Generate the SSH keypair up front (idempotent — a no-op once one
    # exists) so the public key is available via QbitAirdropSshKeyView as
    # soon as the integration loads, rather than only after the first remux
    # attempt.
    await remux.get_or_create_keypair(hass, entry.entry_id)

    async def add_magnet(call: ServiceCall) -> None:
        data = call.data or {}

        magnet = (
            data.get("magnet")
            or ""
        ).strip()

        if not magnet:
            return

        base, = _resolve_base(entry)

        if not base:
            return

        form = {
            "urls": magnet,
        }

        category = (
            data.get("category")
            or ""
        ).strip()

        # category is intentionally never sent to qBittorrent — it never
        # drove file placement (every move was always an explicit API call),
        # so it's kept only as our own internal classification field.

        download_path_base = _resolve_download_path(entry)
        if download_path_base:
            unique_name = _magnet_display_name(magnet) or _extract_hash(magnet)
            if unique_name:
                # savepath, not downloadPath/useDownloadPath — the latter is
                # only a temporary/incomplete-download override, and
                # qBittorrent automatically moves the completed content out
                # of it into savepath (defaulting to qBittorrent's own
                # global Default Save Path, since we never set it) once the
                # torrent finishes. That move only carries along whatever
                # internal folder structure the torrent itself has — a
                # torrent with no internal wrapping folder loses the unique
                # per-torrent folder entirely at that point, dropping our
                # renamed season folder bare into the default save path
                # root. savepath sets the real, permanent destination up
                # front, so there's no later move to lose the wrapper during.
                form["savepath"] = _build_location(
                    download_path_base, unique_name, is_windows=_resolve_is_windows(entry),
                )

        async with session.post(
            f"{base}/api/v2/torrents/add",
            data=form,
            timeout=20,
        ) as resp:
            body = await resp.text()

            _LOGGER.warning(
                "[QBIT] add_magnet status=%s body=%s",
                resp.status,
                body[:200],
            )

            status_ok = resp.status == 200

        if not status_ok:
            return

        torrent_hash = ""
        try:
            payload = json.loads(body)
            added = payload.get("added_torrent_ids") or []
            if added:
                torrent_hash = str(added[0]).strip().lower()
        except (ValueError, AttributeError):
            pass

        magnet_hash = _extract_hash(magnet)

        if torrent_hash and magnet_hash and torrent_hash != magnet_hash:
            _LOGGER.warning(
                "[QBIT] hash mismatch added_torrent_ids=%s magnet_extracted=%s",
                torrent_hash, magnet_hash,
            )

        if not torrent_hash:
            torrent_hash = magnet_hash

        if not torrent_hash:
            return

        _LOGGER.debug(
            "[QBIT] add_magnet queued hash=%s",
            torrent_hash,
        )

        store.torrents[torrent_hash] = {
            "category": category,
            "rename_name": (data.get("rename_name") or "").strip(),
            "clean_title": (data.get("clean_title") or "").strip(),
            "token_type": (data.get("token_type") or "").strip(),
            "season": (data.get("season") or "").strip(),
            "stage": "pending",
            "added_at": dt_util.utcnow(),
            "last_checked_at": None,
        }
        await store.async_save()

    async def flush_orphaned(call: ServiceCall) -> None:
        if not store.torrents:
            return

        base, = _resolve_base(entry)
        if not base:
            return

        try:
            async with session.get(
                f"{base}/api/v2/torrents/info",
                params={"filter": "all"},
                timeout=10,
            ) as resp:
                if resp.status != 200:
                    return
                live = await resp.json(content_type=None)
        except Exception:
            _LOGGER.exception("[QBIT] flush_orphaned request error")
            return

        live_hashes = (
            {str(t.get("hash") or "").lower() for t in live}
            if isinstance(live, list) else set()
        )

        changed = False
        for torrent_hash in list(store.torrents):
            if torrent_hash not in live_hashes:
                store.torrents.pop(torrent_hash, None)
                changed = True
                _LOGGER.debug("[QBIT] flush_orphaned removed hash=%s", torrent_hash)

        if changed:
            await store.async_save()

    async def run_cleanup(call: ServiceCall) -> None:
        base, = _resolve_base(entry)
        if not base:
            return
        temp_ha_path = _resolve_temp_ha_path(entry)
        await _cleanup_temp_folders(hass, session, base, temp_ha_path)

    async def _poll_queue(now) -> None:
        if poll_lock.locked():
            _LOGGER.debug(
                "[QBIT] poll tick skipped — previous pass still running",
            )
            return

        async with poll_lock:
            await _run_poll_pass(now)

    async def _run_poll_pass(now) -> None:
        base, = _resolve_base(entry)
        if not base:
            return

        pending = {h: rec for h, rec in store.torrents.items() if rec.get("stage") == "pending"}
        changed = False

        for torrent_hash, meta in pending.items():
            if not _is_due(meta, now):
                continue

            meta["last_checked_at"] = now
            changed = True

            index = await _fetch_index(session, base, torrent_hash)
            if index is None:
                continue

            try:
                done, next_stage = await _process_queue_item(
                    session, base, torrent_hash, meta, index,
                )
            except Exception:
                _LOGGER.exception(
                    "[QBIT] queue processing failed hash=%s",
                    torrent_hash,
                )
                continue

            if done:
                if next_stage:
                    meta["stage"] = next_stage
                    _LOGGER.warning(
                        "[QBIT] rename/setLocation complete hash=%s category=%r — now %s",
                        torrent_hash, meta.get("category"), next_stage,
                    )
                else:
                    _LOGGER.warning(
                        "[QBIT] hash=%s done, no remux needed (unrecognized token type) — dropped from tracking",
                        torrent_hash,
                    )
                    store.torrents.pop(torrent_hash, None)
            else:
                _LOGGER.warning(
                    "[QBIT] queue retry hash=%s — one or more steps failed, retrying next tick",
                    torrent_hash,
                )

        if changed:
            await store.async_save()

        await _run_remux_pass(hass, entry, session, base, store)
        await _run_bluray_copy_pass(hass, entry, session, base, store)

    unsub = async_track_time_interval(hass, _poll_queue, _POLL_INTERVAL)
    hass.data[DOMAIN][entry.entry_id]["unsub_poll"] = unsub

    hass.services.async_register(
        DOMAIN,
        "add_magnet",
        add_magnet,
    )

    hass.services.async_register(
        DOMAIN,
        "flush_orphaned",
        flush_orphaned,
    )

    hass.services.async_register(
        DOMAIN,
        "run_cleanup",
        run_cleanup,
    )

    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    hass.services.async_remove(
        DOMAIN,
        "add_magnet",
    )

    hass.services.async_remove(
        DOMAIN,
        "flush_orphaned",
    )

    hass.services.async_remove(
        DOMAIN,
        "run_cleanup",
    )

    store = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if store is not None:
        unsub = store.get("unsub_poll")
        if unsub is not None:
            unsub()

    return True
