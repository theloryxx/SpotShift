"""Threaded local HTTP backend & strictly-centered Chromium app-mode desktop launcher."""

from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.spotify import (
    APP_DIR,
    DEFAULT_PORT,
    SOURCE_SCOPES,
    SUPPORTED_LANGUAGES,
    SUPPORTED_THEMES,
    TARGET_SCOPES,
    USER_DATA_DIR,
    PlaylistSummary,
    SkippedItem,
    SpotifyClient,
    Translator,
    build_authorize_url,
    default_redirect_uri,
    exchange_code_for_token,
    generate_pkce_pair,
    load_config,
    render_callback_html,
    save_config,
)
from app.transfer import (
    QuickPlaylistEntry,
    TransferOptions,
    build_export_payload,
    clean_playlist_duplicates,
    extract_playlist_links,
    fetch_playlist_oembed,
    format_api_error,
    import_from_data,
    load_quick_list,
    parse_spotify_json_object,
    parsed_to_csv_string,
    parsed_to_txt_string,
    preview_transfer,
    save_quick_list,
    scan_playlist_duplicates,
    skipped_items_to_csv,
    skipped_items_to_txt,
    transfer_direct,
)

UI_DIR = APP_DIR / "ui"
ICON_PATH = APP_DIR / "icon.ico"
APP_PROFILE_DIR = USER_DATA_DIR / "app_profile"

STATIC_FILES: Dict[str, Tuple[Path, str]] = {
    "/": (UI_DIR / "index.html", "text/html; charset=utf-8"),
    "/index.html": (UI_DIR / "index.html", "text/html; charset=utf-8"),
    "/styles.css": (UI_DIR / "styles.css", "text/css; charset=utf-8"),
    "/app.js": (UI_DIR / "app.js", "application/javascript; charset=utf-8"),
    "/favicon.ico": (ICON_PATH, "image/x-icon"),
}


_STATIC_CACHE: Dict[str, Tuple[bytes, str]] = {}


def _get_static_asset(path: str) -> Optional[Tuple[bytes, str]]:
    cached = _STATIC_CACHE.get(path)
    if cached is not None:
        return cached
    entry = STATIC_FILES.get(path)
    if not entry:
        return None
    file_path, ctype = entry
    if not file_path.is_file():
        return None
    data = file_path.read_bytes()
    _STATIC_CACHE[path] = (data, ctype)
    return data, ctype
_ALLOWED_SPOTIFY_URI_RE = re.compile(r"\Aspotify:(?:playlist|track|album|artist|show|episode):[A-Za-z0-9]{10,40}\Z")
_ALLOWED_HTTPS_HOSTS = frozenset({"open.spotify.com", "www.spotify.com", "developer.spotify.com"})
_CLIENT_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{0,64}\Z")
_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' https://*.scdn.co https://*.spotifycdn.com data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'none'"
)


def open_external_target(target: str) -> None:
    """Open only verified Spotify web URLs or spotify: deep-link URIs."""
    if not isinstance(target, str) or not target or any(ord(c) < 32 or c.isspace() for c in target):
        return
    if _ALLOWED_SPOTIFY_URI_RE.match(target):
        try:
            if sys.platform == "win32":
                os.startfile(target)  # type: ignore[attr-defined]
                return
        except Exception:
            pass
        webbrowser.open(target)
        return
    parsed = urllib.parse.urlparse(target)
    if (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() in _ALLOWED_HTTPS_HOSTS
        and parsed.port is None
        and not parsed.username
        and not parsed.password
    ):
        webbrowser.open(target)


def find_chromium_binary() -> Optional[str]:
    candidates: List[str] = []
    if sys.platform == "win32":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = os.environ.get("LocalAppData", "")
        candidates.extend(
            [
                os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                os.path.join(local, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            ]
        )
        for exe in ("chrome", "msedge", "brave"):
            found = shutil.which(exe)
            if found:
                candidates.append(found)
    elif sys.platform == "darwin":
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            ]
        )
    else:
        for exe in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
            found = shutil.which(exe)
            if found:
                candidates.append(found)

    return next((p for p in candidates if p and os.path.isfile(p)), None)


def get_work_area() -> Tuple[int, int, int, int]:
    if sys.platform == "win32":
        try:
            class _Rect(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            rect = _Rect()
            if ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):
                w, h = int(rect.right - rect.left), int(rect.bottom - rect.top)
                if w > 0 and h > 0:
                    return int(rect.left), int(rect.top), w, h
        except Exception:
            pass
    return 0, 0, 1440, 900


