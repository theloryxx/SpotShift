"""Transfer engine, dry-run preview, full library sync, duplicate cleaner, skipped reports, and GDPR parser."""

from __future__ import annotations

import csv
import io
import json
import re
import threading
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from app.spotify import (
    API_BASE_URL,
    USER_DATA_DIR,
    MediaItem,
    PlaylistSummary,
    SkippedItem,
    SpotifyAPIError,
    SpotifyClient,
    Translator,
    download_cover_jpeg_b64,
    is_library_uri,
    is_spotify_image_url,
    is_transferable_uri,
)

LogFn = Callable[[str], None]
ProgressFn = Callable[[int, int], None]

OEMBED_URL = "https://open.spotify.com/oembed"
_PLAYLIST_ID_RE = re.compile(r"\A[A-Za-z0-9]{10,40}\Z")
_CANONICAL_PLAYLIST_URL_RE = re.compile(r"\Ahttps://open\.spotify\.com/playlist/[A-Za-z0-9]{10,40}\Z")
PLAYLIST_LINK_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?playlist/|spotify:playlist:)([A-Za-z0-9]{10,40})"
)
QUICK_LIST_PATH = USER_DATA_DIR / "quick_transfer_list.json"

_EDITION_SUFFIX_RE = re.compile(
    r"""
    (?:\s*[-–—]\s*|\s*[\(\[]\s*)
    (?:
        (?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?
        | remastered\s+version
        | album\s+version
        | single\s+version
        | explicit(?:\s+version)?
        | clean(?:\s+version)?
        | deluxe(?:\s+edition|\s+version)?
        | bonus\s+track(?:\s+version)?
    )
    \s*[\)\]]?
    """,
    re.IGNORECASE | re.VERBOSE,
)
_NON_ALNUM_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")


# ---- Zero-Developer-Mode Helpers & GDPR JSON Parser ----


@dataclass
class QuickPlaylistEntry:
    playlist_id: str
    title: str
    web_url: str
    done: bool = False
    thumbnail_url: str = ""

    @property
    def app_uri(self) -> str:
        return f"spotify:playlist:{self.playlist_id}"


def extract_playlist_links(text: str) -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    for match in PLAYLIST_LINK_RE.finditer(text or ""):
        pl_id = match.group(1)
        if pl_id not in seen:
            seen.add(pl_id)
            found.append((pl_id, f"https://open.spotify.com/playlist/{pl_id}"))
    return found


def fetch_playlist_oembed(web_url: str, timeout: int = 8) -> Dict[str, str]:
    if not _CANONICAL_PLAYLIST_URL_RE.match(web_url or ""):
        return {"title": "", "thumbnail_url": ""}
    url = f"{OEMBED_URL}?{urllib.parse.urlencode({'url': web_url})}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "SpotShift/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(256 * 1024).decode("utf-8"))
            if isinstance(data, dict):
                thumb = str(data.get("thumbnail_url") or "").strip()
                return {
                    "title": str(data.get("title") or "").strip(),
                    "thumbnail_url": thumb if is_spotify_image_url(thumb) else "",
                }
    except Exception:
        pass
    return {"title": "", "thumbnail_url": ""}


def load_quick_list(path: Path = QUICK_LIST_PATH) -> List[QuickPlaylistEntry]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries: List[QuickPlaylistEntry] = []
        for item in (raw if isinstance(raw, list) else []):
            if not isinstance(item, dict):
                continue
            pid = str(item.get("playlist_id") or "").strip()
            if not _PLAYLIST_ID_RE.match(pid):
                continue
            thumb = str(item.get("thumbnail_url") or "").strip()
            entries.append(
                QuickPlaylistEntry(
                    playlist_id=pid,
                    title=str(item.get("title") or pid),
                    web_url=f"https://open.spotify.com/playlist/{pid}",
                    done=bool(item.get("done", False)),
                    thumbnail_url=thumb if is_spotify_image_url(thumb) else "",
                )
            )
        return entries
    except Exception:
        return []


def save_quick_list(entries: List[QuickPlaylistEntry], path: Path = QUICK_LIST_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(e) for e in entries], indent=2, ensure_ascii=False), encoding="utf-8")


def _uri_to_web_url(uri: str) -> str:
    parts = uri.split(":")
    if len(parts) == 3 and parts[0] == "spotify":
        return f"https://open.spotify.com/{parts[1]}/{parts[2]}"
    return uri


def _format_item_label(item: MediaItem) -> str:
    artists = ", ".join(item.artists)
    title = item.name or item.uri
    return f"{artists} — {title}" if artists else title


def parse_any_spotify_json(path: Path) -> Dict[str, Any]:
    return parse_spotify_json_object(json.loads(path.read_text(encoding="utf-8")))


