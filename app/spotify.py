"""Config, localization (EN/RU/UK), OAuth 2.0 PKCE, and 2026 Spotify Web API client."""

from __future__ import annotations

import base64
import hashlib
import html
import http.client
import json
import locale
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# Support both normal Python execution and frozen PyInstaller single-file .exe bundles
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    APP_DIR = Path(getattr(sys, "_MEIPASS")) / "app"
    ROOT_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent
    ROOT_DIR = APP_DIR.parent

def get_user_data_dir() -> Path:
    """Store user config, checklists, and app profile outside the repo/install folder."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        data_dir = Path(base) / "SpotShift" if base else Path.home() / ".spotshift"
    elif sys.platform == "darwin":
        data_dir = Path.home() / "Library" / "Application Support" / "SpotShift"
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        data_dir = Path(xdg) / "spotshift" if xdg else Path.home() / ".local" / "share" / "spotshift"
    data_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(data_dir, 0o700)
        except OSError:
            pass
    return data_dir


USER_DATA_DIR = get_user_data_dir()
LOCALES_DIR = APP_DIR / "locales"
CONFIG_PATH = USER_DATA_DIR / "config.json"

DEFAULT_PORT = 8888
SUPPORTED_LANGUAGES: Dict[str, str] = {
    "en": "English",
    "uk": "Українська",
    "ru": "Русский",
}
SUPPORTED_THEMES = ("neon", "auto", "winter", "spring", "summer", "autumn")


def detect_season_theme(month: Optional[int] = None) -> str:
    """Return the scenic theme matching the current calendar month (1..12)."""
    m = int(month) if month is not None else time.localtime().tm_mon
    if m in (12, 1, 2):
        return "winter"
    if m in (3, 4, 5):
        return "spring"
    if m in (6, 7, 8):
        return "summer"
    return "autumn"

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_BASE_URL = "https://api.spotify.com/v1"

SOURCE_SCOPES = (
    "playlist-read-private "
    "playlist-read-collaborative "
    "user-library-read "
    "user-follow-read"
)
TARGET_SCOPES = (
    "playlist-read-private "
    "playlist-modify-public "
    "playlist-modify-private "
    "user-library-read "
    "user-library-modify "
    "user-follow-read "
    "user-follow-modify "
    "ugc-image-upload"
)

MAX_COVER_B64_BYTES = 256 * 1024

LogFn = Callable[[str], None]


# ---- Config & Localization ----


def default_redirect_uri(port: int = DEFAULT_PORT) -> str:
    """Return Spotify-compliant loopback Redirect URI (must use 127.0.0.1, not localhost)."""
    return f"http://127.0.0.1:{port}/callback"


def detect_default_language() -> str:
    try:
        sys_locale = (locale.getlocale()[0] or "").lower()
    except Exception:
        sys_locale = ""
    if sys_locale.startswith(("uk", "ua")):
        return "uk"
    if sys_locale.startswith("ru"):
        return "ru"
    return "en"


def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    defaults: Dict[str, Any] = {
        "client_id": "",
        "language": detect_default_language(),
        "theme": "neon",
        "port": DEFAULT_PORT,
    }
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults.update(data)
        except Exception:
            pass
    if defaults.get("theme") not in SUPPORTED_THEMES:
        defaults["theme"] = "neon"
    try:
        port_val = int(defaults.get("port", DEFAULT_PORT))
        defaults["port"] = port_val if 1 <= port_val <= 65535 else DEFAULT_PORT
    except (TypeError, ValueError):
        defaults["port"] = DEFAULT_PORT
    return defaults


def save_config(data: Dict[str, Any], path: Path = CONFIG_PATH) -> None:
    theme = str(data.get("theme", "neon"))
    if theme not in SUPPORTED_THEMES:
        theme = "neon"
    try:
        port_val = int(data.get("port", DEFAULT_PORT))
        if not (1 <= port_val <= 65535):
            port_val = DEFAULT_PORT
    except (TypeError, ValueError):
        port_val = DEFAULT_PORT
    payload = {
        "client_id": str(data.get("client_id", "")).strip(),
        "language": str(data.get("language", "en")),
        "theme": theme,
        "port": port_val,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


class Translator:
    """Loads UI strings from app/locales/<lang>.json with fallback to English."""

    def __init__(self, lang: str = "en") -> None:
        self._catalogs: Dict[str, Dict[str, str]] = {}
        for code in SUPPORTED_LANGUAGES:
            path = LOCALES_DIR / f"{code}.json"
            self._catalogs[code] = json.loads(path.read_text(encoding="utf-8"))
        self.lang = lang if lang in self._catalogs else "en"

    def set_language(self, lang: str) -> None:
        if lang in self._catalogs:
            self.lang = lang

    def t(self, key: str, **kwargs: object) -> str:
        text = self._catalogs.get(self.lang, {}).get(key)
        if text is None:
            text = self._catalogs["en"].get(key, key)
        if kwargs:
            try:
                return text.format(**kwargs)
            except KeyError:
                return text
        return text


# ---- Spotify Data Models & Helpers ----


class SpotifyAPIError(Exception):
    """Structured error raised when Spotify Web API returns an HTTP error."""

    def __init__(self, status_code: int, message: str, raw_body: str = "") -> None:
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message
        self.raw_body = raw_body


@dataclass
class TokenData:
    access_token: str
    refresh_token: str = ""
    expires_at: float = 0.0
    scope: str = ""

    def is_expired(self, skew_seconds: int = 60) -> bool:
        return self.expires_at > 0 and time.time() >= (self.expires_at - skew_seconds)


@dataclass
class PlaylistSummary:
    id: str
    name: str
    description: str
    public: bool
    collaborative: bool
    owner_id: str
    owner_name: str
    total_items: int
    is_owned_by_user: bool = False
    cover_url: str = ""
    has_custom_cover: bool = False


@dataclass
class MediaItem:
    uri: str
    name: str = ""
    artists: List[str] = field(default_factory=list)
    added_at: str = ""


@dataclass
class SkippedItem:
    playlist_name: str
    track_name: str
    artists: List[str] = field(default_factory=list)
    uri: str = ""
    reason: str = "local_or_unavailable"


def generate_pkce_pair() -> Tuple[str, str]:
    """Generate (code_verifier, code_challenge) pair for OAuth 2.0 PKCE (S256)."""
    code_verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


def sanitize_description(description: Optional[str]) -> str:
    """Spotify rejects newlines or >300 chars in playlist descriptions."""
    if not description:
        return ""
    cleaned = " ".join(html.unescape(description).replace("\r", " ").replace("\n", " ").split())
    return cleaned[:300]


_TRANSFERABLE_URI_RE = re.compile(r"\Aspotify:(?:track|episode):[A-Za-z0-9_-]{1,64}\Z")
_LIBRARY_URI_RE = re.compile(r"\Aspotify:(?:track|episode|album|show|artist):[A-Za-z0-9_-]{1,64}\Z")
_SPOTIFY_IMG_HOST_SUFFIXES = (".scdn.co", ".spotifycdn.com")
_SPOTIFY_IMG_EXACT_HOSTS = ("scdn.co", "spotifycdn.com")


def is_transferable_uri(uri: Optional[str]) -> bool:
    """Only Spotify tracks and podcast episodes can be added to playlists via Web API."""
    return isinstance(uri, str) and bool(_TRANSFERABLE_URI_RE.match(uri))


def is_library_uri(uri: Optional[str]) -> bool:
    """URIs supported by unified PUT /v1/me/library (tracks, albums, shows, episodes, artists)."""
    return isinstance(uri, str) and bool(_LIBRARY_URI_RE.match(uri))


def is_spotify_image_url(url: Optional[str], extra_origin: Optional[str] = None) -> bool:
    """Validate that an image URL points to an official Spotify CDN (prevents SSRF)."""
    if not isinstance(url, str) or not url or any(ord(c) < 32 or c.isspace() for c in url):
        return False
    parsed = urllib.parse.urlparse(url)
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and parsed.port is None:
        if host in _SPOTIFY_IMG_EXACT_HOSTS or host.endswith(_SPOTIFY_IMG_HOST_SUFFIXES):
            return True
    if extra_origin:
        extra = urllib.parse.urlparse(extra_origin)
        if parsed.scheme == extra.scheme and parsed.netloc == extra.netloc:
            return True
    return False


def build_authorize_url(
    client_id: str,
    scopes: str,
    code_challenge: str,
    state: str,
    redirect_uri: str,
) -> str:
    params = {
        "client_id": client_id.strip(),
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
        "scope": scopes,
        "state": state,
        "show_dialog": "true",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def render_callback_html(title: str, body: str, ok: bool) -> bytes:
    accent = "#22F270" if ok else "#F05262"
    safe_title = html.escape(title)
    safe_body = html.escape(body)
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{safe_title}</title>
  <style>
    body {{
      font-family: "Segoe UI Variable Text", -apple-system, BlinkMacSystemFont, sans-serif;
      background: radial-gradient(600px circle at 50% 0%, rgba(34,242,112,0.2), #040806 65%);
      color: #f3fff7;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      margin: 0;
    }}
    .card {{
      background: rgba(12, 22, 16, 0.92);
      border: 1px solid rgba(45, 255, 132, 0.28);
      border-top: 3px solid {accent};
      border-radius: 20px;
      padding: 36px 40px;
      max-width: 460px;
      text-align: center;
      box-shadow: 0 24px 60px rgba(0, 0, 0, 0.65);
    }}
    h1 {{ font-size: 22px; margin: 0 0 12px; color: {accent}; }}
    p {{ font-size: 15px; line-height: 1.55; color: #b5cbbd; margin: 0; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{safe_title}</h1>
    <p>{safe_body}</p>
  </div>
</body>
</html>"""
    return page.encode("utf-8")


