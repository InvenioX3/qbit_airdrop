from __future__ import annotations

import logging
import re
import unicodedata

_LOGGER = logging.getLogger(__name__)

_BASE_URL = "https://api.opensubtitles.com/api/v1"
_USER_AGENT = "qbit_airdrop v1.0.0"
_TIMEOUT = 15

# Identifies this integration itself as the API "consumer" — fixed, never
# exposed to or entered by the end user, doesn't expire. Distinct from the
# per-user login token below, which is obtained from the end user's own
# OpenSubtitles account credentials (entered in the options panel) and is
# only valid for 24 hours.
_API_KEY = "XspMdbf1G5ac39ksCcWRWQhECYc94fxR"

_HEADERS_BASE = {"Api-Key": _API_KEY, "User-Agent": _USER_AGENT}

# The daily download quota (20/day free, up to 1000/day VIP) belongs to the
# end user's own account, not this app's API key — each user of this
# integration burns their own allotment independently. 429 is the
# conventional HTTP status for "quota/rate limit exceeded," but this hasn't
# been confirmed against a real exhausted-quota response yet — worth
# checking the logged status/body here against what actually comes back.


class QuotaExceededError(Exception):
    """Raised when OpenSubtitles reports the account's quota is exhausted."""

# Built against OpenSubtitles.com's documented v1 REST API. Endpoint paths,
# field names, and the exact response shape haven't been exercised against
# a live account in this session — treat this module as needing a real
# end-to-end test before relying on it, the same way the mkvmerge -J field
# names needed one live run to confirm. Logged at warning level throughout
# specifically so a real test run's request/response shape is visible
# without needing debug logging enabled.


async def login(session, username: str, password: str) -> str | None:
    """Returns a bearer token on success, None on failure."""
    headers = {**_HEADERS_BASE, "Content-Type": "application/json"}
    try:
        async with session.post(
            f"{_BASE_URL}/login",
            json={"username": username, "password": password},
            headers=headers,
            timeout=_TIMEOUT,
        ) as resp:
            body_text = await resp.text()
            if resp.status != 200:
                _LOGGER.warning(
                    "[QBIT] opensubtitles: login failed status=%s body=%s",
                    resp.status, body_text[:300],
                )
                return None
            data = await resp.json(content_type=None)
            token = data.get("token")
            if not token:
                _LOGGER.warning("[QBIT] opensubtitles: login response had no token body=%s", body_text[:300])
                return None
            _LOGGER.warning("[QBIT] opensubtitles: login succeeded username=%s", username)
            return token
    except Exception:
        _LOGGER.exception("[QBIT] opensubtitles: login request error")
        return None


_ARTICLES = {"the", "a", "an"}


def _title_tokens(text: str | None) -> list[str]:
    """Word tokens for title comparison, normalized so purely cosmetic
    differences between a clean title and a release name don't read as a
    mismatch: accents ("Pokémon"), possessives ("Marvel's" / "Marvels" /
    "Marvel.s"), "&" vs "and", leading/inner articles, and dotted acronyms
    ("S.H.I.E.L.D." / "SHIELD"). Matching is still whole-word — "lantern"
    never equals "lanterns" — which is deliberate: that exactness is what
    rejects a different show whose episode title merely contains the word."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = text.replace("&", " and ").replace("'", "").replace("’", "")
    raw = re.sub(r"[^a-z0-9]+", " ", text).split()

    tokens: list[str] = []
    i = 0
    while i < len(raw):
        if len(raw[i]) == 1 and raw[i].isalpha():
            j = i
            while j < len(raw) and len(raw[j]) == 1 and raw[j].isalpha():
                j += 1
            run = raw[i:j]
            if len(run) >= 2:
                tokens.append("".join(run))
            elif run[0] == "s" and tokens:
                tokens[-1] += "s"
            else:
                tokens.append(run[0])
            i = j
        else:
            tokens.append(raw[i])
            i += 1
    return [t for t in tokens if t not in _ARTICLES]


def _titles_plausibly_match(query: str, candidate: str | None) -> bool:
    """Confirmed live (2026-08-30): OpenSubtitles' year/season/episode_number
    params do filter correctly, but the free-text query does not — sorting
    by download_count can return a top "match" for the right year with a
    completely unrelated title (a popular anime subtitle surfaced for a
    "The Mongoose" search that shares only the year). This is the gate that
    catches that: the returned result's own title has to actually resemble
    what was searched for before it's trusted."""
    q = _title_tokens(query)
    c = _title_tokens(candidate)
    if not q or not c:
        return False
    qs, cs = " ".join(q), " ".join(c)
    if f" {qs} " in f" {cs} " or f" {cs} " in f" {qs} ":
        return True
    # Same words joined differently ("Spider-Man" vs "SpiderMan"); length
    # floor keeps short titles from matching inside unrelated longer words.
    q_compact = qs.replace(" ", "")
    if len(q_compact) >= 6 and q_compact in cs.replace(" ", ""):
        return True
    q_set = set(q)
    return len(q_set & set(c)) / len(q_set) >= 0.6