def compute_centered_window_rect(
    work_area: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[int, int, int, int]:
    left, top, work_w, work_h = work_area or get_work_area()
    win_w = min(min(1240, max(900, work_w - 64)), work_w)
    win_h = min(min(800, max(640, work_h - 48)), work_h)
    return left + max(0, (work_w - win_w) // 2), top + max(0, (work_h - win_h) // 2), win_w, win_h


def _prepare_chromium_profile(profile_dir: Path) -> None:
    """Disable Translate popup and clear remembered window coordinates before launch."""
    default_dir = profile_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    prefs_path = default_dir / "Preferences"
    data: Dict[str, Any] = {}
    if prefs_path.is_file():
        try:
            loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}

    browser = data.get("browser")
    if isinstance(browser, dict):
        for k in ("window_placement", "window_placement_popup", "app_window_placement"):
            browser.pop(k, None)

    translate = data.get("translate")
    if not isinstance(translate, dict):
        translate = {}
    translate["enabled"] = False
    data["translate"] = translate

    try:
        prefs_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def launch_app_window(url: str) -> Optional[subprocess.Popen[bytes]]:
    binary = find_chromium_binary()
    if not binary:
        webbrowser.open(url)
        return None

    APP_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    _prepare_chromium_profile(APP_PROFILE_DIR)
    pos_x, pos_y, win_w, win_h = compute_centered_window_rect()
    cmd = [
        binary,
        f"--app={url}",
        f"--window-size={win_w},{win_h}",
        f"--window-position={pos_x},{pos_y}",
        f"--user-data-dir={APP_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-translate",
        "--disable-features=Translate,TranslateUI",
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        return subprocess.Popen(cmd, creationflags=creationflags)
    except Exception:
        webbrowser.open(url)
        return None


def _parse_transfer_options(body: Dict[str, Any]) -> TransferOptions:
    return TransferOptions(
        include_liked_songs=bool(body.get("include_liked_songs", True)),
        include_followed_artists=bool(body.get("include_followed_artists", False)),
        include_saved_albums=bool(body.get("include_saved_albums", False)),
        include_saved_shows=bool(body.get("include_saved_shows", False)),
        transfer_covers=bool(body.get("transfer_covers", True)),
        merge_existing=bool(body.get("merge_existing", True)),
        deduplicate_by_title=bool(body.get("deduplicate_by_title", True)),
        preserve_visibility=bool(body.get("preserve_visibility", True)),
    )


class AppState:
    """Thread-safe shared backend state with monotonic versioning for lightweight polling."""

    def __init__(self, lang: Optional[str] = None, port: Optional[int] = None) -> None:
        self.lock = threading.RLock()
        self.version: int = 1
        self.cfg = load_config()
        if lang and lang in SUPPORTED_LANGUAGES:
            self.cfg["language"] = lang
        if port:
            self.cfg["port"] = port

        self.port = int(self.cfg.get("port", DEFAULT_PORT))
        self.redirect_uri = default_redirect_uri(self.port)
        self.tr = Translator(self.cfg.get("language", "en"))

        self.source_client: Optional[SpotifyClient] = None
        self.source_user: Optional[Dict[str, Any]] = None
        self.target_client: Optional[SpotifyClient] = None
        self.target_user: Optional[Dict[str, Any]] = None

        self.playlists: List[PlaylistSummary] = []
        self.quick_entries: List[QuickPlaylistEntry] = load_quick_list()
        self.loaded_gdpr: Optional[Dict[str, Any]] = None
        self.gdpr_summary: Optional[Dict[str, Any]] = None
        self.last_exported_backup: Optional[Dict[str, Any]] = None

        # New feature state: dry-run preview, duplicate cleaner, skipped tracks report
        self.preview_report: Optional[Dict[str, Any]] = None
        self.dedup_results: List[Dict[str, Any]] = []
        self.dedup_account: str = "target"
        self.skipped_items: List[SkippedItem] = []

        self.pending_auth: Optional[Dict[str, str]] = None
        self.busy: bool = False
        self.progress_current: int = 0
        self.progress_total: int = 0
        self.cancel_event = threading.Event()
        self.logs: List[Dict[str, str]] = []

        self.client_seen: bool = False
        self.last_ping: float = time.monotonic()
        self.close_requested_at: Optional[float] = None
        self.shutting_down: bool = False

    def log(self, message: str, level: str = "info") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.logs.append({"ts": ts, "msg": str(message), "level": level})
            if len(self.logs) > 400:
                self.logs = self.logs[-300:]
            self.version += 1

    def set_progress(self, current: int, total: int) -> None:
        with self.lock:
            self.progress_current = int(current)
            self.progress_total = int(total)
            self.version += 1

    def _save_current_config(self) -> None:
        save_config(
            {
                "client_id": self.cfg.get("client_id", ""),
                "language": self.tr.lang,
                "theme": self.cfg.get("theme", "neon"),
                "port": self.port,
            }
        )

    def snapshot(self, include_strings: bool = False) -> Dict[str, Any]:
        with self.lock:
            frac = (self.progress_current / self.progress_total) if self.progress_total > 0 else 0.0
            payload: Dict[str, Any] = {
                "version": self.version,
                "config": {
                    "client_id": self.cfg.get("client_id", ""),
                    "language": self.tr.lang,
                    "theme": self.cfg.get("theme", "neon"),
                    "redirect_uri": self.redirect_uri,
                    "port": self.port,
                },
                "source_user": (
                    {"id": self.source_user.get("id", ""), "display_name": self.source_user.get("display_name") or self.source_user.get("id", "")}
                    if self.source_user
                    else None
                ),
                "target_user": (
                    {"id": self.target_user.get("id", ""), "display_name": self.target_user.get("display_name") or self.target_user.get("id", "")}
                    if self.target_user
                    else None
                ),
                "pending_auth": (
                    {"role": self.pending_auth["role"], "auth_url": self.pending_auth["auth_url"]}
                    if self.pending_auth
                    else None
                ),
                "playlists": [asdict(p) for p in self.playlists],
                "quick_entries": [{**asdict(e), "app_uri": e.app_uri} for e in self.quick_entries],
                "gdpr_summary": self.gdpr_summary,
                "has_exported_backup": self.last_exported_backup is not None,
                "preview_report": self.preview_report,
                "dedup_account": self.dedup_account,
                "dedup_results": self.dedup_results,
                "skipped_count": len(self.skipped_items),
                "skipped_preview": [asdict(s) for s in self.skipped_items[:25]],
                "busy": self.busy,
                "progress": {"current": self.progress_current, "total": self.progress_total, "fraction": frac},
                "logs": list(self.logs[-150:]),
            }
            if include_strings:
                payload["strings"] = self.tr._catalogs.get(self.tr.lang, self.tr._catalogs["en"])
            return payload

    def start_auth(self, role: str, open_browser: bool = True) -> Dict[str, str]:
        with self.lock:
            client_id = str(self.cfg.get("client_id", "")).strip()
            if not client_id:
                raise ValueError(self.tr.t("err_no_client_id"))
            scopes = SOURCE_SCOPES if role == "source" else TARGET_SCOPES
            verifier, challenge = generate_pkce_pair()
            state_token = secrets.token_urlsafe(24)
            auth_url = build_authorize_url(client_id, scopes, challenge, state_token, self.redirect_uri)
            self.pending_auth = {
                "role": role,
                "client_id": client_id,
                "verifier": verifier,
                "state": state_token,
                "auth_url": auth_url,
                "created_at": str(time.monotonic()),
            }
            self.version += 1
        self.log(self.tr.t("auth_waiting"))
        if open_browser:
            webbrowser.open(auth_url)
        return {"auth_url": auth_url, "role": role}

    def complete_oauth_callback(self, qs: Dict[str, List[str]]) -> Tuple[bool, str, str]:
        err = qs.get("error", [None])[0]
        state_param = qs.get("state", [None])[0] or ""
        code = qs.get("code", [None])[0]

        with self.lock:
            pending = self.pending_auth
            expected_state = pending.get("state", "") if pending else ""
            state_ok = bool(pending and expected_state and secrets.compare_digest(state_param, expected_state))

            if err:
                if state_ok:
                    self.pending_auth = None
                    self.version += 1
                else:
                    msg = "OAuth state mismatch or no active sign-in session."
                    self.log(self.tr.t("auth_error", error=msg), "error")
                    return False, self.tr.t("auth_browser_error_title"), self.tr.t("auth_browser_error_body", error=msg)
            elif not state_ok or not code:
                msg = "OAuth state mismatch or no active sign-in session."
                self.log(self.tr.t("auth_error", error=msg), "error")
                return False, self.tr.t("auth_browser_error_title"), self.tr.t("auth_browser_error_body", error=msg)
            else:
                # Atomically consume pending session to prevent concurrent replay of the same auth code
                self.pending_auth = None
                self.version += 1

        if err:
            self.log(self.tr.t("auth_error", error=err), "error")
            return False, self.tr.t("auth_browser_error_title"), self.tr.t("auth_browser_error_body", error=err)

        assert pending is not None and code is not None
        created_at = float(pending.get("created_at", "0") or 0)
        if created_at and (time.monotonic() - created_at) > 600:
            msg = "Sign-in session expired. Please try again."
            self.log(self.tr.t("auth_error", error=msg), "error")
            return False, self.tr.t("auth_browser_error_title"), self.tr.t("auth_browser_error_body", error=msg)

        try:
            token = exchange_code_for_token(pending["client_id"], code, pending["verifier"], self.redirect_uri)
            client = SpotifyClient(
                client_id=pending["client_id"],
                token=token,
                log_fn=self.log,
                rate_limit_msg_fn=lambda s: self.tr.t("err_rate_limit", seconds=s),
            )
            user = client.get_current_user()
            display = user.get("display_name") or user.get("id", "Spotify User")
            role = pending["role"]
            with self.lock:
                if role == "source":
                    self.source_client, self.source_user = client, user
                else:
                    self.target_client, self.target_user = client, user
                self.version += 1

            self.log(self.tr.t("auth_success", name=display), "success")
            if role == "source":
                self.load_playlists_async()
            return True, self.tr.t("auth_browser_success_title"), self.tr.t("auth_browser_success_body")
        except Exception as exc:
            err_text = format_api_error(exc, self.tr)
            self.log(self.tr.t("auth_error", error=err_text), "error")
            return False, self.tr.t("auth_browser_error_title"), self.tr.t("auth_browser_error_body", error=err_text)

    def load_playlists_async(self) -> None:
        with self.lock:
            if not self.source_client or self.busy:
                return
            client = self.source_client
            self.busy = True
            self.version += 1
        self.log(self.tr.t("loading_playlists"))

        def worker() -> None:
            try:
                pls = client.get_playlists()
                with self.lock:
                    self.playlists = pls
                self.log(self.tr.t("playlists_loaded", count=len(pls)), "success")
            except Exception as exc:
                self.log(format_api_error(exc, self.tr), "error")
            finally:
                with self.lock:
                    self.busy = False
                    self.version += 1

        threading.Thread(target=worker, daemon=True).start()


def make_handler(state: AppState) -> type[BaseHTTPRequestHandler]:
    class SpotShiftHandler(BaseHTTPRequestHandler):
        def _is_loopback_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if not host:
                return True
            parts = host.split(":")
            if len(parts) > 2:
                return False
            hostname = parts[0]
            if hostname not in ("127.0.0.1", "localhost"):
                return False
            if len(parts) == 2 and parts[1] != str(state.port):
                return False
            return True

        def _is_same_origin(self) -> bool:
            """Reject cross-site browser requests (Origin / Sec-Fetch-Site) to /api/*."""
            allowed_origins = {f"http://127.0.0.1:{state.port}", f"http://localhost:{state.port}"}
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and origin not in allowed_origins:
                return False
            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site and sec_site not in ("same-origin", "none"):
                return False
            return True

        def _send_bytes(
            self, code: int, data: bytes, content_type: str, extra_headers: Optional[Dict[str, str]] = None
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Content-Security-Policy", _CSP_HEADER)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, code: int, payload: Any) -> None:
            self._send_bytes(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _read_json(self) -> Dict[str, Any]:
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length") from exc
            if length < 0:
                raise ValueError("Invalid Content-Length")
            if length == 0:
                return {}
            if length > 50 * 1024 * 1024:
                raise ValueError("Payload too large (max 50 MB)")
            parsed = json.loads(self.rfile.read(length).decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}

        def do_GET(self) -> None:  # noqa: N802
            if not self._is_loopback_host():
                self._send_json(403, {"error": "Forbidden host"})
                return
            parsed = urllib.parse.urlparse(self.path)
            path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)

            static = _get_static_asset(path)
            if static:
                data, ctype = static
                self._send_bytes(200, data, ctype)
                return

            if path == "/callback":
                ok, title, body = state.complete_oauth_callback(qs)
                self._send_bytes(200, render_callback_html(title, body, ok=ok), "text/html; charset=utf-8")
                return

            if path.startswith("/api/") and not self._is_same_origin():
                self._send_json(403, {"error": "Forbidden cross-origin request"})
                return

            if path == "/api/health":
                with state.lock:
                    if state.shutting_down or state.close_requested_at is not None:
                        # Old instance is closing: force immediate exit so a freshly launched SpotShift starts cleanly
                        state.shutting_down = True
                        self._send_json(503, {"app": "spotshift", "ok": False, "closing": True})
                        threading.Thread(target=self.server.shutdown, daemon=True).start()
                        return
                    state.last_ping = time.monotonic()
                self._send_json(200, {"app": "spotshift", "ok": True})
                return

            if path == "/api/state":
                since_raw = qs.get("since", [None])[0]
                want_strings = qs.get("strings", ["0"])[0] == "1"
                with state.lock:
                    state.client_seen = True
                    state.last_ping = time.monotonic()
                    state.close_requested_at = None
                    if not want_strings and since_raw is not None and since_raw.isdigit() and int(since_raw) == state.version:
                        self._send_json(200, {"unchanged": True, "version": state.version})
                        return
                self._send_json(200, state.snapshot(include_strings=want_strings))
                return

            if path == "/api/gdpr/download":
                fmt = (qs.get("fmt", ["csv"])[0]).lower()
                with state.lock:
                    gdpr = state.loaded_gdpr
                if not gdpr:
                    self._send_json(400, {"error": "No JSON archive loaded"})
                    return
                if fmt == "txt":
                    text, _ = parsed_to_txt_string(gdpr)
                    self._send_bytes(200, text.encode("utf-8"), "text/plain; charset=utf-8", {"Content-Disposition": 'attachment; filename="spotify_export.txt"'})
                else:
                    text, _ = parsed_to_csv_string(gdpr)
                    self._send_bytes(200, text.encode("utf-8-sig"), "text/csv; charset=utf-8", {"Content-Disposition": 'attachment; filename="spotify_export.csv"'})
                return

            if path == "/api/backup/download":
                with state.lock:
                    backup = state.last_exported_backup
                if not backup:
                    self._send_json(404, {"error": "No exported backup available"})
                    return
                raw = json.dumps(backup, indent=2, ensure_ascii=False).encode("utf-8")
                self._send_bytes(200, raw, "application/json; charset=utf-8", {"Content-Disposition": 'attachment; filename="spotify_backup.json"'})
                return

            if path == "/api/skipped/download":
                fmt = (qs.get("fmt", ["txt"])[0]).lower()
                with state.lock:
                    skipped = list(state.skipped_items)
                if not skipped:
                    self._send_json(404, {"error": "No skipped tracks recorded"})
                    return
                if fmt == "csv":
                    text = skipped_items_to_csv(skipped)
                    self._send_bytes(200, text.encode("utf-8-sig"), "text/csv; charset=utf-8", {"Content-Disposition": 'attachment; filename="skipped_tracks.csv"'})
                else:
                    text = skipped_items_to_txt(skipped)
                    self._send_bytes(200, text.encode("utf-8"), "text/plain; charset=utf-8", {"Content-Disposition": 'attachment; filename="skipped_tracks.txt"'})
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._is_loopback_host():
                self._send_json(403, {"error": "Forbidden host"})
                return
            if not self._is_same_origin():
                self._send_json(403, {"error": "Forbidden cross-origin request"})
                return
            path = urllib.parse.urlparse(self.path).path

            if path == "/api/closing":
                with state.lock:
                    state.close_requested_at = time.monotonic()
                self._send_json(200, {"ok": True})
                return

            if self.headers.get("X-SpotShift-Client") != "1":
                self._send_json(403, {"error": "Missing X-SpotShift-Client header"})
                return

            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/config":
                lang_changed = False
                if "client_id" in body:
                    cid = str(body["client_id"]).strip()
                    if not _CLIENT_ID_RE.match(cid):
                        self._send_json(400, {"error": "Invalid Client ID format"})
                        return
                with state.lock:
                    if "client_id" in body:
                        state.cfg["client_id"] = str(body["client_id"]).strip()
                    if "language" in body and body["language"] in SUPPORTED_LANGUAGES:
                        state.cfg["language"] = body["language"]
                        state.tr.set_language(body["language"])
                        lang_changed = True
                    if "theme" in body and body["theme"] in SUPPORTED_THEMES:
                        state.cfg["theme"] = body["theme"]
                    state._save_current_config()
                    state.version += 1
                if "client_id" in body:
                    state.log(state.tr.t("config_saved"), "success")
                self._send_json(200, state.snapshot(include_strings=lang_changed))
                return

            if path == "/api/open":
                open_external_target(str(body.get("target") or "").strip())
                self._send_json(200, {"ok": True})
                return

            if path == "/api/logs/clear":
                with state.lock:
                    state.logs.clear()
                    state.version += 1
                self._send_json(200, {"ok": True})
                return

            if path == "/api/quick/add":
                found = extract_playlist_links(str(body.get("text") or ""))
                if not found:
                    msg = state.tr.t("quick_no_links")
                    state.log(msg, "warn")
                    self._send_json(200, {"added": 0, "message": msg, "state": state.snapshot()})
                    return

                added_entries: List[QuickPlaylistEntry] = []
                with state.lock:
                    existing_ids = {e.playlist_id for e in state.quick_entries}
                    for pl_id, web_url in found:
                        if pl_id not in existing_ids:
                            entry = QuickPlaylistEntry(pl_id, f"Playlist {pl_id[:8]}...", web_url)
                            state.quick_entries.append(entry)
                            added_entries.append(entry)
                            existing_ids.add(pl_id)
                    save_quick_list(state.quick_entries)
                    state.version += 1

                if added_entries:
                    state.log(state.tr.t("quick_added_count", count=len(added_entries)), "success")
                    state.log(state.tr.t("quick_fetching"))

                    def fetch_meta() -> None:
                        with ThreadPoolExecutor(max_workers=min(6, len(added_entries))) as pool:
                            results = list(pool.map(lambda e: (e, fetch_playlist_oembed(e.web_url)), added_entries))
                        with state.lock:
                            for entry, meta in results:
                                if meta.get("title"):
                                    entry.title = meta["title"]
                                if meta.get("thumbnail_url"):
                                    entry.thumbnail_url = meta["thumbnail_url"]
                            save_quick_list(state.quick_entries)
                            state.version += 1

                    threading.Thread(target=fetch_meta, daemon=True).start()

                self._send_json(200, {"added": len(added_entries), "state": state.snapshot()})
                return

            if path == "/api/quick/toggle":
                pid, done = str(body.get("playlist_id") or ""), bool(body.get("done", False))
                with state.lock:
                    for entry in state.quick_entries:
                        if entry.playlist_id == pid:
                            entry.done = done
                            break
                    save_quick_list(state.quick_entries)
                    state.version += 1
                self._send_json(200, {"state": state.snapshot()})
                return

            if path == "/api/quick/remove":
                mode, pid = str(body.get("mode") or "one"), str(body.get("playlist_id") or "")
                with state.lock:
                    if mode == "all":
                        state.quick_entries = []
                    elif mode == "done":
                        state.quick_entries = [e for e in state.quick_entries if not e.done]
                    else:
                        state.quick_entries = [e for e in state.quick_entries if e.playlist_id != pid]
                    save_quick_list(state.quick_entries)
                    state.version += 1
                self._send_json(200, {"state": state.snapshot()})
                return

            if path == "/api/gdpr/parse":
                content = str(body.get("content") or "")
                filename = str(body.get("filename") or "spotify.json")
                try:
                    parsed_obj = parse_spotify_json_object(json.loads(content))
                except Exception as exc:
                    err_msg = state.tr.t("import_invalid_file", error=str(exc))
                    state.log(err_msg, "error")
                    self._send_json(400, {"error": err_msg})
                    return

                pl_count = len(parsed_obj.get("playlists") or [])
                track_count = sum(len(p.get("items") or []) for p in parsed_obj.get("playlists") or [])
                liked_count = len(parsed_obj.get("liked_songs") or [])
                summary = {
                    "filename": filename,
                    "format": parsed_obj.get("format"),
                    "playlists": pl_count,
                    "tracks": track_count,
                    "liked": liked_count,
                    "artists": len(parsed_obj.get("followed_artists") or []),
                    "albums": len(parsed_obj.get("saved_albums") or []),
                    "shows": len(parsed_obj.get("saved_shows") or []),
                }
                with state.lock:
                    state.loaded_gdpr = parsed_obj
                    state.gdpr_summary = summary
                    state.version += 1
                state.log(state.tr.t("quick_gdpr_loaded", playlists=pl_count, tracks=track_count, liked=liked_count), "success")
                self._send_json(200, {"summary": summary, "state": state.snapshot()})
                return

            if path == "/api/auth/start":
                role = "target" if body.get("role") == "target" else "source"
                if "client_id" in body and str(body["client_id"]).strip():
                    cid = str(body["client_id"]).strip()
                    if not _CLIENT_ID_RE.match(cid):
                        self._send_json(400, {"error": "Invalid Client ID format"})
                        return
                    with state.lock:
                        state.cfg["client_id"] = cid
                        state._save_current_config()
                try:
                    info = state.start_auth(role=role, open_browser=bool(body.get("open_browser", True)))
                    self._send_json(200, {**info, "state": state.snapshot()})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/auth/cancel":
                with state.lock:
                    state.pending_auth = None
                    state.version += 1
                state.log(state.tr.t("auth_cancelled"), "warn")
                self._send_json(200, {"state": state.snapshot()})
                return

            if path == "/api/auth/disconnect":
                role = "target" if body.get("role") == "target" else "source"
                with state.lock:
                    if state.busy:
                        self._send_json(409, {"error": "Operation already in progress"})
                        return
                    if role == "source":
                        state.source_client = None
                        state.source_user = None
                        state.playlists = []
                        state.preview_report = None
                        state.last_exported_backup = None
                        if state.dedup_account == "source":
                            state.dedup_results = []
                    else:
                        state.target_client = None
                        state.target_user = None
                        state.preview_report = None
                        if state.dedup_account == "target":
                            state.dedup_results = []
                    state.version += 1
                role_label = state.tr.t("source_account" if role == "source" else "target_account")
                state.log(state.tr.t("auth_disconnected", role=role_label), "info")
                self._send_json(200, {"ok": True, "state": state.snapshot()})
                return

            if path == "/api/playlists/load":
                if not state.source_client:
                    self._send_json(400, {"error": state.tr.t("err_no_source")})
                    return
                state.load_playlists_async()
                self._send_json(200, {"ok": True, "state": state.snapshot()})
                return

            if path == "/api/transfer/cancel":
                state.cancel_event.set()
                self._send_json(200, {"ok": True})
                return

            if path == "/api/transfer/preview/clear":
                with state.lock:
                    state.preview_report = None
                    state.version += 1
                self._send_json(200, {"state": state.snapshot()})
                return

            if path == "/api/transfer/preview":
                with state.lock:
                    if state.busy:
                        self._send_json(409, {"error": "Operation already in progress"})
                        return
                    if not state.source_client or not state.source_user:
                        self._send_json(400, {"error": state.tr.t("err_no_source")})
                        return
                    if not state.target_client or not state.target_user:
                        self._send_json(400, {"error": state.tr.t("err_no_target")})
                        return
                    selected_ids = set(body.get("playlist_ids") or [])
                    selected = [p for p in state.playlists if p.id in selected_ids]
                    options = _parse_transfer_options(body)
                    has_any = bool(
                        selected
                        or options.include_liked_songs
                        or options.include_followed_artists
                        or options.include_saved_albums
                        or options.include_saved_shows
                    )
                    if not has_any:
                        self._send_json(400, {"error": state.tr.t("err_nothing_selected")})
                        return
                    source, target = state.source_client, state.target_client
                    state.busy = True
                    state.preview_report = None
                    state.cancel_event.clear()
                    state.version += 1

                def worker() -> None:
                    try:
                        report = preview_transfer(source, target, selected, options, state.tr, state.log, state.set_progress, state.cancel_event)
                        with state.lock:
                            state.preview_report = report
                            if report.get("skipped_items"):
                                state.skipped_items = [SkippedItem(**s) for s in report["skipped_items"]]
                            state.version += 1
                    except Exception as exc:
                        state.log(format_api_error(exc, state.tr), "error")
                    finally:
                        with state.lock:
                            state.busy = False
                            state.version += 1

                threading.Thread(target=worker, daemon=True).start()
                self._send_json(200, {"ok": True, "state": state.snapshot()})
                return

            if path == "/api/transfer/start":
                with state.lock:
                    if state.busy:
                        self._send_json(409, {"error": "Operation already in progress"})
                        return
                    if not state.source_client or not state.source_user:
                        self._send_json(400, {"error": state.tr.t("err_no_source")})
                        return
                    if not state.target_client or not state.target_user:
                        self._send_json(400, {"error": state.tr.t("err_no_target")})
                        return
                    selected_ids = set(body.get("playlist_ids") or [])
                    selected = [p for p in state.playlists if p.id in selected_ids]
                    options = _parse_transfer_options(body)
                    has_any = bool(
                        selected
                        or options.include_liked_songs
                        or options.include_followed_artists
                        or options.include_saved_albums
                        or options.include_saved_shows
                    )
                    if not has_any:
                        self._send_json(400, {"error": state.tr.t("err_nothing_selected")})
                        return
                    source, target = state.source_client, state.target_client
                    state.busy = True
                    state.preview_report = None
                    state.skipped_items = []
                    state.cancel_event.clear()
                    state.version += 1

                def worker() -> None:
                    try:
                        stats = transfer_direct(source, target, selected, options, state.tr, state.log, state.set_progress, state.cancel_event)
                        with state.lock:
                            state.skipped_items = list(stats.skipped_items)
                            state.version += 1
                    except Exception as exc:
                        state.log(format_api_error(exc, state.tr), "error")
                    finally:
                        with state.lock:
                            state.busy = False
                            state.version += 1

                threading.Thread(target=worker, daemon=True).start()
                self._send_json(200, {"ok": True, "state": state.snapshot()})
                return

            # ---- Feature 4: Duplicate Cleaner inside One Account ----
            if path == "/api/dedup/scan":
                account = "source" if body.get("account") == "source" else "target"
                match_by_title = bool(body.get("match_by_title", True))
                with state.lock:
                    if state.busy:
                        self._send_json(409, {"error": "Operation already in progress"})
                        return
                    client = state.source_client if account == "source" else state.target_client
                    if not client:
                        err = state.tr.t("err_no_source" if account == "source" else "err_no_target")
                        self._send_json(400, {"error": err})
                        return
                    state.busy = True
                    state.dedup_account = account
                    state.dedup_results = []
                    state.version += 1

                def worker() -> None:
                    try:
                        state.log(state.tr.t("dedup_scanning"))
                        pls = client.get_playlists()
                        owned = [p for p in pls if p.is_owned_by_user]
                        results = scan_playlist_duplicates(client, owned, match_by_title, state.tr, state.log)
                        total_dupes = sum(r["duplicate_count"] for r in results)
                        with state.lock:
                            state.dedup_results = results
                        state.log(state.tr.t("dedup_scan_done", playlists=len(results), duplicates=total_dupes), "success")
                    except Exception as exc:
                        state.log(format_api_error(exc, state.tr), "error")
                    finally:
                        with state.lock:
                            state.busy = False
                            state.version += 1

                threading.Thread(target=worker, daemon=True).start()
                self._send_json(200, {"ok": True, "state": state.snapshot()})
                return

            if path == "/api/dedup/clean":
                account = "source" if body.get("account") == "source" else "target"
                match_by_title = bool(body.get("match_by_title", True))
                target_ids = set(body.get("playlist_ids") or [])
                with state.lock:
                    if state.busy:
                        self._send_json(409, {"error": "Operation already in progress"})
                        return
                    client = state.source_client if account == "source" else state.target_client
                    if not client:
                        err = state.tr.t("err_no_source" if account == "source" else "err_no_target")
                        self._send_json(400, {"error": err})
                        return
                    to_clean = [r for r in state.dedup_results if (not target_ids or r["playlist_id"] in target_ids) and r["duplicate_count"] > 0]
                    if not to_clean:
                        self._send_json(400, {"error": state.tr.t("dedup_nothing_to_clean")})
                        return
                    state.busy = True
                    state.cancel_event.clear()
                    state.set_progress(0, len(to_clean))

                def worker() -> None:
                    try:
                        done_cnt = 0
                        for item in to_clean:
                            if state.cancel_event.is_set():
                                break
                            clean_playlist_duplicates(
                                client, item["playlist_id"], item["playlist_name"], match_by_title, state.tr, state.log, state.cancel_event
                            )
                            done_cnt += 1
                            state.set_progress(done_cnt, len(to_clean))
                        # Re-scan cleaned playlists to refresh UI badges
                        pls = [p for p in client.get_playlists() if p.is_owned_by_user]
                        refreshed = scan_playlist_duplicates(client, pls, match_by_title, state.tr, state.log)
                        with state.lock:
                            state.dedup_results = refreshed
                    except Exception as exc:
                        state.log(format_api_error(exc, state.tr), "error")
                    finally:
                        with state.lock:
                            state.busy = False
                            state.version += 1

                threading.Thread(target=worker, daemon=True).start()
                self._send_json(200, {"ok": True, "state": state.snapshot()})
                return

            if path == "/api/backup/export":
                with state.lock:
                    if state.busy:
                        self._send_json(409, {"error": "Operation already in progress"})
                        return
                    if not state.source_client:
                        self._send_json(400, {"error": state.tr.t("err_no_source")})
                        return
                    selected_ids = set(body.get("playlist_ids") or [])
                    selected = [p for p in state.playlists if p.id in selected_ids]
                    options = _parse_transfer_options(body)
                    has_any = bool(
                        selected
                        or options.include_liked_songs
                        or options.include_followed_artists
                        or options.include_saved_albums
                        or options.include_saved_shows
                    )
                    if not has_any:
                        self._send_json(400, {"error": state.tr.t("err_nothing_selected")})
                        return
                    source = state.source_client
                    state.busy = True
                    state.last_exported_backup = None
                    state.cancel_event.clear()
                    state.version += 1

                def worker() -> None:
                    try:
                        state.log(state.tr.t("export_started", path="spotify_backup.json"))
                        payload = build_export_payload(
                            source,
                            selected,
                            options.include_liked_songs,
                            state.tr,
                            state.log,
                            state.set_progress,
                            state.cancel_event,
                            include_artists=options.include_followed_artists,
                            include_albums=options.include_saved_albums,
                            include_shows=options.include_saved_shows,
                        )
                        if payload:
                            with state.lock:
                                state.last_exported_backup = payload
                            state.log(
                                state.tr.t("export_done", path="spotify_backup.json", playlists=len(payload["playlists"]), liked=len(payload["liked_songs"])),
                                "success",
                            )
                    except Exception as exc:
                        state.log(format_api_error(exc, state.tr), "error")
                    finally:
                        with state.lock:
                            state.busy = False
                            state.version += 1

                threading.Thread(target=worker, daemon=True).start()
                self._send_json(200, {"ok": True, "state": state.snapshot()})
                return

            if path == "/api/backup/import":
                with state.lock:
                    if state.busy:
                        self._send_json(409, {"error": "Operation already in progress"})
                        return
                    if not state.target_client:
                        self._send_json(400, {"error": state.tr.t("err_no_target")})
                        return
                    try:
                        raw_obj = json.loads(str(body.get("content") or ""))
                    except Exception as exc:
                        self._send_json(400, {"error": state.tr.t("import_invalid_file", error=str(exc))})
                        return
                    options = _parse_transfer_options(body)
                    target = state.target_client
                    state.busy = True
                    state.cancel_event.clear()
                    state.version += 1

                def worker() -> None:
                    try:
                        state.log(state.tr.t("import_started", path=str(body.get("filename") or "JSON")))
                        import_from_data(target, raw_obj, options, state.tr, state.log, state.set_progress, state.cancel_event)
                    except Exception as exc:
                        state.log(format_api_error(exc, state.tr), "error")
                    finally:
                        with state.lock:
                            state.busy = False
                            state.version += 1

                threading.Thread(target=worker, daemon=True).start()
                self._send_json(200, {"ok": True, "state": state.snapshot()})
                return

            self._send_json(404, {"error": "Unknown API endpoint"})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return SpotShiftHandler


class _ReusableThreadingServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _check_existing_instance(port: int) -> str:
    """Return 'alive' if healthy SpotShift is running, 'closing' if shutting down, else 'none'."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return "alive" if data.get("app") == "spotshift" and data.get("ok") else "none"
    except urllib.error.HTTPError as exc:
        return "closing" if exc.code == 503 else "none"
    except Exception:
        return "none"


def create_server(lang: Optional[str] = None, port: Optional[int] = None) -> Tuple[_ReusableThreadingServer, AppState, str]:
    state = AppState(lang=lang, port=port)
    bind_port = 0 if port == 0 else state.port
    last_err: Optional[Exception] = None
    for _ in range(15):
        try:
            server = _ReusableThreadingServer(("127.0.0.1", bind_port), make_handler(state))
            actual_port = server.server_address[1]
            state.port = actual_port
            state.redirect_uri = default_redirect_uri(actual_port)
            return server, state, f"http://127.0.0.1:{actual_port}"
        except OSError as exc:
            last_err = exc
            time.sleep(0.15)
    raise last_err or OSError(f"Could not bind 127.0.0.1:{bind_port}")


def run_web_app(
    lang: Optional[str] = None,
    port: Optional[int] = None,
    open_window: bool = True,
    auto_shutdown: bool = True,
) -> None:
    cfg = load_config()
    target_port = int(port if port is not None else cfg.get("port", DEFAULT_PORT))
    if not (1 <= target_port <= 65535):
        target_port = DEFAULT_PORT

    status = _check_existing_instance(target_port)
    if status == "alive":
        if open_window:
            launch_app_window(f"http://127.0.0.1:{target_port}")
        return
    if status == "closing":
        # Give the closing instance a brief moment to release the port
        time.sleep(0.25)

    server, state, url = create_server(lang=lang, port=target_port)

    if auto_shutdown:
        def watchdog() -> None:
            started_at = time.monotonic()
            while True:
                time.sleep(0.6)
                now = time.monotonic()
                with state.lock:
                    if state.shutting_down:
                        break
                    if state.busy or state.pending_auth:
                        continue
                    if state.close_requested_at is not None and (now - state.close_requested_at) > 2.5:
                        state.shutting_down = True
                        break
                    if state.client_seen and (now - state.last_ping) > 15.0:
                        state.shutting_down = True
                        break
                    if not state.client_seen and (now - started_at) > 90.0:
                        state.shutting_down = True
                        break
            server.shutdown()

        threading.Thread(target=watchdog, daemon=True).start()

    if open_window:
        threading.Timer(0.15, lambda: launch_app_window(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