def _extract_error_message(raw_body: str) -> str:
    if not raw_body:
        return ""
    try:
        parsed = json.loads(raw_body)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                return str(err.get("message", ""))
            if isinstance(err, str):
                desc = parsed.get("error_description")
                return f"{err}: {desc}" if desc else err
    except Exception:
        pass
    return raw_body[:200]


def _post_form(url: str, form_data: Dict[str, str], timeout: int = 30) -> Dict[str, Any]:
    encoded = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise SpotifyAPIError(exc.code, _extract_error_message(raw) or str(exc.reason), raw) from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise SpotifyAPIError(0, f"Network error: {exc}") from exc


def exchange_code_for_token(
    client_id: str,
    code: str,
    code_verifier: str,
    redirect_uri: str,
) -> TokenData:
    data = _post_form(
        TOKEN_URL,
        {
            "client_id": client_id.strip(),
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
    )
    return TokenData(
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token", ""),
        expires_at=time.time() + int(data.get("expires_in", 3600)),
        scope=data.get("scope", ""),
    )


class _OriginCheckedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects that escape an allowlisted URL predicate."""

    def __init__(self, validator: Callable[[str], bool]) -> None:
        super().__init__()
        self._validator = validator

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not self._validator(newurl):
            raise urllib.error.URLError("Blocked cross-origin redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_cover_jpeg_b64(
    image_url: str,
    timeout: int = 15,
    extra_origin: Optional[str] = None,
) -> Optional[str]:
    """Download a verified Spotify playlist cover URL and return Base64 JPEG if valid and <= 256 KB."""
    if not is_spotify_image_url(image_url, extra_origin=extra_origin):
        return None
    try:
        opener = urllib.request.build_opener(
            _OriginCheckedRedirectHandler(lambda u: is_spotify_image_url(u, extra_origin=extra_origin))
        )
        req = urllib.request.Request(image_url, headers={"User-Agent": "SpotShift/2.0"})
        with opener.open(req, timeout=timeout) as resp:
            data = resp.read(MAX_COVER_B64_BYTES + 1)
        # Verify JPEG header (FF D8) and encoded payload limit (<= 256 KB for Spotify API)
        if len(data) < 4 or data[:2] != b"\xff\xd8":
            return None
        b64_str = base64.b64encode(data).decode("ascii")
        if len(b64_str.encode("ascii")) > MAX_COVER_B64_BYTES:
            return None
        return b64_str
    except Exception:
        return None


# ---- Spotify Web API Client (2026 Endpoints) ----


class SpotifyClient:
    """Minimal, resilient Spotify Web API client using 2026 endpoints."""

    def __init__(
        self,
        client_id: str,
        token: TokenData,
        api_base: str = API_BASE_URL,
        log_fn: Optional[LogFn] = None,
        rate_limit_msg_fn: Optional[Callable[[int], str]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.client_id = client_id.strip()
        self.token = token
        self.api_base = api_base.rstrip("/")
        self._api_origin = urllib.parse.urlparse(self.api_base)
        self._opener = urllib.request.build_opener(
            _OriginCheckedRedirectHandler(self._is_trusted_api_url)
        )
        self.log_fn = log_fn
        self.rate_limit_msg_fn = rate_limit_msg_fn
        self._sleep = sleep_fn
        self._user_cache: Optional[Dict[str, Any]] = None

    def _is_trusted_api_url(self, url: str) -> bool:
        """Ensure Bearer tokens are never sent outside the configured Spotify API origin."""
        if not url or any(ord(c) < 32 or c.isspace() for c in url):
            return False
        parsed = urllib.parse.urlparse(url)
        if parsed.username or parsed.password:
            return False
        return (
            parsed.scheme == self._api_origin.scheme
            and parsed.netloc == self._api_origin.netloc
        )

    def refresh_access_token(self) -> None:
        if not self.token.refresh_token:
            raise SpotifyAPIError(401, "Access token expired and no refresh token available.")
        data = _post_form(
            TOKEN_URL,
            {
                "client_id": self.client_id,
                "grant_type": "refresh_token",
                "refresh_token": self.token.refresh_token,
            },
        )
        self.token.access_token = data["access_token"]
        if data.get("refresh_token"):
            self.token.refresh_token = data["refresh_token"]
        self.token.expires_at = time.time() + int(data.get("expires_in", 3600))

    def request(
        self,
        method: str,
        path_or_url: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        raw_body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        max_retries: int = 5,
    ) -> Any:
        if self.token.is_expired() and self.token.refresh_token:
            self.refresh_access_token()

        url = path_or_url if path_or_url.startswith(("http://", "https://")) else f"{self.api_base}/{path_or_url.lstrip('/')}"
        if not self._is_trusted_api_url(url):
            raise SpotifyAPIError(0, "Blocked API request to untrusted origin.")
        if params:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urllib.parse.urlencode(params)}"

        if raw_body is not None:
            body_bytes: Optional[bytes] = raw_body
            ctype = content_type or "application/octet-stream"
        elif json_body is not None:
            body_bytes = json.dumps(json_body).encode("utf-8")
            ctype = "application/json"
        else:
            body_bytes = None
            ctype = None

        refreshed_once = False
        for attempt in range(max_retries + 1):
            headers = {
                "Authorization": f"Bearer {self.token.access_token}",
                "Accept": "application/json",
            }
            if body_bytes is not None and ctype:
                headers["Content-Type"] = ctype

            req = urllib.request.Request(url, data=body_bytes, method=method, headers=headers)
            try:
                with self._opener.open(req, timeout=30) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                if exc.code == 401 and not refreshed_once and self.token.refresh_token:
                    refreshed_once = True
                    self.refresh_access_token()
                    continue
                if exc.code == 429 and attempt < max_retries:
                    retry_raw = exc.headers.get("Retry-After", "2") if exc.headers else "2"
                    try:
                        wait_s = max(1, int(float(retry_raw)) + 1)
                    except ValueError:
                        wait_s = 3
                    if self.log_fn:
                        msg = self.rate_limit_msg_fn(wait_s) if self.rate_limit_msg_fn else f"HTTP 429: waiting {wait_s}s..."
                        self.log_fn(msg)
                    self._sleep(wait_s)
                    continue
                if exc.code in (500, 502, 503, 504) and attempt < max_retries:
                    self._sleep(min(2 ** attempt, 8))
                    continue
                raise SpotifyAPIError(exc.code, _extract_error_message(raw) or str(exc.reason), raw) from exc
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                if attempt < max_retries:
                    self._sleep(min(2 ** attempt, 8))
                    continue
                raise SpotifyAPIError(0, f"Network error: {exc}") from exc

        raise SpotifyAPIError(0, "Max retries exceeded")

    # ---- Profile ----

    def get_current_user(self, force_refresh: bool = False) -> Dict[str, Any]:
        if self._user_cache is None or force_refresh:
            self._user_cache = self.request("GET", "/me")
        return self._user_cache

    # ---- Playlists & Covers ----

    def get_playlists(self) -> List[PlaylistSummary]:
        my_id = self.get_current_user().get("id", "")
        playlists: List[PlaylistSummary] = []
        next_url: Optional[str] = f"{self.api_base}/me/playlists?limit=50"

        while next_url:
            page = self.request("GET", next_url)
            for item in page.get("items") or []:
                if not item:
                    continue
                owner = item.get("owner") or {}
                owner_id = owner.get("id", "")
                count_obj = item.get("items") or item.get("tracks") or {}
                total_items = int(count_obj.get("total", 0)) if isinstance(count_obj, dict) else 0
                images = item.get("images") or []
                cover_url = str(images[0].get("url") or "") if images and isinstance(images[0], dict) else ""
                has_custom_cover = bool(cover_url) and not cover_url.startswith("https://mosaic.scdn.co/")
                playlists.append(
                    PlaylistSummary(
                        id=item["id"],
                        name=item.get("name") or "Untitled Playlist",
                        description=item.get("description") or "",
                        public=bool(item.get("public", False)),
                        collaborative=bool(item.get("collaborative", False)),
                        owner_id=owner_id,
                        owner_name=owner.get("display_name") or owner_id,
                        total_items=total_items,
                        is_owned_by_user=(owner_id == my_id),
                        cover_url=cover_url,
                        has_custom_cover=has_custom_cover,
                    )
                )
            next_url = page.get("next")

        return playlists

    def get_playlist_items_detailed(
        self, playlist_id: str, playlist_name: str = ""
    ) -> Tuple[List[MediaItem], List[SkippedItem]]:
        """Return (transferable_items, skipped_items_details)."""
        items: List[MediaItem] = []
        skipped: List[SkippedItem] = []
        next_url: Optional[str] = (
            f"{self.api_base}/playlists/{urllib.parse.quote(playlist_id)}/items"
            "?limit=100&additional_types=track,episode"
        )

        while next_url:
            page = self.request("GET", next_url)
            for entry in page.get("items") or []:
                if not entry:
                    skipped.append(SkippedItem(playlist_name, "(Unavailable track)", [], "", "unavailable"))
                    continue
                media = entry.get("item") or entry.get("track")
                if entry.get("is_local"):
                    name = (media.get("name") if isinstance(media, dict) else "") or "(Local file)"
                    artists = [a.get("name", "") for a in (media.get("artists") or []) if a.get("name")] if isinstance(media, dict) else []
                    uri = str(media.get("uri") or "") if isinstance(media, dict) else ""
                    skipped.append(SkippedItem(playlist_name, name, artists, uri, "local_file"))
                    continue
                if not isinstance(media, dict) or not is_transferable_uri(media.get("uri")):
                    name = (media.get("name") if isinstance(media, dict) else "") or "(Unavailable track)"
                    artists = [a.get("name", "") for a in (media.get("artists") or []) if a.get("name")] if isinstance(media, dict) else []
                    uri = str(media.get("uri") or "") if isinstance(media, dict) else ""
                    skipped.append(SkippedItem(playlist_name, name, artists, uri, "unavailable"))
                    continue
                artists = [a.get("name", "") for a in (media.get("artists") or []) if a.get("name")]
                items.append(
                    MediaItem(
                        uri=media["uri"],
                        name=media.get("name") or "",
                        artists=artists,
                        added_at=entry.get("added_at") or "",
                    )
                )
            next_url = page.get("next")

        return items, skipped

    def get_playlist_items(self, playlist_id: str) -> Tuple[List[MediaItem], int]:
        items, skipped = self.get_playlist_items_detailed(playlist_id)
        return items, len(skipped)

    def create_playlist(self, name: str, description: str = "", public: bool = False) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/me/playlists",
            json_body={
                "name": name.strip() or "Transferred Playlist",
                "description": sanitize_description(description),
                "public": bool(public),
            },
        )

    def upload_playlist_cover(self, playlist_id: str, jpeg_b64: str) -> None:
        """Upload custom Base64 JPEG cover via PUT /v1/playlists/{id}/images."""
        self.request(
            "PUT",
            f"/playlists/{urllib.parse.quote(playlist_id)}/images",
            raw_body=jpeg_b64.encode("ascii"),
            content_type="image/jpeg",
        )

    def add_items_to_playlist(
        self,
        playlist_id: str,
        uris: List[str],
        on_batch_done: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> int:
        valid = [u for u in uris if is_transferable_uri(u)]
        total = len(valid)
        added = 0
        endpoint = f"/playlists/{urllib.parse.quote(playlist_id)}/items"

        for i in range(0, total, 100):
            if cancel_event and cancel_event.is_set():
                break
            batch = valid[i : i + 100]
            self.request("POST", endpoint, json_body={"uris": batch})
            added += len(batch)
            if on_batch_done:
                on_batch_done(added, total)
        return added

    def replace_playlist_items(
        self,
        playlist_id: str,
        uris: List[str],
        cancel_event: Optional[threading.Event] = None,
    ) -> int:
        """Replace entire playlist contents in original order (PUT first 100 + POST rest)."""
        valid = [u for u in uris if is_transferable_uri(u)]
        endpoint = f"/playlists/{urllib.parse.quote(playlist_id)}/items"
        first = valid[:100]
        self.request("PUT", endpoint, json_body={"uris": first})
        if len(valid) > 100:
            self.add_items_to_playlist(playlist_id, valid[100:], cancel_event=cancel_event)
        return len(valid)

    def remove_playlist_items(self, playlist_id: str, uris: List[str]) -> int:
        """Remove items by URI via DELETE /v1/playlists/{id}/items (batches of 100)."""
        valid = [u for u in uris if is_transferable_uri(u)]
        endpoint = f"/playlists/{urllib.parse.quote(playlist_id)}/items"
        removed = 0
        for i in range(0, len(valid), 100):
            batch = valid[i : i + 100]
            self.request("DELETE", endpoint, json_body={"items": [{"uri": u} for u in batch]})
            removed += len(batch)
        return removed

    # ---- Full Library (Liked Songs, Followed Artists, Saved Albums, Saved Podcasts) ----

    def get_liked_songs(self) -> List[MediaItem]:
        items: List[MediaItem] = []
        next_url: Optional[str] = f"{self.api_base}/me/tracks?limit=50"
        while next_url:
            page = self.request("GET", next_url)
            for entry in page.get("items") or []:
                if not entry:
                    continue
                track = entry.get("track") or entry.get("item")
                if not isinstance(track, dict) or not is_transferable_uri(track.get("uri")):
                    continue
                artists = [a.get("name", "") for a in (track.get("artists") or []) if a.get("name")]
                items.append(MediaItem(track["uri"], track.get("name") or "", artists, entry.get("added_at") or ""))
            next_url = page.get("next")
        return items

    def get_followed_artists(self) -> List[MediaItem]:
        """Read followed artists via GET /v1/me/following?type=artist&limit=50."""
        items: List[MediaItem] = []
        next_url: Optional[str] = f"{self.api_base}/me/following?type=artist&limit=50"
        while next_url:
            page = self.request("GET", next_url)
            artists_obj = page.get("artists") or {}
            for artist in artists_obj.get("items") or []:
                if not isinstance(artist, dict):
                    continue
                uri = artist.get("uri") or (f"spotify:artist:{artist['id']}" if artist.get("id") else "")
                if is_library_uri(uri):
                    items.append(MediaItem(uri=uri, name=artist.get("name") or ""))
            next_url = artists_obj.get("next")
        return items

    def get_saved_albums(self) -> List[MediaItem]:
        """Read saved albums via GET /v1/me/albums?limit=50."""
        items: List[MediaItem] = []
        next_url: Optional[str] = f"{self.api_base}/me/albums?limit=50"
        while next_url:
            page = self.request("GET", next_url)
            for entry in page.get("items") or []:
                album = (entry or {}).get("album")
                if not isinstance(album, dict):
                    continue
                uri = album.get("uri") or (f"spotify:album:{album['id']}" if album.get("id") else "")
                if is_library_uri(uri):
                    artists = [a.get("name", "") for a in (album.get("artists") or []) if a.get("name")]
                    items.append(MediaItem(uri, album.get("name") or "", artists, entry.get("added_at") or ""))
            next_url = page.get("next")
        return items

    def get_saved_shows(self) -> List[MediaItem]:
        """Read saved podcasts (shows) via GET /v1/me/shows?limit=50."""
        items: List[MediaItem] = []
        next_url: Optional[str] = f"{self.api_base}/me/shows?limit=50"
        while next_url:
            page = self.request("GET", next_url)
            for entry in page.get("items") or []:
                show = (entry or {}).get("show")
                if not isinstance(show, dict):
                    continue
                uri = show.get("uri") or (f"spotify:show:{show['id']}" if show.get("id") else "")
                if is_library_uri(uri):
                    pub = show.get("publisher") or ""
                    items.append(MediaItem(uri, show.get("name") or "", [pub] if pub else [], entry.get("added_at") or ""))
            next_url = page.get("next")
        return items

    def check_library_contains(self, uris: List[str]) -> Dict[str, bool]:
        result: Dict[str, bool] = {}
        valid = [u for u in uris if is_library_uri(u)]
        for i in range(0, len(valid), 40):
            batch = valid[i : i + 40]
            flags = self.request("GET", "/me/library/contains", params={"uris": ",".join(batch)})
            if isinstance(flags, list):
                for uri, flag in zip(batch, flags):
                    result[uri] = bool(flag)
        return result

    def save_to_library(
        self,
        uris: List[str],
        on_batch_done: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        batch_size: int = 40,
        per_batch_delay: float = 0.0,
    ) -> int:
        """Save tracks/albums/shows/episodes/artists via unified PUT /v1/me/library (max 40/req)."""
        valid = [u for u in uris if is_library_uri(u)]
        total = len(valid)
        saved = 0
        step = max(1, min(40, int(batch_size)))
        for i in range(0, total, step):
            if cancel_event and cancel_event.is_set():
                break
            batch = valid[i : i + step]
            self.request("PUT", "/me/library", params={"uris": ",".join(batch)})
            saved += len(batch)
            if on_batch_done:
                on_batch_done(saved, total)
            if per_batch_delay > 0 and saved < total:
                self._sleep(per_batch_delay)
        return saved

    def save_liked_tracks_ordered(
        self,
        items_oldest_first: List[MediaItem],
        on_batch_done: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> int:
        """Save Liked Songs preserving exact chronological order.

        1) Tries PUT /v1/me/tracks with `timestamped_ids` (preserves original `added_at` dates!).
        2) If unavailable (HTTP 400/403/404/405), falls back to sequential 1-by-1 PUT /v1/me/library
           so Spotify assigns strictly increasing timestamps instead of scrambling 40-track batches.
        """
        valid = [it for it in items_oldest_first if isinstance(it.uri, str) and it.uri.startswith("spotify:track:")]
        total = len(valid)
        if not total:
            return 0

        # Build timestamped payload (oldest -> newest); synthesize 1-min steps if added_at is missing
        base_epoch = time.time() - (total * 60)
        timestamped: List[Dict[str, str]] = []
        for idx, it in enumerate(valid):
            track_id = it.uri.split(":")[-1]
            ts = it.added_at
            if not ts:
                ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base_epoch + idx * 60))
            timestamped.append({"id": track_id, "added_at": ts})

        saved = 0
        try:
            for i in range(0, total, 50):
                if cancel_event and cancel_event.is_set():
                    break
                batch = timestamped[i : i + 50]
                self.request("PUT", "/me/tracks", json_body={"timestamped_ids": batch})
                saved += len(batch)
                if on_batch_done:
                    on_batch_done(saved, total)
            return saved
        except SpotifyAPIError as exc:
            if exc.status_code not in (400, 403, 404, 405) or saved > 0:
                raise

        # Fallback: 1-by-1 via unified PUT /v1/me/library so each track gets a distinct timestamp order
        return self.save_to_library(
            [it.uri for it in valid],
            on_batch_done=on_batch_done,
            cancel_event=cancel_event,
            batch_size=1,
            per_batch_delay=0.25,
        )
