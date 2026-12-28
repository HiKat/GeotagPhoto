import io
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import requests
from PIL import Image

from app_metadata import APP_USER_AGENT, OSM_TILE_URL
from map_tiles import (
    DEFAULT_CACHE_SECONDS,
    PolicyCompliantMapView,
    TileHttpClient,
    TileRequestError,
    validate_tile_server_url,
)


class FakeResponse:
    def __init__(self, status_code, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.closed = False

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError("予期しないHTTP要求です")
        return self.responses.pop(0)


def make_png_bytes():
    output = io.BytesIO()
    Image.new("RGB", (1, 1), (12, 34, 56)).save(output, format="PNG")
    return output.getvalue()


class TileHttpClientTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self.temp_dir.name) / "tile-cache.sqlite3"
        self.png = make_png_bytes()

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_client(self, session, now=lambda: 1000.0, **kwargs):
        return TileHttpClient(
            self.cache_path,
            session_factory=lambda: session,
            now=now,
            **kwargs,
        )

    def test_sends_app_user_agent_without_no_cache_headers(self):
        response = FakeResponse(
            200,
            self.png,
            {
                "Content-Type": "image/png",
                "Cache-Control": "public, max-age=600",
            },
        )
        session = FakeSession([response])
        client = self.make_client(session)

        result = client.fetch_tile(OSM_TILE_URL, 13, 7274, 3225)

        self.assertEqual(self.png, result)
        self.assertEqual(1, len(session.calls))
        _, request = session.calls[0]
        self.assertEqual(APP_USER_AGENT, request["headers"]["User-Agent"])
        self.assertNotIn("Cache-Control", request["headers"])
        self.assertNotIn("Pragma", request["headers"])
        self.assertEqual((5.0, 15.0), request["timeout"])
        self.assertTrue(response.closed)

    def test_fresh_cache_prevents_a_second_request(self):
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    self.png,
                    {
                        "Content-Type": "image/png",
                        "Cache-Control": "max-age=600",
                    },
                )
            ]
        )
        client = self.make_client(session)

        first = client.fetch_tile(OSM_TILE_URL, 13, 1, 2)
        second = client.fetch_tile(OSM_TILE_URL, 13, 1, 2)

        self.assertEqual(first, second)
        self.assertEqual(1, len(session.calls))

    def test_missing_cache_headers_uses_seven_day_fallback(self):
        session = FakeSession(
            [FakeResponse(200, self.png, {"Content-Type": "image/png"})]
        )
        client = self.make_client(session)

        client.fetch_tile(OSM_TILE_URL, 13, 10, 20)
        url = OSM_TILE_URL.format(z=13, x=10, y=20)
        cached = client.cache.get(url)

        self.assertIsNotNone(cached)
        self.assertEqual(1000.0 + DEFAULT_CACHE_SECONDS, cached.expires_at)

    def test_expires_header_is_honored(self):
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    self.png,
                    {
                        "Content-Type": "image/png",
                        "Expires": "Thu, 01 Jan 1970 00:20:00 GMT",
                    },
                )
            ]
        )
        client = self.make_client(session)

        client.fetch_tile(OSM_TILE_URL, 13, 11, 21)
        url = OSM_TILE_URL.format(z=13, x=11, y=21)

        self.assertEqual(1200.0, client.cache.get(url).expires_at)

    def test_no_store_response_removes_an_existing_cache_entry(self):
        current_time = [1000.0]
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    self.png,
                    {
                        "Content-Type": "image/png",
                        "Cache-Control": "max-age=0",
                    },
                ),
                FakeResponse(
                    200,
                    self.png,
                    {
                        "Content-Type": "image/png",
                        "Cache-Control": "no-store",
                    },
                ),
            ]
        )
        client = self.make_client(session, now=lambda: current_time[0])
        client.fetch_tile(OSM_TILE_URL, 13, 12, 22)
        current_time[0] = 1001.0

        client.fetch_tile(OSM_TILE_URL, 13, 12, 22)
        url = OSM_TILE_URL.format(z=13, x=12, y=22)

        self.assertIsNone(client.cache.get(url))

    def test_expired_cache_uses_conditional_request_and_304(self):
        current_time = [1000.0]
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    self.png,
                    {
                        "Content-Type": "image/png",
                        "Cache-Control": "max-age=1",
                        "ETag": '"tile-v1"',
                        "Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT",
                    },
                ),
                FakeResponse(304, headers={"Cache-Control": "max-age=120"}),
            ]
        )
        client = self.make_client(session, now=lambda: current_time[0])
        client.fetch_tile(OSM_TILE_URL, 13, 30, 40)
        current_time[0] = 1002.0

        result = client.fetch_tile(OSM_TILE_URL, 13, 30, 40)

        self.assertEqual(self.png, result)
        _, request = session.calls[1]
        self.assertEqual('"tile-v1"', request["headers"]["If-None-Match"])
        self.assertEqual(
            "Wed, 21 Oct 2015 07:28:00 GMT",
            request["headers"]["If-Modified-Since"],
        )
        url = OSM_TILE_URL.format(z=13, x=30, y=40)
        self.assertEqual(1122.0, client.cache.get(url).expires_at)

    def test_http_errors_are_raised_and_not_cached(self):
        for status_code in (403, 429, 500):
            with self.subTest(status_code=status_code):
                cache_path = Path(self.temp_dir.name) / f"{status_code}.sqlite3"
                session = FakeSession(
                    [
                        FakeResponse(
                            status_code,
                            self.png,
                            {"Content-Type": "image/png"},
                        )
                    ]
                )
                client = TileHttpClient(
                    cache_path,
                    session_factory=lambda: session,
                    now=lambda: 1000.0,
                )

                with self.assertRaises(TileRequestError) as raised:
                    client.fetch_tile(OSM_TILE_URL, 13, status_code, 1)

                self.assertEqual(status_code, raised.exception.status_code)
                url = OSM_TILE_URL.format(z=13, x=status_code, y=1)
                self.assertIsNone(client.cache.get(url))

    def test_non_image_response_is_rejected_and_not_cached(self):
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    b"access blocked",
                    {"Content-Type": "text/plain"},
                )
            ]
        )
        client = self.make_client(session)

        with self.assertRaisesRegex(TileRequestError, "画像ではない応答"):
            client.fetch_tile(OSM_TILE_URL, 13, 50, 60)

        url = OSM_TILE_URL.format(z=13, x=50, y=60)
        self.assertIsNone(client.cache.get(url))

    def test_timeout_is_reported_without_caching(self):
        session = mock.Mock()
        session.get.side_effect = requests.Timeout("タイムアウト")
        client = self.make_client(session)
        with self.assertRaises(TileRequestError) as raised:
            client.fetch_tile(OSM_TILE_URL, 13, 50, 60)
        self.assertIn("タイムアウト", raised.exception.user_message())
        self.assertIsNone(client.cache.get(raised.exception.url))

    def test_expired_tile_is_not_silently_used_after_server_error(self):
        current_time = [1000.0]
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    self.png,
                    {
                        "Content-Type": "image/png",
                        "Cache-Control": "max-age=0",
                    },
                ),
                FakeResponse(500, b"error", {"Content-Type": "text/plain"}),
            ]
        )
        client = self.make_client(session, now=lambda: current_time[0])
        client.fetch_tile(OSM_TILE_URL, 13, 70, 80)
        current_time[0] = 1001.0

        with self.assertRaises(TileRequestError) as raised:
            client.fetch_tile(OSM_TILE_URL, 13, 70, 80)

        self.assertEqual(500, raised.exception.status_code)