def _norm_simple_lib_list(raw_list: Any, expected_prefix: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for entry in raw_list if isinstance(raw_list, list) else []:
        if isinstance(entry, str) and entry.startswith(expected_prefix):
            out.append({"uri": entry, "name": "", "artists": [], "added_at": ""})
        elif isinstance(entry, dict):
            uri = entry.get("uri")
            if isinstance(uri, str) and uri.startswith(expected_prefix):
                artists = entry.get("artists")
                if isinstance(artists, str):
                    alist = [artists] if artists else []
                elif isinstance(artists, list):
                    alist = [str(a) for a in artists if a]
                else:
                    art = str(entry.get("artist") or entry.get("publisher") or "").strip()
                    alist = [art] if art else []
                name = str(entry.get("track") or entry.get("name") or entry.get("album") or "").strip()
                out.append({"uri": uri, "name": name, "artists": alist, "added_at": str(entry.get("added_at") or "")})
    return out


def parse_spotify_json_object(data: Any) -> Dict[str, Any]:
    """Normalize app backup JSON, Spotify GDPR Playlist1.json, or YourLibrary.json."""
    if not isinstance(data, dict):
        raise ValueError("JSON root must be an object.")

    # Spotify official GDPR YourLibrary.json
    if "tracks" in data and "playlists" not in data and isinstance(data["tracks"], list):
        return {
            "format": "spotify_library_gdpr",
            "playlists": [],
            "liked_songs": _norm_simple_lib_list(data.get("tracks"), "spotify:track:"),
            "followed_artists": _norm_simple_lib_list(data.get("artists"), "spotify:artist:"),
            "saved_albums": _norm_simple_lib_list(data.get("albums"), "spotify:album:"),
            "saved_shows": _norm_simple_lib_list(data.get("shows"), "spotify:show:"),
        }

    if not any(k in data for k in ("playlists", "liked_songs", "followed_artists", "saved_albums", "saved_shows")):
        raise ValueError("Unsupported JSON format (expected 'playlists', 'liked_songs', or 'YourLibrary.json').")

    detected_format = "app_backup"
    normalized_playlists: List[Dict[str, Any]] = []

    for pl in data.get("playlists") or []:
        if not isinstance(pl, dict):
            continue
        norm_items: List[Dict[str, Any]] = []
        for entry in pl.get("items") or pl.get("tracks") or []:
            if isinstance(entry, str) and is_transferable_uri(entry):
                norm_items.append({"uri": entry, "name": "", "artists": [], "added_at": ""})
            elif isinstance(entry, dict):
                if is_transferable_uri(entry.get("uri")):
                    artists = entry.get("artists")
                    artist_list = [artists] if isinstance(artists, str) and artists else (list(artists) if isinstance(artists, list) else [])
                    norm_items.append(
                        {
                            "uri": entry["uri"],
                            "name": str(entry.get("name") or ""),
                            "artists": [str(a) for a in artist_list if a],
                            "added_at": str(entry.get("added_at") or ""),
                        }
                    )
                else:
                    track_obj, ep_obj = entry.get("track"), entry.get("episode")
                    if isinstance(track_obj, dict) and is_transferable_uri(track_obj.get("trackUri")):
                        detected_format = "spotify_playlists_gdpr"
                        artist = str(track_obj.get("artistName") or "").strip()
                        norm_items.append(
                            {
                                "uri": track_obj["trackUri"],
                                "name": str(track_obj.get("trackName") or ""),
                                "artists": [artist] if artist else [],
                                "added_at": str(entry.get("addedDate") or ""),
                            }
                        )
                    elif isinstance(ep_obj, dict) and is_transferable_uri(ep_obj.get("episodeUri")):
                        detected_format = "spotify_playlists_gdpr"
                        show = str(ep_obj.get("showName") or "").strip()
                        norm_items.append(
                            {
                                "uri": ep_obj["episodeUri"],
                                "name": str(ep_obj.get("episodeName") or ""),
                                "artists": [show] if show else [],
                                "added_at": str(entry.get("addedDate") or ""),
                            }
                        )

        normalized_playlists.append(
            {
                "name": str(pl.get("name") or "Imported Playlist"),
                "description": str(pl.get("description") or ""),
                "public": bool(pl.get("public", False)),
                "items": norm_items,
            }
        )

    return {
        "format": detected_format,
        "playlists": normalized_playlists,
        "liked_songs": _norm_simple_lib_list(data.get("liked_songs"), "spotify:track:"),
        "followed_artists": _norm_simple_lib_list(data.get("followed_artists"), "spotify:artist:"),
        "saved_albums": _norm_simple_lib_list(data.get("saved_albums"), "spotify:album:"),
        "saved_shows": _norm_simple_lib_list(data.get("saved_shows"), "spotify:show:"),
    }


def _safe_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection (=, +, -, @, leading tab/CR) in CSV cells."""
    text = str(value or "")
    stripped = text.lstrip(" \t")
    if (stripped and stripped[0] in ("=", "+", "-", "@")) or text.startswith(("\t", "\r")):
        return "'" + text
    return text


def parsed_to_csv_string(parsed: Dict[str, Any]) -> Tuple[str, int]:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Section", "Name", "Artists", "Spotify URL", "Spotify URI"])
    rows = 0
    for pl in parsed.get("playlists") or []:
        pl_name = _safe_csv_cell(pl.get("name") or "")
        for item in pl.get("items") or []:
            uri = item.get("uri") or ""
            writer.writerow(
                [
                    pl_name,
                    _safe_csv_cell(item.get("name") or ""),
                    _safe_csv_cell(", ".join(item.get("artists") or [])),
                    _safe_csv_cell(_uri_to_web_url(uri)),
                    _safe_csv_cell(uri),
                ]
            )
            rows += 1
    for key, label in (
        ("liked_songs", "Liked Songs"),
        ("followed_artists", "Followed Artists"),
        ("saved_albums", "Saved Albums"),
        ("saved_shows", "Saved Podcasts"),
    ):
        for item in parsed.get(key) or []:
            uri = item.get("uri") or ""
            writer.writerow(
                [
                    label,
                    _safe_csv_cell(item.get("name") or ""),
                    _safe_csv_cell(", ".join(item.get("artists") or [])),
                    _safe_csv_cell(_uri_to_web_url(uri)),
                    _safe_csv_cell(uri),
                ]
            )
            rows += 1
    return buf.getvalue(), rows


def parsed_to_txt_string(parsed: Dict[str, Any]) -> Tuple[str, int]:
    lines: List[str] = []
    count = 0
    for pl in parsed.get("playlists") or []:
        lines.append(f"=== {pl.get('name') or 'Playlist'} ({len(pl.get('items') or [])}) ===")
        for item in pl.get("items") or []:
            uri = item.get("uri") or ""
            artists = ", ".join(item.get("artists") or [])
            title = item.get("name") or uri
            lines.append(f"  {f'{artists} - {title}' if artists else title} | {_uri_to_web_url(uri)}")
            count += 1
        lines.append("")
    for key, label in (
        ("liked_songs", "Liked Songs"),
        ("followed_artists", "Followed Artists"),
        ("saved_albums", "Saved Albums"),
        ("saved_shows", "Saved Podcasts"),
    ):
        entries = parsed.get(key) or []
        if entries:
            lines.append(f"=== {label} ({len(entries)}) ===")
            for item in entries:
                uri = item.get("uri") or ""
                artists = ", ".join(item.get("artists") or [])
                title = item.get("name") or uri
                lines.append(f"  {f'{artists} - {title}' if artists else title} | {_uri_to_web_url(uri)}")
                count += 1
            lines.append("")
    return "\n".join(lines), count


def skipped_items_to_csv(skipped: List[SkippedItem]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Playlist", "Track", "Artists", "Reason", "URI"])
    for s in skipped:
        writer.writerow(
            [
                _safe_csv_cell(s.playlist_name),
                _safe_csv_cell(s.track_name),
                _safe_csv_cell(", ".join(s.artists)),
                _safe_csv_cell(s.reason),
                _safe_csv_cell(s.uri),
            ]
        )
    return buf.getvalue()


def skipped_items_to_txt(skipped: List[SkippedItem]) -> str:
    lines = [f"SpotShift — Skipped / Unavailable Tracks Report ({len(skipped)})", ""]
    by_pl: Dict[str, List[SkippedItem]] = {}
    for s in skipped:
        by_pl.setdefault(s.playlist_name or "Unknown", []).append(s)
    for pl_name, entries in by_pl.items():
        lines.append(f"=== {pl_name} ({len(entries)}) ===")
        for s in entries:
            artists = ", ".join(s.artists)
            label = f"{artists} - {s.track_name}" if artists else s.track_name
            lines.append(f"  - {label}  [{s.reason}] {s.uri}".rstrip())
        lines.append("")
    return "\n".join(lines)


# ---- Smart Transfer, Deduplication, Preview & Cleaner ----


@dataclass
class TransferOptions:
    include_liked_songs: bool = False
    include_followed_artists: bool = False
    include_saved_albums: bool = False
    include_saved_shows: bool = False
    transfer_covers: bool = True
    merge_existing: bool = True
    deduplicate_by_title: bool = True
    preserve_visibility: bool = True


@dataclass
class TransferStats:
    playlists_transferred: int = 0
    playlists_merged: int = 0
    playlists_up_to_date: int = 0
    tracks_added: int = 0
    duplicates_skipped: int = 0
    covers_transferred: int = 0
    liked_added: int = 0
    liked_skipped: int = 0
    artists_added: int = 0
    albums_added: int = 0
    shows_added: int = 0
    local_skipped: int = 0
    skipped_items: List[SkippedItem] = field(default_factory=list)
    errors: int = 0
    cancelled: bool = False


def format_api_error(exc: Exception, tr: Translator) -> str:
    if isinstance(exc, SpotifyAPIError) and exc.status_code == 403:
        return f"{tr.t('err_403_allowlist')} ({exc.message})"
    return str(exc)


def _normalize_name(name: str) -> str:
    return _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFKC", name or "").strip()).casefold()


def normalize_track_title(title: str) -> str:
    text = unicodedata.normalize("NFKC", title or "").strip()
    if not text:
        return ""
    stripped = _EDITION_SUFFIX_RE.sub("", text).strip()
    candidate = _NON_ALNUM_RE.sub(" ", stripped if stripped else text)
    return _WHITESPACE_RE.sub(" ", candidate).strip().casefold()


def normalize_artist(artists: List[str]) -> str:
    if not artists:
        return ""
    primary = _NON_ALNUM_RE.sub(" ", unicodedata.normalize("NFKC", artists[0] or "").strip())
    return _WHITESPACE_RE.sub(" ", primary).strip().casefold()


class TrackFingerprintSet:
    """Tracks existing songs by Spotify URI and by normalized title (+ primary artist)."""

    def __init__(self, match_by_title: bool = True) -> None:
        self.match_by_title = match_by_title
        self._uris: Set[str] = set()
        self._title_artist: Set[Tuple[str, str]] = set()
        self._titles_all: Set[str] = set()
        self._titles_no_artist: Set[str] = set()

    def add(self, item: MediaItem) -> None:
        if item.uri:
            self._uris.add(item.uri)
        if not self.match_by_title:
            return
        title = normalize_track_title(item.name)
        if not title:
            return
        artist = normalize_artist(item.artists)
        self._titles_all.add(title)
        if artist:
            self._title_artist.add((title, artist))
        else:
            self._titles_no_artist.add(title)

    def match_reason(self, item: MediaItem) -> Optional[str]:
        if item.uri and item.uri in self._uris:
            return "same_uri"
        if not self.match_by_title:
            return None
        title = normalize_track_title(item.name)
        if not title:
            return None
        artist = normalize_artist(item.artists)
        if artist:
            if (title, artist) in self._title_artist or title in self._titles_no_artist:
                return "same_title"
            return None
        return "same_title" if title in self._titles_all else None

    def contains(self, item: MediaItem) -> bool:
        return self.match_reason(item) is not None

    def partition(self, items: List[MediaItem]) -> Tuple[List[MediaItem], List[Tuple[MediaItem, str]]]:
        new_items: List[MediaItem] = []
        dupes: List[Tuple[MediaItem, str]] = []
        for item in items:
            if not is_transferable_uri(item.uri):
                continue
            reason = self.match_reason(item)
            if reason is not None:
                dupes.append((item, reason))
                continue
            self.add(item)
            new_items.append(item)
        return new_items, dupes

    def filter_new(self, items: List[MediaItem]) -> Tuple[List[MediaItem], int]:
        new_items, dupes = self.partition(items)
        return new_items, len(dupes)


def _load_target_owned_playlists(
    target: SpotifyClient, tr: Translator, log: LogFn, stats: Optional[TransferStats] = None
) -> Dict[str, str]:
    owned: Dict[str, str] = {}
    log(tr.t("checking_existing"))
    try:
        for pl in target.get_playlists():
            if pl.is_owned_by_user:
                owned.setdefault(_normalize_name(pl.name), pl.id)
    except SpotifyAPIError as exc:
        if stats:
            stats.errors += 1
        log(format_api_error(exc, tr))
    return owned


def _transfer_cover_if_applicable(
    target: SpotifyClient,
    new_playlist_id: str,
    playlist_name: str,
    cover_url: str,
    has_custom_cover: bool,
    tr: Translator,
    log: LogFn,
    stats: TransferStats,
) -> None:
    if not has_custom_cover or not cover_url:
        return
    extra_origin = target.api_base if target.api_base != API_BASE_URL else None
    b64 = download_cover_jpeg_b64(cover_url, extra_origin=extra_origin)
    if not b64:
        return
    try:
        target.upload_playlist_cover(new_playlist_id, b64)
        stats.covers_transferred += 1
        log(tr.t("cover_uploaded", name=playlist_name))
    except SpotifyAPIError as exc:
        log(tr.t("cover_upload_failed", name=playlist_name, error=exc.message))


def _sync_playlist_to_target(
    target: SpotifyClient,
    name: str,
    description: str,
    is_public: bool,
    source_items: List[MediaItem],
    options: TransferOptions,
    owned_by_name: Dict[str, str],
    fp_cache: Dict[str, TrackFingerprintSet],
    tr: Translator,
    log: LogFn,
    cancel_event: Optional[threading.Event],
    stats: TransferStats,
    cover_url: str = "",
    has_custom_cover: bool = False,
) -> None:
    norm_name = _normalize_name(name)
    existing_id = owned_by_name.get(norm_name) if options.merge_existing else None

    if existing_id:
        log(tr.t("merging_existing", name=name))
        if existing_id not in fp_cache:
            fp = TrackFingerprintSet(match_by_title=options.deduplicate_by_title)
            try:
                existing_items, _ = target.get_playlist_items_detailed(existing_id, name)
                for ex_item in existing_items:
                    fp.add(ex_item)
            except SpotifyAPIError as exc:
                stats.errors += 1
                log(tr.t("playlist_read_failed", name=name, error=format_api_error(exc, tr)))
                return
            fp_cache[existing_id] = fp
        else:
            fp = fp_cache[existing_id]

        new_items, dup_count = fp.filter_new(source_items)
        stats.duplicates_skipped += dup_count
        if not new_items:
            stats.playlists_up_to_date += 1
            log(tr.t("playlist_up_to_date", name=name, duplicates=dup_count))
            return
        if dup_count > 0:
            log(tr.t("skipped_duplicates", count=dup_count, name=name))

        try:
            added = target.add_items_to_playlist(
                existing_id,
                [i.uri for i in new_items],
                on_batch_done=lambda done, total, n=name: log(tr.t("adding_tracks_progress", done=done, total=total, name=n)),
                cancel_event=cancel_event,
            )
            stats.playlists_merged += 1
            stats.tracks_added += added
            log(tr.t("playlist_merged_done", name=name, count=added, duplicates=dup_count))
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(f"{name}: {format_api_error(exc, tr)}")
        return

    fp = TrackFingerprintSet(match_by_title=options.deduplicate_by_title)
    unique_items, dup_count = fp.filter_new(source_items)
    stats.duplicates_skipped += dup_count
    if dup_count > 0:
        log(tr.t("skipped_duplicates", count=dup_count, name=name))

    uris = [i.uri for i in unique_items]
    log(tr.t("creating_playlist", name=name, count=len(uris)))
    try:
        new_id = target.create_playlist(name=name, description=description, public=is_public)["id"]
        added = target.add_items_to_playlist(
            new_id,
            uris,
            on_batch_done=lambda done, total, n=name: log(tr.t("adding_tracks_progress", done=done, total=total, name=n)),
            cancel_event=cancel_event,
        )
        if options.transfer_covers and has_custom_cover and cover_url:
            _transfer_cover_if_applicable(target, new_id, name, cover_url, has_custom_cover, tr, log, stats)
        stats.playlists_transferred += 1
        stats.tracks_added += added
        owned_by_name[norm_name] = new_id
        fp_cache[new_id] = fp
        log(tr.t("playlist_done", name=name, count=added))
    except SpotifyAPIError as exc:
        stats.errors += 1
        log(f"{name}: {format_api_error(exc, tr)}")


def _import_liked_items(
    target: SpotifyClient,
    items_newest_first: List[MediaItem],
    deduplicate_by_title: bool,
    tr: Translator,
    log: LogFn,
    cancel_event: Optional[threading.Event],
    stats: TransferStats,
) -> None:
    valid = [i for i in items_newest_first if is_transferable_uri(i.uri)]
    if not valid:
        return

    fp = TrackFingerprintSet(match_by_title=deduplicate_by_title)
    if deduplicate_by_title:
        try:
            for existing in target.get_liked_songs():
                fp.add(existing)
        except SpotifyAPIError:
            pass

    candidates, dup_from_fp = fp.filter_new(list(reversed(valid)))
    to_save_items: List[MediaItem] = []
    extra_skipped = 0
    if candidates:
        cand_uris = [c.uri for c in candidates]
        try:
            already_map = target.check_library_contains(cand_uris)
        except SpotifyAPIError:
            already_map = {}
        for item in candidates:
            if already_map.get(item.uri, False):
                extra_skipped += 1
            else:
                to_save_items.append(item)

    total_skipped = dup_from_fp + extra_skipped
    stats.liked_skipped += total_skipped
    if total_skipped > 0:
        log(tr.t("liked_already_saved", count=total_skipped))
    if not to_save_items:
        log(tr.t("liked_done", count=0))
        return

    log(tr.t("importing_liked", count=len(to_save_items)))

    def on_liked_step(done: int, total: int) -> None:
        # Throttle log spam during 1-by-1 ordered fallback (log every 10 tracks or on completion)
        if done == total or done % 10 == 0 or total <= 20:
            log(tr.t("liked_progress", done=done, total=total))

    saved = target.save_liked_tracks_ordered(
        to_save_items,
        on_batch_done=on_liked_step,
        cancel_event=cancel_event,
    )
    stats.liked_added += saved
    log(tr.t("liked_done", count=saved))


def _import_library_section(
    target: SpotifyClient,
    items: List[MediaItem],
    section_label: str,
    tr: Translator,
    log: LogFn,
    cancel_event: Optional[threading.Event],
) -> int:
    seen: Set[str] = set()
    unique_uris: List[str] = []
    for it in items:
        if is_library_uri(it.uri) and it.uri not in seen:
            seen.add(it.uri)
            unique_uris.append(it.uri)
    if not unique_uris:
        return 0

    try:
        already = target.check_library_contains(unique_uris)
    except SpotifyAPIError:
        already = {}
    to_save = [u for u in unique_uris if not already.get(u, False)]
    if not to_save:
        log(tr.t("library_section_up_to_date", section=section_label, total=len(unique_uris)))
        return 0

    saved = target.save_to_library(to_save, cancel_event=cancel_event)
    log(tr.t("library_section_done", section=section_label, count=saved, skipped=len(unique_uris) - len(to_save)))
    return saved


# ---- Feature 3: Dry-Run / Diff Preview ----


def preview_transfer(
    source: SpotifyClient,
    target: SpotifyClient,
    playlists: List[PlaylistSummary],
    options: TransferOptions,
    tr: Translator,
    log: LogFn,
    progress: Optional[ProgressFn] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Analyze what WILL happen without modifying anything on the target account."""
    extra_steps = sum(
        bool(x)
        for x in (
            options.include_liked_songs,
            options.include_followed_artists,
            options.include_saved_albums,
            options.include_saved_shows,
        )
    )
    total_units = max(len(playlists) + extra_steps, 1)
    completed = 0

    def bump() -> None:
        nonlocal completed
        completed += 1
        if progress:
            progress(completed, total_units)

    log(tr.t("preview_started"))
    if progress:
        progress(0, total_units)

    owned_by_name = _load_target_owned_playlists(target, tr, log) if (options.merge_existing and playlists) else {}
    fp_cache: Dict[str, TrackFingerprintSet] = {}
    simulated_created: Dict[str, TrackFingerprintSet] = {}
    all_skipped: List[SkippedItem] = []

    plan_playlists: List[Dict[str, Any]] = []
    totals = {"create": 0, "merge": 0, "up_to_date": 0, "tracks_to_add": 0, "duplicates": 0, "local_skipped": 0, "covers": 0}

    for pl in playlists:
        if cancel_event and cancel_event.is_set():
            break
        try:
            src_items, skipped = source.get_playlist_items_detailed(pl.id, pl.name)
        except SpotifyAPIError as exc:
            plan_playlists.append(
                {
                    "id": pl.id,
                    "name": pl.name,
                    "action": "error",
                    "source_total": pl.total_items,
                    "to_add": 0,
                    "duplicates": 0,
                    "local_skipped": 0,
                    "has_custom_cover": False,
                    "sample_new": [],
                    "sample_duplicates": [],
                    "error": format_api_error(exc, tr),
                }
            )
            bump()
            continue

        all_skipped.extend(skipped)
        norm_name = _normalize_name(pl.name)
        existing_id = owned_by_name.get(norm_name) if options.merge_existing else None

        if existing_id:
            if existing_id not in fp_cache:
                fp = TrackFingerprintSet(match_by_title=options.deduplicate_by_title)
                try:
                    ex_items, _ = target.get_playlist_items_detailed(existing_id, pl.name)
                    for item in ex_items:
                        fp.add(item)
                except SpotifyAPIError:
                    pass
                fp_cache[existing_id] = fp
            fp = fp_cache[existing_id]
            new_items, dupes = fp.partition(src_items)
            action = "merge" if new_items else "up_to_date"
            totals[action] += 1
        elif options.merge_existing and norm_name in simulated_created:
            fp = simulated_created[norm_name]
            new_items, dupes = fp.partition(src_items)
            action = "merge" if new_items else "up_to_date"
            totals[action] += 1
        else:
            fp = TrackFingerprintSet(match_by_title=options.deduplicate_by_title)
            new_items, dupes = fp.partition(src_items)
            simulated_created[norm_name] = fp
            action = "create"
            totals["create"] += 1
            if options.transfer_covers and pl.has_custom_cover:
                totals["covers"] += 1

        totals["tracks_to_add"] += len(new_items)
        totals["duplicates"] += len(dupes)
        totals["local_skipped"] += len(skipped)

        plan_playlists.append(
            {
                "id": pl.id,
                "name": pl.name,
                "action": action,
                "source_total": len(src_items) + len(skipped),
                "to_add": len(new_items),
                "duplicates": len(dupes),
                "local_skipped": len(skipped),
                "has_custom_cover": bool(options.transfer_covers and pl.has_custom_cover and action == "create"),
                "sample_new": [_format_item_label(i) for i in new_items[:8]],
                "sample_duplicates": [_format_item_label(i) for i, _ in dupes[:8]],
                "error": "",
            }
        )
        bump()

    lib_counts = {"liked_songs": 0, "followed_artists": 0, "saved_albums": 0, "saved_shows": 0}
    if options.include_liked_songs and not (cancel_event and cancel_event.is_set()):
        try:
            lib_counts["liked_songs"] = len(source.get_liked_songs())
        except SpotifyAPIError:
            pass
        bump()
    if options.include_followed_artists and not (cancel_event and cancel_event.is_set()):
        try:
            lib_counts["followed_artists"] = len(source.get_followed_artists())
        except SpotifyAPIError:
            pass
        bump()
    if options.include_saved_albums and not (cancel_event and cancel_event.is_set()):
        try:
            lib_counts["saved_albums"] = len(source.get_saved_albums())
        except SpotifyAPIError:
            pass
        bump()
    if options.include_saved_shows and not (cancel_event and cancel_event.is_set()):
        try:
            lib_counts["saved_shows"] = len(source.get_saved_shows())
        except SpotifyAPIError:
            pass
        bump()

    log(tr.t("preview_done", create=totals["create"], merge=totals["merge"], tracks=totals["tracks_to_add"], duplicates=totals["duplicates"]))
    return {
        "playlists": plan_playlists,
        "library": lib_counts,
        "totals": totals,
        "skipped_items": [asdict(s) for s in all_skipped],
    }


# ---- Main Direct Transfer ----


def transfer_direct(
    source: SpotifyClient,
    target: SpotifyClient,
    playlists: List[PlaylistSummary],
    options: TransferOptions,
    tr: Translator,
    log: LogFn,
    progress: Optional[ProgressFn] = None,
    cancel_event: Optional[threading.Event] = None,
) -> TransferStats:
    stats = TransferStats()
    extra_steps = sum(
        bool(x)
        for x in (
            options.include_liked_songs,
            options.include_followed_artists,
            options.include_saved_albums,
            options.include_saved_shows,
        )
    )
    total_units = max(len(playlists) + extra_steps, 1)
    completed = 0

    def bump() -> None:
        nonlocal completed
        completed += 1
        if progress:
            progress(completed, total_units)

    log(tr.t("transfer_started"))
    if progress:
        progress(0, total_units)

    owned_by_name = _load_target_owned_playlists(target, tr, log, stats) if (options.merge_existing and playlists) else {}
    fp_cache: Dict[str, TrackFingerprintSet] = {}

    for pl in playlists:
        if cancel_event and cancel_event.is_set():
            stats.cancelled = True
            log(tr.t("transfer_cancelled"))
            return stats

        log(tr.t("reading_playlist", name=pl.name))
        try:
            items, skipped = source.get_playlist_items_detailed(pl.id, pl.name)
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(tr.t("playlist_read_failed", name=pl.name, error=format_api_error(exc, tr)))
            bump()
            continue

        if skipped:
            stats.local_skipped += len(skipped)
            stats.skipped_items.extend(skipped)
            log(tr.t("skipped_local_tracks", count=len(skipped), name=pl.name))

        if cancel_event and cancel_event.is_set():
            stats.cancelled = True
            log(tr.t("transfer_cancelled"))
            return stats

        _sync_playlist_to_target(
            target=target,
            name=pl.name,
            description=pl.description,
            is_public=(pl.public if options.preserve_visibility else False),
            source_items=items,
            options=options,
            owned_by_name=owned_by_name,
            fp_cache=fp_cache,
            tr=tr,
            log=log,
            cancel_event=cancel_event,
            stats=stats,
            cover_url=pl.cover_url,
            has_custom_cover=pl.has_custom_cover,
        )
        bump()

    if options.include_liked_songs and not (cancel_event and cancel_event.is_set()):
        log(tr.t("reading_liked"))
        try:
            liked_items = source.get_liked_songs()
            log(tr.t("liked_loaded", count=len(liked_items)))
            _import_liked_items(target, liked_items, options.deduplicate_by_title, tr, log, cancel_event, stats)
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(format_api_error(exc, tr))
        bump()

    if options.include_followed_artists and not (cancel_event and cancel_event.is_set()):
        try:
            artists = source.get_followed_artists()
            stats.artists_added += _import_library_section(target, artists, tr.t("lib_artists_label"), tr, log, cancel_event)
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(format_api_error(exc, tr))
        bump()

    if options.include_saved_albums and not (cancel_event and cancel_event.is_set()):
        try:
            albums = source.get_saved_albums()
            stats.albums_added += _import_library_section(target, albums, tr.t("lib_albums_label"), tr, log, cancel_event)
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(format_api_error(exc, tr))
        bump()

    if options.include_saved_shows and not (cancel_event and cancel_event.is_set()):
        try:
            shows = source.get_saved_shows()
            stats.shows_added += _import_library_section(target, shows, tr.t("lib_shows_label"), tr, log, cancel_event)
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(format_api_error(exc, tr))
        bump()

    log(
        tr.t(
            "transfer_summary",
            playlists=stats.playlists_transferred,
            merged=stats.playlists_merged,
            up_to_date=stats.playlists_up_to_date,
            tracks=stats.tracks_added,
            duplicates=stats.duplicates_skipped,
            liked=stats.liked_added,
            errors=stats.errors,
        )
    )
    return stats


# ---- Feature 4: Duplicate Cleaner inside One Account ----


def scan_playlist_duplicates(
    client: SpotifyClient,
    playlists: List[PlaylistSummary],
    match_by_title: bool = True,
    tr: Optional[Translator] = None,
    log: Optional[LogFn] = None,
) -> List[Dict[str, Any]]:
    """Scan owned playlists for exact URI duplicates and title+artist duplicates."""
    results: List[Dict[str, Any]] = []
    for pl in playlists:
        if not pl.is_owned_by_user:
            continue
        try:
            items, skipped = client.get_playlist_items_detailed(pl.id, pl.name)
        except SpotifyAPIError as exc:
            if log and tr:
                log(tr.t("playlist_read_failed", name=pl.name, error=format_api_error(exc, tr)))
            continue
        fp = TrackFingerprintSet(match_by_title=match_by_title)
        unique_items, dupes = fp.partition(items)
        results.append(
            {
                "playlist_id": pl.id,
                "playlist_name": pl.name,
                "total_items": len(items),
                "unique_count": len(unique_items),
                "duplicate_count": len(dupes),
                "has_local_files": any(s.reason == "local_file" for s in skipped),
                "duplicates": [
                    {
                        "uri": item.uri,
                        "name": item.name,
                        "artists": item.artists,
                        "label": _format_item_label(item),
                        "reason": reason,
                    }
                    for item, reason in dupes
                ],
            }
        )
    return results


def clean_playlist_duplicates(
    client: SpotifyClient,
    playlist_id: str,
    playlist_name: str,
    match_by_title: bool = True,
    tr: Optional[Translator] = None,
    log: Optional[LogFn] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Safely remove duplicate songs from a playlist while preserving original track order."""
    items, skipped = client.get_playlist_items_detailed(playlist_id, playlist_name)
    has_local = any(s.reason == "local_file" for s in skipped)
    fp = TrackFingerprintSet(match_by_title=match_by_title)
    unique_items, dupes = fp.partition(items)

    if not dupes:
        if log and tr:
            log(tr.t("dedup_none_found", name=playlist_name))
        return {"playlist_id": playlist_id, "removed": 0, "remaining": len(unique_items)}

    if not has_local:
        # Safest & exact order-preserving method: replace playlist with deduplicated URIs
        client.replace_playlist_items(playlist_id, [i.uri for i in unique_items], cancel_event=cancel_event)
        removed = len(dupes)
    else:
        # Preserve local files: delete only duplicate URIs that don't clash with kept URIs
        kept_uris = {i.uri for i in unique_items}
        safe_delete_uris = list({item.uri for item, _ in dupes if item.uri not in kept_uris})
        removed = client.remove_playlist_items(playlist_id, safe_delete_uris) if safe_delete_uris else 0

    if log and tr:
        log(tr.t("dedup_cleaned", name=playlist_name, removed=removed, remaining=len(unique_items)))
    return {"playlist_id": playlist_id, "removed": removed, "remaining": len(unique_items)}


# ---- JSON Backup Export & Import ----


def _serialize_item(item: MediaItem) -> Dict[str, Any]:
    return {"uri": item.uri, "name": item.name, "artists": item.artists, "added_at": item.added_at}


def _deserialize_items(raw_items: List[Any], allow_library_uris: bool = False) -> List[MediaItem]:
    check = is_library_uri if allow_library_uris else is_transferable_uri
    items: List[MediaItem] = []
    for raw in raw_items:
        if isinstance(raw, str) and check(raw):
            items.append(MediaItem(uri=raw))
        elif isinstance(raw, dict) and check(raw.get("uri")):
            artists = raw.get("artists")
            artist_list = [artists] if isinstance(artists, str) and artists else (list(artists) if isinstance(artists, list) else [])
            items.append(
                MediaItem(
                    uri=raw["uri"],
                    name=str(raw.get("name") or ""),
                    artists=[str(a) for a in artist_list if a],
                    added_at=str(raw.get("added_at") or ""),
                )
            )
    return items


def build_export_payload(
    source: SpotifyClient,
    playlists: List[PlaylistSummary],
    include_liked: bool,
    tr: Translator,
    log: LogFn,
    progress: Optional[ProgressFn] = None,
    cancel_event: Optional[threading.Event] = None,
    include_artists: bool = False,
    include_albums: bool = False,
    include_shows: bool = False,
) -> Dict[str, Any]:
    total_units = max(
        len(playlists) + sum(bool(x) for x in (include_liked, include_artists, include_albums, include_shows)),
        1,
    )
    completed = 0

    def bump() -> None:
        nonlocal completed
        completed += 1
        if progress:
            progress(completed, total_units)

    if progress:
        progress(0, total_units)

    user = source.get_current_user()
    exported_playlists: List[Dict[str, Any]] = []

    for pl in playlists:
        if cancel_event and cancel_event.is_set():
            log(tr.t("transfer_cancelled"))
            return {}
        log(tr.t("reading_playlist", name=pl.name))
        try:
            items, skipped = source.get_playlist_items_detailed(pl.id, pl.name)
        except SpotifyAPIError as exc:
            log(tr.t("playlist_read_failed", name=pl.name, error=format_api_error(exc, tr)))
            bump()
            continue
        if skipped:
            log(tr.t("skipped_local_tracks", count=len(skipped), name=pl.name))
        exported_playlists.append(
            {"name": pl.name, "description": pl.description, "public": pl.public, "items": [_serialize_item(i) for i in items]}
        )
        bump()

    liked_data: List[Dict[str, Any]] = []
    artists_data: List[Dict[str, Any]] = []
    albums_data: List[Dict[str, Any]] = []
    shows_data: List[Dict[str, Any]] = []

    if include_liked and not (cancel_event and cancel_event.is_set()):
        log(tr.t("reading_liked"))
        liked_items = source.get_liked_songs()
        log(tr.t("liked_loaded", count=len(liked_items)))
        liked_data = [_serialize_item(i) for i in liked_items]
        bump()

    if include_artists and not (cancel_event and cancel_event.is_set()):
        artists_data = [_serialize_item(i) for i in source.get_followed_artists()]
        bump()
    if include_albums and not (cancel_event and cancel_event.is_set()):
        albums_data = [_serialize_item(i) for i in source.get_saved_albums()]
        bump()
    if include_shows and not (cancel_event and cancel_event.is_set()):
        shows_data = [_serialize_item(i) for i in source.get_saved_shows()]
        bump()

    return {
        "schema_version": 2,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source_user": {"id": user.get("id", ""), "display_name": user.get("display_name") or user.get("id", "")},
        "playlists": exported_playlists,
        "liked_songs": liked_data,
        "followed_artists": artists_data,
        "saved_albums": albums_data,
        "saved_shows": shows_data,
    }


def import_from_data(
    target: SpotifyClient,
    raw_data: Any,
    options: TransferOptions,
    tr: Translator,
    log: LogFn,
    progress: Optional[ProgressFn] = None,
    cancel_event: Optional[threading.Event] = None,
) -> TransferStats:
    stats = TransferStats()
    try:
        data = parse_spotify_json_object(raw_data)
    except Exception as exc:
        stats.errors += 1
        log(tr.t("import_invalid_file", error=str(exc)))
        return stats

    raw_playlists = data.get("playlists") or []
    raw_liked = data.get("liked_songs") or []
    raw_artists = data.get("followed_artists") or []
    raw_albums = data.get("saved_albums") or []
    raw_shows = data.get("saved_shows") or []

    do_liked = bool(raw_liked) and options.include_liked_songs
    do_artists = bool(raw_artists) and options.include_followed_artists
    do_albums = bool(raw_albums) and options.include_saved_albums
    do_shows = bool(raw_shows) and options.include_saved_shows

    total_units = max(len(raw_playlists) + sum(bool(x) for x in (do_liked, do_artists, do_albums, do_shows)), 1)
    completed = 0

    def bump() -> None:
        nonlocal completed
        completed += 1
        if progress:
            progress(completed, total_units)

    if progress:
        progress(0, total_units)

    owned_by_name = _load_target_owned_playlists(target, tr, log, stats) if (options.merge_existing and raw_playlists) else {}
    fp_cache: Dict[str, TrackFingerprintSet] = {}

    for entry in raw_playlists:
        if cancel_event and cancel_event.is_set():
            stats.cancelled = True
            log(tr.t("transfer_cancelled"))
            return stats
        if not isinstance(entry, dict):
            continue
        _sync_playlist_to_target(
            target=target,
            name=str(entry.get("name") or "Imported Playlist"),
            description=str(entry.get("description") or ""),
            is_public=(bool(entry.get("public", False)) if options.preserve_visibility else False),
            source_items=_deserialize_items(entry.get("items") or entry.get("tracks") or []),
            options=options,
            owned_by_name=owned_by_name,
            fp_cache=fp_cache,
            tr=tr,
            log=log,
            cancel_event=cancel_event,
            stats=stats,
        )
        bump()

    if do_liked and not (cancel_event and cancel_event.is_set()):
        try:
            _import_liked_items(target, _deserialize_items(raw_liked), options.deduplicate_by_title, tr, log, cancel_event, stats)
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(format_api_error(exc, tr))
        bump()

    if do_artists and not (cancel_event and cancel_event.is_set()):
        try:
            stats.artists_added += _import_library_section(
                target, _deserialize_items(raw_artists, allow_library_uris=True), tr.t("lib_artists_label"), tr, log, cancel_event
            )
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(format_api_error(exc, tr))
        bump()

    if do_albums and not (cancel_event and cancel_event.is_set()):
        try:
            stats.albums_added += _import_library_section(
                target, _deserialize_items(raw_albums, allow_library_uris=True), tr.t("lib_albums_label"), tr, log, cancel_event
            )
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(format_api_error(exc, tr))
        bump()

    if do_shows and not (cancel_event and cancel_event.is_set()):
        try:
            stats.shows_added += _import_library_section(
                target, _deserialize_items(raw_shows, allow_library_uris=True), tr.t("lib_shows_label"), tr, log, cancel_event
            )
        except SpotifyAPIError as exc:
            stats.errors += 1
            log(format_api_error(exc, tr))
        bump()

    log(
        tr.t(
            "transfer_summary",
            playlists=stats.playlists_transferred,
            merged=stats.playlists_merged,
            up_to_date=stats.playlists_up_to_date,
            tracks=stats.tracks_added,
            duplicates=stats.duplicates_skipped,
            liked=stats.liked_added,
            errors=stats.errors,
        )
    )
    return stats
