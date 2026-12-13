"""Automated unit and mock-server integration tests for Spotify Playlist Transfer."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import server as web_app
from app.spotify import (
    LOCALES_DIR,
    SUPPORTED_LANGUAGES,
    MediaItem,
    SpotifyClient,
    TokenData,
    Translator,
    build_authorize_url,
    default_redirect_uri,
    generate_pkce_pair,
    is_transferable_uri,
    load_config,
    sanitize_description,
    save_config,
)
from app.transfer import (
    QuickPlaylistEntry,
    TrackFingerprintSet,
    TransferOptions,
    build_export_payload,
    clean_playlist_duplicates,
    extract_playlist_links,
    import_from_data,
    load_quick_list,
    normalize_track_title,
    parse_any_spotify_json,
    parsed_to_csv_string,
    parsed_to_txt_string,
    preview_transfer,
    save_quick_list,
    scan_playlist_duplicates,
    skipped_items_to_csv,
    skipped_items_to_txt,
    transfer_direct,
)


class MockSpotifyState:
    """In-memory mock Spotify Web API server simulating 2026 endpoints."""

    def __init__(self) -> None:
        self.created_playlists: List[Dict[str, Any]] = []
        self.added_playlist_items: Dict[str, List[str]] = {}
        self.replaced_playlist_items: Dict[str, List[str]] = {}
        self.uploaded_covers: Dict[str, bytes] = {}
        self.playlist_batches: List[int] = []
        self.saved_library_uris: List[str] = []
        self.library_batches: List[int] = []
        self.already_liked: set[str] = {"spotify:track:liked_001", "spotify:artist:art_1"}
        self.trigger_429_once = True


def start_mock_spotify_server(state: MockSpotifyState) -> tuple[HTTPServer, str]:
    base_holder: Dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: Any, headers: Dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
            self.send_response(code)
            if payload is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            return json.loads(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            auth = self.headers.get("Authorization", "")
            base = base_holder["url"]

            if parsed.path == "/v1/me":
                if "SRC_TOKEN" in auth:
                    self._send_json(200, {"id": "old_user", "display_name": "Old Account"})
                else:
                    self._send_json(200, {"id": "new_user", "display_name": "New Account"})
                return

            if parsed.path == "/v1/me/playlists":
                if "TGT_TOKEN" in auth:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "id": "existing_pl",
                                    "name": "Already Exists",
                                    "description": "",
                                    "public": False,
                                    "collaborative": False,
                                    "owner": {"id": "new_user", "display_name": "New Account"},
                                    "items": {"total": 2},
                                },
                                {
                                    # Foreign followed playlist with same name as pl_big:
                                    # MUST NOT be merged into; app must create its OWN Road Trip!
                                    "id": "foreign_road_trip",
                                    "name": "Road Trip",
                                    "description": "Someone else's playlist",
                                    "public": True,
                                    "collaborative": False,
                                    "owner": {"id": "other_person", "display_name": "Other"},
                                    "items": {"total": 10},
                                },
                            ],
                            "next": None,
                        },
                    )
                    return

                offset = int(qs.get("offset", ["0"])[0])
                if offset == 0:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "id": "pl_big",
                                    "name": "Road Trip",
                                    "description": "Line 1\nLine 2 &amp; Chill",
                                    "public": True,
                                    "collaborative": False,
                                    "owner": {"id": "old_user", "display_name": "Old Account"},
                                    "images": [{"url": f"{base}/cover/road_trip.jpg"}],
                                    "items": {"total": 127},
                                },
                                {
                                    "id": "pl_dup",
                                    "name": "Already Exists",
                                    "description": "Dup",
                                    "public": False,
                                    "collaborative": False,
                                    "owner": {"id": "old_user", "display_name": "Old Account"},
                                    "items": {"total": 1},
                                },
                            ],
                            "next": f"{base}/v1/me/playlists?offset=2&limit=50",
                        },
                    )
                else:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "id": "pl_editorial",
                                    "name": "Spotify Editorial",
                                    "description": "Restricted",
                                    "public": True,
                                    "collaborative": False,
                                    "owner": {"id": "spotify", "display_name": "Spotify"},
                                    "tracks": {"total": 50},
                                }
                            ],
                            "next": None,
                        },
                    )
                return

            if parsed.path == "/v1/playlists/pl_editorial/items":
                self._send_json(403, {"error": {"status": 403, "message": "Forbidden"}})
                return

            if parsed.path == "/v1/playlists/existing_pl/items":
                self._send_json(
                    200,
                    {
                        "items": [
                            {
                                "is_local": False,
                                "item": {
                                    "uri": "spotify:track:orig_bohemian",
                                    "name": "Bohemian Rhapsody",
                                    "artists": [{"name": "Queen"}],
                                },
                            },
                            {
                                "is_local": False,
                                "item": {
                                    "uri": "spotify:track:orig_obiymy",
                                    "name": "Обійми",
                                    "artists": [{"name": "Океан Ельзи"}],
                                },
                            },
                        ],
                        "next": None,
                    },
                )
                return

            if parsed.path == "/v1/playlists/pl_dup/items":
                self._send_json(
                    200,
                    {
                        "items": [
                            {
                                # Same song as orig_bohemian, DIFFERENT URI + Remastered suffix -> duplicate!
                                "is_local": False,
                                "item": {
                                    "uri": "spotify:track:remaster_bohemian",
                                    "name": "Bohemian Rhapsody - Remastered 2011",
                                    "artists": [{"name": "Queen"}],
                                },
                            },
                            {
                                # Same Ukrainian song, different casing + different URI -> duplicate!
                                "is_local": False,
                                "item": {
                                    "uri": "spotify:track:other_obiymy",
                                    "name": "обійми",
                                    "artists": [{"name": "Океан Ельзи"}],
                                },
                            },
                            {
                                # Brand-new song not in existing_pl -> MUST BE ADDED!
                                "is_local": False,
                                "item": {
                                    "uri": "spotify:track:brand_new_song",
                                    "name": "Brand New Song",
                                    "artists": [{"name": "New Artist"}],
                                },
                            },
                        ],
                        "next": None,
                    },
                )
                return

            if parsed.path == "/v1/playlists/pl_big/items":
                offset = int(qs.get("offset", ["0"])[0])
                if offset == 0:
                    items = [
                        {
                            "is_local": False,
                            "added_at": "2026-01-01T00:00:00Z",
                            "item": {
                                "uri": f"spotify:track:trk_{i:03d}",
                                "name": f"Track {i}",
                                "artists": [{"name": "Artist A"}],
                            },
                        }
                        for i in range(100)
                    ]
                    self._send_json(
                        200,
                        {
                            "items": items,
                            "next": f"{base}/v1/playlists/pl_big/items?offset=100&limit=100",
                        },
                    )
                else:
                    items = [
                        {
                            "is_local": False,
                            "item": {
                                "uri": f"spotify:track:trk_{i:03d}",
                                "name": f"Track {i}",
                                "artists": [{"name": "Artist B"}],
                            },
                        }
                        for i in range(100, 125)
                    ]
                    # Add 1 local file and 1 null unavailable track to ensure skipping works
                    items.append(
                        {
                            "is_local": True,
                            "item": {"uri": "spotify:local:artist:album:song:123", "name": "Local"},
                        }
                    )
                    items.append({"is_local": False, "item": None})
                    self._send_json(200, {"items": items, "next": None})
                return

            if parsed.path == "/v1/me/tracks":
                if "TGT_TOKEN" in auth:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "added_at": "2026-01-01T00:00:00Z",
                                    "track": {
                                        "uri": "spotify:track:liked_001",
                                        "name": "Liked 1",
                                        "artists": [{"name": "Fav Artist"}],
                                    },
                                }
                            ],
                            "next": None,
                        },
                    )
                    return
                # 45 liked songs (newest = liked_000 .. oldest = liked_044)
                items = [
                    {
                        "added_at": f"2026-02-01T00:00:{i:02d}Z",
                        "track": {
                            "uri": f"spotify:track:liked_{i:03d}",
                            "name": f"Liked {i}",
                            "artists": [{"name": "Fav Artist"}],
                        },
                    }
                    for i in range(45)
                ]
                self._send_json(200, {"items": items, "next": None})
                return

            if parsed.path == "/cover/road_trip.jpg":
                # Valid minimal JPEG bytes (FF D8 ... FF D9)
                jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpeg_bytes)))
                self.end_headers()
                self.wfile.write(jpeg_bytes)
                return

            if parsed.path == "/v1/me/following":
                self._send_json(
                    200,
                    {
                        "artists": {
                            "items": [
                                {"id": "art_1", "name": "Already Followed", "uri": "spotify:artist:art_1"},
                                {"id": "art_2", "name": "New Band", "uri": "spotify:artist:art_2"},
                            ],
                            "next": None,
                        }
                    },
                )
                return

            if parsed.path == "/v1/me/albums":
                self._send_json(
                    200,
                    {
                        "items": [
                            {
                                "added_at": "2026-01-01T00:00:00Z",
                                "album": {"id": "alb_1", "name": "Great Album", "uri": "spotify:album:alb_1", "artists": [{"name": "Band"}]},
                            }
                        ],
                        "next": None,
                    },
                )
                return

            if parsed.path == "/v1/me/shows":
                self._send_json(
                    200,
                    {
                        "items": [
                            {
                                "added_at": "2026-01-02T00:00:00Z",
                                "show": {"id": "shw_1", "name": "Tech Pod", "uri": "spotify:show:shw_1", "publisher": "Pub"},
                            }
                        ],
                        "next": None,
                    },
                )
                return

            if parsed.path == "/v1/playlists/pl_with_dupes/items":
                self._send_json(
                    200,
                    {
                        "items": [
                            {"is_local": False, "item": {"uri": "spotify:track:d1", "name": "Song A", "artists": [{"name": "Artist 1"}]}},
                            {"is_local": False, "item": {"uri": "spotify:track:d1", "name": "Song A", "artists": [{"name": "Artist 1"}]}},
                            {"is_local": False, "item": {"uri": "spotify:track:d2", "name": "Song A (Remastered)", "artists": [{"name": "Artist 1"}]}},
                            {"is_local": False, "item": {"uri": "spotify:track:d3", "name": "Song B", "artists": [{"name": "Artist 2"}]}},
                        ],
                        "next": None,
                    },
                )
                return

            if parsed.path == "/v1/me/library/contains":
                uris = qs.get("uris", [""])[0].split(",")
                flags = [u in state.already_liked for u in uris if u]
                self._send_json(200, flags)
                return

            self._send_json(404, {"error": {"status": 404, "message": f"Not found: {parsed.path}"}})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/v1/me/playlists":
                body = self._read_json()
                new_id = f"created_{len(state.created_playlists) + 1}"
                record = {"id": new_id, **body}
                state.created_playlists.append(record)
                state.added_playlist_items[new_id] = []
                self._send_json(201, record)
                return

            if parsed.path.startswith("/v1/playlists/") and parsed.path.endswith("/items"):
                body = self._read_json()
                if state.trigger_429_once:
                    state.trigger_429_once = False
                    self._send_json(
                        429,
                        {"error": {"status": 429, "message": "Rate limit"}},
                        headers={"Retry-After": "1"},
                    )
                    return
                pl_id = parsed.path.split("/")[3]
                uris = body.get("uris", [])
                state.playlist_batches.append(len(uris))
                state.added_playlist_items.setdefault(pl_id, []).extend(uris)
                self._send_json(201, {"snapshot_id": "snap_1"})
                return

            self._send_json(404, {"error": {"status": 404, "message": "Unknown POST"}})

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/v1/me/library":
                uris = [u for u in qs.get("uris", [""])[0].split(",") if u]
                state.library_batches.append(len(uris))
                state.saved_library_uris.extend(uris)
                self._send_json(200, None)
                return
            if parsed.path.startswith("/v1/playlists/") and parsed.path.endswith("/images"):
                pl_id = parsed.path.split("/")[3]
                length = int(self.headers.get("Content-Length", "0"))
                state.uploaded_covers[pl_id] = self.rfile.read(length) if length else b""
                self._send_json(202, None)
                return
            if parsed.path.startswith("/v1/playlists/") and parsed.path.endswith("/items"):
                pl_id = parsed.path.split("/")[3]
                body = self._read_json()
                state.replaced_playlist_items[pl_id] = list(body.get("uris") or [])
                self._send_json(200, {"snapshot_id": "snap_replaced"})
                return
            self._send_json(404, {"error": {"status": 404, "message": "Unknown PUT"}})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    base_holder["url"] = base_url
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"{base_url}/v1"


class TestLocalesAndHelpers(unittest.TestCase):
    def test_locales_have_matching_keys(self) -> None:
        catalogs = {}
        for code in SUPPORTED_LANGUAGES:
            with (LOCALES_DIR / f"{code}.json").open("r", encoding="utf-8") as fh:
                catalogs[code] = json.load(fh)
        en_keys = set(catalogs["en"].keys())
        for code, data in catalogs.items():
            self.assertEqual(set(data.keys()), en_keys, f"Key mismatch in locale '{code}'")
            for k, v in data.items():
                self.assertTrue(isinstance(v, str) and len(v) > 0, f"Empty key {code}.{k}")

    def test_pkce_and_authorize_url(self) -> None:
        verifier, challenge = generate_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertLessEqual(len(verifier), 128)
        self.assertNotIn("=", challenge)

        redirect = default_redirect_uri(8888)
        self.assertEqual(redirect, "http://127.0.0.1:8888/callback")
        url = build_authorize_url("my_client", "playlist-read-private", challenge, "st123", redirect)
        self.assertIn("127.0.0.1", url)
        self.assertNotIn("localhost", url)
        self.assertIn("show_dialog=true", url)
        self.assertIn("code_challenge_method=S256", url)

    def test_sanitize_description_and_uri_check(self) -> None:
        self.assertEqual(sanitize_description("Hello\r\nWorld &amp; Friends"), "Hello World & Friends")
        self.assertEqual(len(sanitize_description("x" * 500)), 300)
        self.assertTrue(is_transferable_uri("spotify:track:abc"))
        self.assertTrue(is_transferable_uri("spotify:episode:xyz"))
        self.assertFalse(is_transferable_uri("spotify:local:a:b:c:1"))
        self.assertFalse(is_transferable_uri(None))

    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / ".config.json"
            save_config({"client_id": "abc123", "language": "uk", "port": 9999}, path=cfg_path)
            loaded = load_config(path=cfg_path)
            self.assertEqual(loaded["client_id"], "abc123")
            self.assertEqual(loaded["language"], "uk")
            self.assertEqual(loaded["port"], 9999)

    def test_oauth_pkce_callback_on_server(self) -> None:
        import urllib.request
        from unittest.mock import patch

        fake_token = TokenData(access_token="ACCESS_XYZ", refresh_token="REFRESH_XYZ")
        with patch.object(web_app, "load_quick_list", return_value=[]), patch.object(
            web_app, "save_config"
        ), patch.object(web_app, "exchange_code_for_token", return_value=fake_token) as mock_ex, patch.object(
            web_app.SpotifyClient,
            "get_current_user",
            return_value={"id": "u1", "display_name": "Tester"},
        ), patch.object(web_app.AppState, "load_playlists_async"):
            srv, st, base = web_app.create_server(lang="en", port=0)
            st.cfg["client_id"] = "cid_test"
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                info = st.start_auth(role="source", open_browser=False)
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(info["auth_url"]).query)
                cb_url = f"{base}/callback?code=AUTH_CODE_123&state={qs['state'][0]}"
                with urllib.request.urlopen(cb_url, timeout=5) as resp:
                    html_body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("Connected to SpotShift", html_body)
                mock_ex.assert_called_once()
                self.assertEqual(st.source_user["id"], "u1")
            finally:
                srv.shutdown()
                srv.server_close()


class TestEndToEndTransfer(unittest.TestCase):
    def setUp(self) -> None:
        self.state = MockSpotifyState()
        self.server, self.api_base = start_mock_spotify_server(self.state)
        self.source = SpotifyClient(
            client_id="cid",
            token=TokenData(access_token="SRC_TOKEN"),
            api_base=self.api_base,
            sleep_fn=lambda _s: None,
        )
        self.target = SpotifyClient(
            client_id="cid",
            token=TokenData(access_token="TGT_TOKEN"),
            api_base=self.api_base,
            sleep_fn=lambda _s: None,
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_direct_transfer_playlists_and_liked_songs(self) -> None:
        tr = Translator("ru")
        logs: List[str] = []

        playlists = self.source.get_playlists()
        self.assertEqual(len(playlists), 3)
        self.assertTrue(playlists[0].is_owned_by_user)
        self.assertFalse(playlists[2].is_owned_by_user)

        stats = transfer_direct(
            source=self.source,
            target=self.target,
            playlists=playlists,
            options=TransferOptions(
                include_liked_songs=True,
                merge_existing=True,
                deduplicate_by_title=True,
                preserve_visibility=True,
            ),
            tr=tr,
            log=logs.append,
        )

        # pl_big created as OWN playlist (ignored foreign_road_trip!) with 125 valid tracks (2 local/null skipped)
        # pl_dup smart-merged into owned existing_pl: skipped 2 title duplicates, added 1 brand-new song
        # pl_editorial failed with 403
        self.assertEqual(stats.playlists_transferred, 1)
        self.assertEqual(stats.playlists_merged, 1)
        self.assertEqual(stats.playlists_up_to_date, 0)
        self.assertEqual(stats.tracks_added, 126)
        self.assertEqual(stats.duplicates_skipped, 2)
        self.assertEqual(stats.local_skipped, 2)
        self.assertEqual(stats.errors, 1)

        # Verify own playlist created (not merged into foreign_road_trip) and merged track added to existing_pl
        self.assertEqual(len(self.state.created_playlists), 1)
        self.assertEqual(self.state.created_playlists[0]["name"], "Road Trip")
        self.assertEqual(self.state.created_playlists[0]["description"], "Line 1 Line 2 & Chill")
        self.assertEqual(self.state.added_playlist_items.get("existing_pl"), ["spotify:track:brand_new_song"])
        self.assertEqual(self.state.playlist_batches, [100, 25, 1])

        # Verify Liked Songs: 45 total - 1 already saved = 44 saved in batches of 40 + 4, oldest first
        self.assertEqual(stats.liked_skipped, 1)
        self.assertEqual(stats.liked_added, 44)
        # Mock returns 404 for /v1/me/tracks, so fallback saves 1-by-1 via /v1/me/library preserving exact order!
        self.assertEqual(len(self.state.library_batches), 44)
        self.assertTrue(all(b == 1 for b in self.state.library_batches))
        self.assertEqual(self.state.saved_library_uris[0], "spotify:track:liked_044")
        self.assertEqual(self.state.saved_library_uris[-1], "spotify:track:liked_000")
        self.assertNotIn("spotify:track:liked_001", self.state.saved_library_uris)

    def test_two_same_name_playlists_merge_without_title_duplicates(self) -> None:
        tr = Translator("ru")
        logs: List[str] = []
        raw_backup = {
            "playlists": [
                {
                    "name": "Workout",
                    "description": "Part 1",
                    "public": False,
                    "items": [
                        {"uri": "spotify:track:w1", "name": "Группа крови", "artists": ["Кино"]},
                        {"uri": "spotify:track:w2", "name": "Numb", "artists": ["Linkin Park"]},
                    ],
                },
                {
                    "name": "Workout",
                    "description": "Part 2",
                    "public": False,
                    "items": [
                        {
                            "uri": "spotify:track:w1_alt",
                            "name": "Группа крови (Remastered)",
                            "artists": ["Кино"],
                        },
                        {
                            "uri": "spotify:track:w2_other",
                            "name": "Numb",
                            "artists": ["Marshmello"],
                        },
                        {"uri": "spotify:track:w3", "name": "Believer", "artists": ["Imagine Dragons"]},
                    ],
                },
            ],
            "liked_songs": [],
        }

        stats = import_from_data(
            target=self.target,
            raw_data=raw_backup,
            options=TransferOptions(merge_existing=True, deduplicate_by_title=True),
            tr=tr,
            log=logs.append,
        )

        self.assertEqual(stats.playlists_transferred, 1)
        self.assertEqual(stats.playlists_merged, 1)
        self.assertEqual(stats.duplicates_skipped, 1)
        self.assertEqual(stats.tracks_added, 4)
        self.assertEqual(len(self.state.created_playlists), 1)
        new_id = self.state.created_playlists[0]["id"]
        self.assertEqual(
            self.state.added_playlist_items[new_id],
            [
                "spotify:track:w1",
                "spotify:track:w2",
                "spotify:track:w2_other",
                "spotify:track:w3",
            ],
        )

    def test_covers_full_library_preview_dedup_and_skipped_report(self) -> None:
        from app.spotify import PlaylistSummary

        tr = Translator("ru")
        logs: List[str] = []
        playlists = self.source.get_playlists()
        opts = TransferOptions(
            include_liked_songs=True,
            include_followed_artists=True,
            include_saved_albums=True,
            include_saved_shows=True,
            transfer_covers=True,
            merge_existing=True,
            deduplicate_by_title=True,
        )

        # 1. Dry-run preview must NOT write anything to target
        report = preview_transfer(self.source, self.target, playlists, opts, tr, logs.append)
        self.assertEqual(len(self.state.created_playlists), 0)
        self.assertEqual(len(self.state.saved_library_uris), 0)
        self.assertEqual(report["totals"]["create"], 1)
        self.assertEqual(report["totals"]["merge"], 1)
        self.assertEqual(report["totals"]["covers"], 1)
        self.assertEqual(report["totals"]["tracks_to_add"], 126)
        self.assertEqual(report["totals"]["duplicates"], 2)
        self.assertEqual(report["totals"]["local_skipped"], 2)
        self.assertEqual(report["library"]["followed_artists"], 2)
        self.assertEqual(report["library"]["saved_albums"], 1)
        self.assertEqual(report["library"]["saved_shows"], 1)

        # 2. Full transfer with covers + artists + albums + shows + skipped report
        stats = transfer_direct(self.source, self.target, playlists, opts, tr, logs.append)
        self.assertEqual(stats.covers_transferred, 1)
        self.assertIn("created_1", self.state.uploaded_covers)
        self.assertEqual(stats.artists_added, 1)  # art_1 skipped (already followed), art_2 added
        self.assertEqual(stats.albums_added, 1)
        self.assertEqual(stats.shows_added, 1)
        self.assertEqual(len(stats.skipped_items), 2)
        self.assertIn("Local", skipped_items_to_txt(stats.skipped_items))
        self.assertIn("local_file", skipped_items_to_csv(stats.skipped_items))

        # 3. Duplicate cleaner inside one account
        dup_pl = PlaylistSummary(
            id="pl_with_dupes",
            name="Messy Mix",
            description="",
            public=False,
            collaborative=False,
            owner_id="new_user",
            owner_name="New Account",
            total_items=4,
            is_owned_by_user=True,
        )
        scan = scan_playlist_duplicates(self.target, [dup_pl], match_by_title=True, tr=tr, log=logs.append)
        self.assertEqual(len(scan), 1)
        self.assertEqual(scan[0]["duplicate_count"], 2)
        self.assertEqual(scan[0]["unique_count"], 2)

        cleaned = clean_playlist_duplicates(self.target, "pl_with_dupes", "Messy Mix", True, tr, logs.append)
        self.assertEqual(cleaned["removed"], 2)
        self.assertEqual(self.state.replaced_playlist_items["pl_with_dupes"], ["spotify:track:d1", "spotify:track:d3"])

    def test_title_normalization_and_fingerprint_set(self) -> None:
        self.assertEqual(normalize_track_title("Song Name - 2020 Remaster"), "song name")
        self.assertEqual(normalize_track_title("Песня (Remastered)"), "песня")
        self.assertEqual(normalize_track_title("Track (Acoustic)"), "track acoustic")

        fp = TrackFingerprintSet(match_by_title=True)
        fp.add(MediaItem(uri="spotify:track:1", name="Home", artists=["Three Days Grace"]))
        # Same song, different URI + Deluxe tag -> duplicate
        self.assertTrue(
            fp.contains(MediaItem(uri="spotify:track:2", name="Home (Deluxe Edition)", artists=["Three Days Grace"]))
        )
        # Same title, different artist -> NOT duplicate
        self.assertFalse(
            fp.contains(MediaItem(uri="spotify:track:3", name="Home", artists=["Edward Sharpe"]))
        )
        # Same title, no artist info -> treated as duplicate
        self.assertTrue(fp.contains(MediaItem(uri="spotify:track:4", name="home", artists=[])))

    def test_json_export_and_import_roundtrip(self) -> None:
        tr = Translator("uk")
        logs: List[str] = []
        playlists = [p for p in self.source.get_playlists() if p.id == "pl_big"]

        payload = build_export_payload(
            source=self.source,
            playlists=playlists,
            include_liked=True,
            tr=tr,
            log=logs.append,
        )
        self.assertEqual(len(payload["playlists"]), 1)
        self.assertEqual(len(payload["playlists"][0]["items"]), 125)
        self.assertEqual(len(payload["liked_songs"]), 45)

        stats = import_from_data(
            target=self.target,
            raw_data=payload,
            options=TransferOptions(include_liked_songs=True, merge_existing=True, deduplicate_by_title=True),
            tr=tr,
            log=logs.append,
        )
        self.assertEqual(stats.playlists_transferred, 1)
        self.assertEqual(stats.tracks_added, 125)
        self.assertEqual(stats.liked_added, 44)
        self.assertEqual(stats.errors, 0)


class TestNoDevModeAndGdpr(unittest.TestCase):
    def test_extract_playlist_links(self) -> None:
        raw = """
        https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc123
        https://open.spotify.com/intl-ru/playlist/37i9dQZF1DXcBWIGoYBM5M
        spotify:playlist:1234567890abcdefghij
        not a link https://example.com/playlist/123
        """
        links = extract_playlist_links(raw)
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0][0], "37i9dQZF1DXcBWIGoYBM5M")
        self.assertEqual(links[1][0], "1234567890abcdefghij")

    def test_parse_spotify_gdpr_playlist1_and_library_and_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pl_path = Path(tmp) / "Playlist1.json"
            pl_path.write_text(
                json.dumps(
                    {
                        "playlists": [
                            {
                                "name": "GDPR Mix",
                                "description": "From archive",
                                "items": [
                                    {
                                        "track": {
                                            "trackName": "Song One",
                                            "artistName": "Artist One",
                                            "albumName": "Album One",
                                            "trackUri": "spotify:track:gdpr001",
                                        },
                                        "episode": None,
                                        "addedDate": "2026-01-10",
                                    },
                                    {
                                        "track": None,
                                        "episode": {
                                            "episodeName": "Ep 1",
                                            "showName": "Podcast",
                                            "episodeUri": "spotify:episode:ep001",
                                        },
                                        "addedDate": "2026-01-11",
                                    },
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            parsed_pl = parse_any_spotify_json(pl_path)
            self.assertEqual(parsed_pl["format"], "spotify_playlists_gdpr")
            self.assertEqual(len(parsed_pl["playlists"]), 1)
            self.assertEqual(len(parsed_pl["playlists"][0]["items"]), 2)

            lib_path = Path(tmp) / "YourLibrary.json"
            lib_path.write_text(
                json.dumps(
                    {
                        "tracks": [
                            {
                                "artist": "Fav Band",
                                "album": "Fav Album",
                                "track": "Fav Song",
                                "uri": "spotify:track:lib001",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            parsed_lib = parse_any_spotify_json(lib_path)
            self.assertEqual(parsed_lib["format"], "spotify_library_gdpr")
            self.assertEqual(len(parsed_lib["liked_songs"]), 1)
            self.assertEqual(parsed_lib["liked_songs"][0]["uri"], "spotify:track:lib001")

            csv_text, csv_cnt = parsed_to_csv_string(parsed_pl)
            txt_text, txt_cnt = parsed_to_txt_string(parsed_pl)
            self.assertEqual(csv_cnt, 2)
            self.assertEqual(txt_cnt, 2)
            self.assertIn("Song One", csv_text)
            self.assertIn("https://open.spotify.com/track/gdpr001", txt_text)

    def test_quick_list_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "quick.json"
            entries = [
                QuickPlaylistEntry("pl1234567890", "Gym", "https://open.spotify.com/playlist/pl1234567890", True)
            ]
            save_quick_list(entries, path=p)
            loaded = load_quick_list(path=p)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].title, "Gym")
            self.assertTrue(loaded[0].done)
            self.assertEqual(loaded[0].app_uri, "spotify:playlist:pl1234567890")


class TestWebAppBackend(unittest.TestCase):
    def test_centered_window_rect(self) -> None:
        x, y, w, h = web_app.compute_centered_window_rect((0, 0, 1536, 816))
        self.assertEqual((w, h), (1240, 768))
        self.assertEqual(x, (1536 - 1240) // 2)
        self.assertEqual(y, (816 - 768) // 2)

    def test_closing_instance_triggers_clean_restart(self) -> None:
        from unittest.mock import patch

        with patch.object(web_app, "load_quick_list", return_value=[]):
            srv, st, _base = web_app.create_server(lang="en", port=0)
            port = st.port
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                self.assertEqual(web_app._check_existing_instance(port), "alive")
                st.close_requested_at = 1.0
                # Health check sees closing state, returns 'closing', and forces old server shutdown
                self.assertEqual(web_app._check_existing_instance(port), "closing")
                th.join(timeout=3)
                self.assertFalse(th.is_alive())
            finally:
                srv.shutdown()
                srv.server_close()

    def test_web_app_assets_api_and_csrf(self) -> None:
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        with patch.object(web_app, "load_quick_list", return_value=[]), patch.object(
            web_app, "save_quick_list"
        ), patch.object(web_app, "save_config"), patch.object(
            web_app,
            "fetch_playlist_oembed",
            return_value={"title": "Demo Mix", "thumbnail_url": "https://img.example/1.jpg"},
        ):
            server, _state, base = web_app.create_server(lang="ru", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # Static UI assets
                for path, expected in (
                    ("/", "SpotShift"),
                    ("/styles.css", "--bg-canvas"),
                    ("/app.js", "X-SpotShift-Client"),
                ):
                    with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn(expected, resp.read().decode("utf-8"))

                # Health & State (initial with strings=1, then lightweight unchanged poll)
                with urllib.request.urlopen(f"{base}/api/state?strings=1", timeout=5) as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(st["config"]["language"], "ru")
                    self.assertIn("strings", st)
                    ver = st["version"]

                with urllib.request.urlopen(f"{base}/api/state?since={ver}", timeout=5) as resp:
                    unchanged = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(unchanged.get("unchanged"))
                    self.assertEqual(unchanged["version"], ver)

                # Host header DNS-rebinding block
                req_bad_host = urllib.request.Request(
                    f"{base}/api/health",
                    headers={"Host": "evil.example.com"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_host:
                    urllib.request.urlopen(req_bad_host, timeout=5)
                self.assertEqual(ctx_host.exception.code, 403)

                # CSRF block without custom header
                req_no_hdr = urllib.request.Request(
                    f"{base}/api/config",
                    data=json.dumps({"language": "uk"}).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_no_hdr, timeout=5)
                self.assertEqual(ctx.exception.code, 403)

                # Switch language to Ukrainian with header
                def post_api(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        method="POST",
                        headers={"Content-Type": "application/json", "X-SpotShift-Client": "1"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return json.loads(r.read().decode("utf-8"))

                # /api/open blocks non-Spotify URLs
                with patch.object(web_app.webbrowser, "open") as mock_open:
                    post_api("/api/open", {"target": "https://evil.example.com/phish"})
                    mock_open.assert_not_called()
                    post_api("/api/open", {"target": "https://developer.spotify.com/dashboard"})
                    mock_open.assert_called_once()

                for theme in ("auto", "winter", "spring", "summer", "autumn", "neon"):
                    updated = post_api("/api/config", {"language": "uk", "theme": theme, "client_id": "test_cid"})
                    self.assertEqual(updated["config"]["theme"], theme)
                self.assertEqual(updated["config"]["language"], "uk")
                self.assertEqual(updated["strings"]["nav_guide"], "Інструкція")

                # Quick links add & toggle
                added = post_api(
                    "/api/quick/add",
                    {"text": "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"},
                )
                self.assertEqual(added["added"], 1)
                toggled = post_api(
                    "/api/quick/toggle",
                    {"playlist_id": "37i9dQZF1DXcBWIGoYBM5M", "done": True},
                )
                self.assertTrue(toggled["state"]["quick_entries"][0]["done"])

                # GDPR parse + CSV download
                gdpr_json = json.dumps(
                    {
                        "tracks": [
                            {
                                "artist": "Okean Elzy",
                                "album": "Zemlia",
                                "track": "Obiymy",
                                "uri": "spotify:track:gdpr123",
                            }
                        ]
                    }
                )
                parsed = post_api("/api/gdpr/parse", {"filename": "YourLibrary.json", "content": gdpr_json})
                self.assertEqual(parsed["summary"]["liked"], 1)

                with urllib.request.urlopen(f"{base}/api/gdpr/download?fmt=csv", timeout=5) as resp:
                    csv_text = resp.read().decode("utf-8-sig")
                    self.assertIn("Obiymy", csv_text)

                # Account disconnect clears tokens, user, and playlists cleanly
                _state.source_user = {"id": "old_u", "display_name": "Old"}
                _state.target_user = {"id": "new_u", "display_name": "New"}
                _state.source_client = SpotifyClient("cid", TokenData("T1"))
                _state.target_client = SpotifyClient("cid", TokenData("T2"))
                disc_src = post_api("/api/auth/disconnect", {"role": "source"})
                self.assertIsNone(disc_src["state"]["source_user"])
                self.assertIsNotNone(disc_src["state"]["target_user"])
                self.assertIsNone(_state.source_client)
                disc_tgt = post_api("/api/auth/disconnect", {"role": "target"})
                self.assertIsNone(disc_tgt["state"]["target_user"])
                self.assertIsNone(_state.target_client)
            finally:
                server.shutdown()
                server.server_close()

    def test_detect_season_theme(self) -> None:
        from app.spotify import detect_season_theme

        for m in (12, 1, 2):
            self.assertEqual(detect_season_theme(m), "winter")
        for m in (3, 4, 5):
            self.assertEqual(detect_season_theme(m), "spring")
        for m in (6, 7, 8):
            self.assertEqual(detect_season_theme(m), "summer")
        for m in (9, 10, 11):
            self.assertEqual(detect_season_theme(m), "autumn")


class TestSecurityHardening(unittest.TestCase):
    def test_bearer_token_origin_and_uri_injection_guards(self) -> None:
        from app.spotify import SpotifyAPIError, download_cover_jpeg_b64, is_library_uri, is_spotify_image_url

        client = SpotifyClient(
            client_id="cid",
            token=TokenData(access_token="SECRET_TOKEN"),
            api_base="https://api.spotify.com/v1",
            sleep_fn=lambda _s: None,
        )
        # Pagination / absolute URL pointing outside Spotify API origin MUST be refused
        with self.assertRaises(SpotifyAPIError) as ctx:
            client.request("GET", "https://evil.example.com/v1/me/playlists")
        self.assertIn("untrusted origin", ctx.exception.message.lower())

        # SSRF protection on cover downloads & image URL validator
        self.assertFalse(is_spotify_image_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(is_spotify_image_url("http://127.0.0.1:8888/api/state"))
        self.assertFalse(is_spotify_image_url("https://i.scdn.co@evil.example.com/x.jpg"))
        self.assertFalse(is_spotify_image_url("https://i.scdn.co:8443/x.jpg"))
        self.assertTrue(is_spotify_image_url("https://i.scdn.co/image/ab67616d0000b2731234"))
        self.assertTrue(is_spotify_image_url("https://image-cdn-ak.spotifycdn.com/image/ab12"))
        self.assertIsNone(download_cover_jpeg_b64("http://127.0.0.1:8888/api/state"))

        # URI validation blocks comma/path/query/newline injection
        self.assertFalse(is_transferable_uri("spotify:track:abc,spotify:track:evil"))
        self.assertFalse(is_transferable_uri("spotify:track:../../me"))
        self.assertFalse(is_library_uri("spotify:artist:123?foo=bar"))
        self.assertFalse(is_library_uri("spotify:track:abc\n"))

    def test_csv_formula_injection_neutralized(self) -> None:
        from app.spotify import SkippedItem

        parsed = {
            "playlists": [
                {
                    "name": "=CMD|' /C calc'!A0",
                    "items": [
                        {
                            "uri": "spotify:track:safe123456",
                            "name": "+1+1",
                            "artists": ["@SUM(A1:A2)"],
                        }
                    ],
                }
            ],
            "liked_songs": [],
        }
        csv_text, rows = parsed_to_csv_string(parsed)
        self.assertEqual(rows, 1)
        self.assertIn("'=CMD|", csv_text)
        self.assertIn("'+1+1", csv_text)
        self.assertIn("'@SUM(A1:A2)", csv_text)

        skipped_csv = skipped_items_to_csv(
            [SkippedItem("=Evil", "-Track", ["@Artist"], "spotify:local:a:b:c:1", "local_file")]
        )
        self.assertIn("'=Evil", skipped_csv)
        self.assertIn("'-Track", skipped_csv)
        self.assertIn("'@Artist", skipped_csv)

    def test_quick_list_tamper_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "quick.json"
            p.write_text(
                json.dumps(
                    [
                        {
                            "playlist_id": "37i9dQZF1DXcBWIGoYBM5M",
                            "title": "Legit",
                            "web_url": "https://evil.example.com/phish",
                            "thumbnail_url": "javascript:alert(1)",
                            "done": False,
                        },
                        {
                            "playlist_id": "../../etc/passwd",
                            "title": "Bad",
                            "web_url": "https://evil.example.com",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            loaded = load_quick_list(path=p)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].web_url, "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")
            self.assertEqual(loaded[0].thumbnail_url, "")

    def test_http_security_headers_cross_origin_and_oauth_state(self) -> None:
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        with patch.object(web_app, "load_quick_list", return_value=[]), patch.object(
            web_app, "save_config"
        ):
            srv, st, base = web_app.create_server(lang="en", port=0)
            st.cfg["client_id"] = "cid_sec_test"
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                # Security headers on root page
                with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                    self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(resp.headers.get("Referrer-Policy"), "no-referrer")
                    csp = resp.headers.get("Content-Security-Policy") or ""
                    self.assertIn("frame-ancestors 'none'", csp)
                    self.assertIn("script-src 'self'", csp)

                # Cross-origin /api/closing DoS blocked
                req_evil_close = urllib.request.Request(
                    f"{base}/api/closing",
                    data=b"{}",
                    method="POST",
                    headers={"Origin": "https://evil.example.com"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_close:
                    urllib.request.urlopen(req_evil_close, timeout=5)
                self.assertEqual(ctx_close.exception.code, 403)
                self.assertIsNone(st.close_requested_at)

                # Cross-site GET /api/state blocked
                req_cross_get = urllib.request.Request(
                    f"{base}/api/state",
                    headers={"Sec-Fetch-Site": "cross-site"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_get:
                    urllib.request.urlopen(req_cross_get, timeout=5)
                self.assertEqual(ctx_get.exception.code, 403)

                # Wrong Host port blocked
                req_bad_port = urllib.request.Request(
                    f"{base}/api/health",
                    headers={"Host": f"127.0.0.1:{st.port + 1}"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_port:
                    urllib.request.urlopen(req_bad_port, timeout=5)
                self.assertEqual(ctx_port.exception.code, 403)

                # Forged /callback?error=... with wrong state MUST NOT cancel active pending_auth
                info = st.start_auth(role="source", open_browser=False)
                self.assertIsNotNone(st.pending_auth)
                with urllib.request.urlopen(f"{base}/callback?error=access_denied&state=WRONG", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertIsNotNone(st.pending_auth)

                # open_external_target rejects URL tricks
                with patch.object(web_app.webbrowser, "open") as mock_open:
                    for bad in (
                        "https://open.spotify.com@evil.example.com/x",
                        "https://open.spotify.com:8443/playlist/123",
                        "https://open.spotify.com/playlist/123\r\nX-Injected: 1",
                        "javascript:alert(1)",
                        "file:///C:/Windows/win.ini",
                    ):
                        web_app.open_external_target(bad)
                    mock_open.assert_not_called()

                # Invalid Client ID format rejected
                req_bad_cid = urllib.request.Request(
                    f"{base}/api/config",
                    data=json.dumps({"client_id": "abc def\n"}).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json", "X-SpotShift-Client": "1"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_cid:
                    urllib.request.urlopen(req_bad_cid, timeout=5)
                self.assertEqual(ctx_cid.exception.code, 400)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