class ConcurrencySession:
    def __init__(self, image_data):
        self.image_data = image_data
        self.active = 0
        self.maximum_active = 0
        self.lock = threading.Lock()

    def get(self, url, **kwargs):
        del url, kwargs
        with self.lock:
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
        time.sleep(0.05)
        with self.lock:
            self.active -= 1
        return FakeResponse(
            200,
            self.image_data,
            {
                "Content-Type": "image/png",
                "Cache-Control": "max-age=600",
            },
        )


class TileConcurrencyTests(unittest.TestCase):
    def test_limits_parallel_requests_to_four(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            shared_session = ConcurrencySession(make_png_bytes())
            client = TileHttpClient(
                Path(temp_dir) / "cache.sqlite3",
                max_concurrency=4,
                session_factory=lambda: shared_session,
            )
            with ThreadPoolExecutor(max_workers=8) as executor:
                results = list(
                    executor.map(
                        lambda x: client.fetch_tile(OSM_TILE_URL, 13, x, 1),
                        range(8),
                    )
                )

        self.assertEqual(8, len(results))
        self.assertLessEqual(shared_session.maximum_active, 4)
        self.assertGreater(shared_session.maximum_active, 1)


class TileUrlValidationTests(unittest.TestCase):
    def test_official_osm_url_must_be_exact(self):
        self.assertEqual(OSM_TILE_URL, validate_tile_server_url(OSM_TILE_URL))
        with self.assertRaisesRegex(ValueError, "OpenStreetMap標準タイル"):
            validate_tile_server_url(
                "https://a.tile.openstreetmap.org/{z}/{x}/{y}.png"
            )

    def test_custom_provider_remains_supported(self):
        custom = "https://maps.example.test/{z}/{x}/{y}.png?key=test"
        self.assertEqual(custom, validate_tile_server_url(custom))

    def test_all_coordinate_placeholders_are_required(self):
        with self.assertRaisesRegex(ValueError, r"\{z\}、\{x\}、\{y\}"):
            validate_tile_server_url("https://maps.example.test/{z}/{x}.png")


class VisibleTileTests(unittest.TestCase):
    def test_only_current_viewport_is_considered_visible(self):
        widget = object.__new__(PolicyCompliantMapView)
        widget.zoom = 13
        widget.upper_left_tile_pos = (100.2, 200.4)
        widget.lower_right_tile_pos = (103.1, 203.8)

        self.assertTrue(widget._is_visible_tile(13, 100, 200))
        self.assertTrue(widget._is_visible_tile(13, 103, 203))
        self.assertFalse(widget._is_visible_tile(13, 99, 200))
        self.assertFalse(widget._is_visible_tile(13, 104, 203))
        self.assertFalse(widget._is_visible_tile(12, 100, 200))

    def test_library_prefetch_override_returns_without_work(self):
        widget = object.__new__(PolicyCompliantMapView)
        self.assertIsNone(widget.pre_cache())


if __name__ == "__main__":
    unittest.main()