async def search(
    session,
    token: str,
    *,
    query: str,
    language: str,
    year: int | None = None,
    season_number: int | None = None,
    episode_number: int | None = None,
) -> dict | None:
    """Searches by title (plus year for movies, or show+season/episode for
    TV) and the target subtitle language, sorted by download count. Returns
    the highest-download-count result whose own reported title plausibly
    matches the query (see _titles_plausibly_match), including "files"
    needed for request_download — or None if nothing matched well enough.

    year/season_number/episode_number are real filters (confirmed live —
    every result for a given year search actually carries that year), but
    the free-text query is NOT — OpenSubtitles will return an unrelated top
    result sorted purely by popularity if the query itself doesn't
    meaningfully narrow things down, so the query has to be validated
    against each candidate's own metadata after the fact rather than
    trusted as a filter."""
    params = {
        "query": query,
        "languages": language,
        "order_by": "download_count",
        "order_direction": "desc",
    }
    if year is not None:
        params["year"] = str(year)
    if season_number is not None:
        params["season_number"] = str(season_number)
    if episode_number is not None:
        params["episode_number"] = str(episode_number)

    headers = {**_HEADERS_BASE, "Authorization": f"Bearer {token}"}

    _LOGGER.warning("[QBIT] opensubtitles: search params=%s", params)

    try:
        async with session.get(
            f"{_BASE_URL}/subtitles", params=params, headers=headers, timeout=_TIMEOUT,
        ) as resp:
            body_text = await resp.text()
            if resp.status == 429:
                _LOGGER.warning(
                    "[QBIT] opensubtitles: quota/rate limit hit (429) during search body=%s",
                    body_text[:300],
                )
                raise QuotaExceededError()
            if resp.status != 200:
                _LOGGER.warning(
                    "[QBIT] opensubtitles: search failed status=%s params=%s body=%s",
                    resp.status, params, body_text[:300],
                )
                return None
            data = await resp.json(content_type=None)
    except QuotaExceededError:
        raise
    except Exception:
        _LOGGER.exception("[QBIT] opensubtitles: search request error params=%s", params)
        return None

    results = data.get("data") or []
    _LOGGER.warning("[QBIT] opensubtitles: search returned %d result(s) params=%s", len(results), params)
    if not results:
        return None

    for candidate in results:
        attrs = candidate.get("attributes") or {}
        feature = attrs.get("feature_details") or {}
        candidate_title = feature.get("title") or feature.get("parent_title") or feature.get("movie_name") or ""
        title_ok = (
            _titles_plausibly_match(query, candidate_title)
            or _titles_plausibly_match(query, feature.get("parent_title"))
        )
        if not title_ok:
            _LOGGER.warning(
                "[QBIT] opensubtitles: rejected candidate — query=%r does not match candidate_title=%r (subtitle_id=%s)",
                query, candidate_title, attrs.get("subtitle_id"),
            )
            continue

        # feature_details is OpenSubtitles' own catalog LINK for this
        # subtitle, and confirmed live (2026-09-06) that link can itself be
        # wrong: a Spanish-language episode ("La coleccionista" S01E04, "The
        # Lantern") was mis-associated with a "Lanterns" S01E04 parent
        # feature, passing the title_ok check above even though the actual
        # subtitle has nothing to do with that show (its own upload_date
        # even predates the real episode's air date). The release/file name
        # is the uploaded file's own identity, independent of that catalog
        # link, so it has to plausibly reference the query too.
        files_list = attrs.get("files") or []
        file_name_text = files_list[0].get("file_name") if files_list else ""
        release_ok = (
            _titles_plausibly_match(query, attrs.get("release"))
            or _titles_plausibly_match(query, file_name_text)
        )
        if not release_ok:
            _LOGGER.warning(
                "[QBIT] opensubtitles: rejected candidate — query=%r matched the catalog title but not the "
                "actual release/file name (release=%r file_name=%r) — likely mislinked on OpenSubtitles' own "
                "side, subtitle_id=%s",
                query, attrs.get("release"), file_name_text, attrs.get("subtitle_id"),
            )
            continue

        _LOGGER.warning(
            "[QBIT] opensubtitles: matched query=%r against candidate_title=%r attributes=%s",
            query, candidate_title, attrs,
        )
        return attrs

    _LOGGER.warning(
        "[QBIT] opensubtitles: none of %d result(s) had a title matching query=%r — treating as not found",
        len(results), query,
    )
    return None


async def request_download(session, token: str, file_id: int) -> str | None:
    """Consumes one unit of the account's download quota; returns the
    signed, time-limited direct download URL, or None on failure."""
    headers = {**_HEADERS_BASE, "Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    try:
        async with session.post(
            f"{_BASE_URL}/download",
            json={"file_id": file_id},
            headers=headers,
            timeout=_TIMEOUT,
        ) as resp:
            body_text = await resp.text()
            if resp.status == 429:
                _LOGGER.warning(
                    "[QBIT] opensubtitles: quota exceeded (429) requesting download file_id=%s body=%s",
                    file_id, body_text[:300],
                )
                raise QuotaExceededError()
            if resp.status != 200:
                _LOGGER.warning(
                    "[QBIT] opensubtitles: download request failed status=%s file_id=%s body=%s",
                    resp.status, file_id, body_text[:300],
                )
                return None
            data = await resp.json(content_type=None)
            link = data.get("link")
            remaining = data.get("remaining")
            _LOGGER.warning(
                "[QBIT] opensubtitles: download link obtained file_id=%s remaining_quota=%s link=%s",
                file_id, remaining, link,
            )
            return link
    except QuotaExceededError:
        raise
    except Exception:
        _LOGGER.exception("[QBIT] opensubtitles: download request error file_id=%s", file_id)
        return None
