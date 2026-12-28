"""地図の通信とTk描画のスレッド境界をGUIなしで確認する。"""

import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from app_metadata import OSM_TILE_URL
from map_tiles import (
    MAX_MEMORY_TILES,
    PolicyCompliantMapView,
    TileFetchResult,
    TileHttpClient,
    TileRequestError,
)
from test_map_tiles import FakeResponse, FakeSession, make_png_bytes


def make_widget():
    widget = object.__new__(PolicyCompliantMapView)
    widget.running = True
    widget._tile_requests_enabled = True
    widget._view_generation = 1
    widget._worker_slots = threading.BoundedSemaphore(4)
    widget._fetch_tasks = queue.Queue()
    widget._fetch_results = queue.Queue()
    widget._pending_requests = {}
    widget._error_lock = threading.Lock()
    widget._reported_error_fingerprints = set()
    widget._on_tile_error = mock.Mock()
    widget._on_tiles_recovered = mock.Mock()
    widget._tile_client = mock.Mock()
    widget._tile_client.is_fresh.return_value = True
    widget.tile_server = OSM_TILE_URL
    widget.zoom = 13
    widget.upper_left_tile_pos = (100, 200)
    widget.lower_right_tile_pos = (103, 203)
    widget.tile_image_cache = {}
    widget.empty_tile_image = object()
    widget.not_loaded_tile_image = object()
    widget.image_load_queue_tasks = []
    widget.canvas_tile_array = []
    widget.after = mock.Mock()
    widget._make_tile_photo = mock.Mock(return_value=object())
    return widget


def add_tile(widget, position):
    tile = mock.Mock()
    tile.tile_name_position = position[1:]
    tile.image = widget.not_loaded_tile_image
    tile.set_image.side_effect = lambda image: setattr(tile, "image", image)
    widget.canvas_tile_array.append([tile])
    widget.image_load_queue_tasks.append((position, tile))
    return tile


class MapWidgetCacheTests(unittest.TestCase):
    """同じ地図へ戻る操作を、実際のSQLiteと模擬HTTPで再現する。"""

    position = (13, 100, 200)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = 1000.0
        self.session = FakeSession([])
        self.widget = make_widget()
        self.widget._tile_client = TileHttpClient(
            Path(directory.name) / "tiles.sqlite3",
            session_factory=lambda: self.session,
            now=lambda: self.now,
        )
        worker = threading.Thread(target=self.widget.load_images_background, daemon=True)
        worker.start()
        self.addCleanup(self.stop_worker, worker)

    def stop_worker(self, worker):
        self.widget.running = False
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())

    def visit(self, response):
        widget = self.widget
        widget.canvas_tile_array.clear()
        self.session.responses.append(response)
        tile = add_tile(widget, self.position)
        widget.update_canvas_tile_images()
        self.assertTrue(widget._pending_requests, "空白または期限切れの画像が再利用されました")
        result = widget._fetch_results.get(timeout=2)
        widget._fetch_results.put(result)
        widget.update_canvas_tile_images()
        self.assertFalse(self.session.responses)
        return tile.image

    def image_response(self, cache_control):
        return FakeResponse(200, make_png_bytes(), {
            "Content-Type": "image/png", "Cache-Control": cache_control, "ETag": '"v1"'
        })

    def test_memory_hit_until_expiry_then_revalidate_and_refresh(self):
        first = self.visit(self.image_response("max-age=5"))
        self.now += 4
        self.assertIs(self.widget.get_tile_image_from_cache(*self.position), first)
        self.assertEqual(1, len(self.session.calls))
        self.now += 1
        refreshed = self.visit(FakeResponse(304, headers={"Cache-Control": "max-age=30"}))
        self.assertEqual('"v1"', self.session.calls[1][1]["headers"]["If-None-Match"])
        self.now += 29
        self.assertIs(self.widget.get_tile_image_from_cache(*self.position), refreshed)
        self.now += 1
        self.assertIs(self.widget.get_tile_image_from_cache(*self.position), False)

    def test_no_store_is_displayed_once_without_reuse(self):
        image = self.visit(self.image_response("no-store"))
        self.assertIs(image, self.widget._make_tile_photo.return_value)
        self.assertFalse(self.widget.tile_image_cache)
        self.visit(self.image_response("max-age=60"))
        self.assertNotIn("If-None-Match", self.session.calls[1][1]["headers"])

    def test_no_cache_and_zero_age_always_revalidate(self):
        for directive in ("no-cache", "max-age=0"):
            self.visit(self.image_response(directive))
            self.assertIs(self.widget.get_tile_image_from_cache(*self.position), False)
        self.visit(FakeResponse(304, headers={"Cache-Control": "no-store"}))
        self.assertFalse(self.widget.tile_image_cache)
        for _, request in self.session.calls[1:]:
            self.assertEqual('"v1"', request["headers"]["If-None-Match"])

    def test_revisit_after_403_retries_and_clears_error(self):
        blank = self.visit(FakeResponse(403, make_png_bytes(), {"Content-Type": "image/png"}))
        self.assertIs(blank, self.widget.empty_tile_image)
        self.widget._on_tile_error.assert_called_once()
        self.widget._on_tiles_recovered.assert_not_called()
        image = self.visit(self.image_response("max-age=60"))
        self.assertIs(image, self.widget._make_tile_photo.return_value)
        self.widget._on_tiles_recovered.assert_called_once_with()
        self.assertEqual(2, len(self.session.calls))

    def test_render_failure_does_not_cache_blank_image(self):
        self.widget._make_tile_photo.side_effect = ValueError("描画失敗")
        blank = self.visit(self.image_response("max-age=60"))
        self.assertIs(blank, self.widget.empty_tile_image)
        self.assertFalse(self.widget.tile_image_cache)
        self.widget._on_tile_error.assert_called_once()

    def test_eviction_keeps_disk_cache_usable_after_restart(self):
        widget = self.widget
        for x in range(MAX_MEMORY_TILES):
            widget.tile_image_cache[(10, x, 0)] = (object(), self.now + 10)
        self.visit(self.image_response("max-age=60"))
        self.assertEqual(MAX_MEMORY_TILES, len(widget.tile_image_cache))
        self.assertNotIn((10, 0, 0), widget.tile_image_cache)
        client = TileHttpClient(
            widget._tile_client.cache.database_path,
            session_factory=lambda: self.session,
            now=lambda: self.now,
        )
        result = client.fetch_tile_with_expiry(OSM_TILE_URL, *self.position)
        self.assertEqual(self.now + 60, result.expires_at)
        self.assertEqual(1, len(self.session.calls))


class MapWidgetThreadBoundaryTests(unittest.TestCase):
    def test_dispatches_only_four_current_visible_tiles(self):
        widget = make_widget()
        tiles = [
            add_tile(widget, (13, x, y))
            for x in range(100, 103)
            for y in range(200, 203)
        ]
        outside = add_tile(widget, (13, 99, 199))

        widget.update_canvas_tile_images()

        self.assertEqual(4, widget._fetch_tasks.qsize())
        self.assertEqual(4, len(widget._pending_requests))
        outside.set_image.assert_not_called()
        widget._make_tile_photo.assert_not_called()
        self.assertEqual(5, len(widget.image_load_queue_tasks))
        self.assertTrue(all(not tile.set_image.called for tile in tiles))

    def test_worker_returns_bytes_without_creating_tk_image(self):
        widget = make_widget()
        position = (13, 100, 200)
        tile = add_tile(widget, position)
        token = (1, position, id(tile))
        widget.update_canvas_tile_images()
        task = widget._fetch_tasks.get_nowait()
        self.assertEqual((token, OSM_TILE_URL), task)
        self.assertIs(widget._pending_requests[token], tile)
        widget._fetch_tasks.put(task)

        def fetch(*_args):
            widget.running = False
            return TileFetchResult(b"image bytes", 1200.0)

        widget._tile_client.fetch_tile_with_expiry.side_effect = fetch
        worker = threading.Thread(target=widget.load_images_background)
        worker.start()
        worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        widget._make_tile_photo.assert_not_called()
        tile.set_image.assert_not_called()
        result = widget._fetch_results.get_nowait()
        self.assertEqual((token, OSM_TILE_URL, TileFetchResult(b"image bytes", 1200.0), None), result)

    def test_gui_poll_creates_and_applies_image(self):
        widget = make_widget()
        position = (13, 100, 200)
        tile = add_tile(widget, position)
        widget.image_load_queue_tasks.clear()
        token = (1, position, id(tile))
        widget._pending_requests[token] = tile
        widget._fetch_results.put(
            (token, OSM_TILE_URL, TileFetchResult(b"image bytes", 1200.0), None)
        )

        widget.update_canvas_tile_images()

        widget._make_tile_photo.assert_called_once_with(b"image bytes")
        image = widget._make_tile_photo.return_value
        tile.set_image.assert_called_once_with(image)
        self.assertIs(widget.get_tile_image_from_cache(*position), image)
        self.assertFalse(widget._pending_requests)

    def test_old_generation_result_is_ignored_after_zoom_round_trip(self):
        widget = make_widget()
        position = (13, 100, 200)
        tile = add_tile(widget, position)
        widget.image_load_queue_tasks.clear()
        token = (widget._view_generation, position, id(tile))
        widget._pending_requests[token] = tile
        with mock.patch("tkintermapview.TkinterMapView.draw_zoom"):
            for zoom in (14, 13):
                widget.zoom = zoom
                widget.draw_zoom()
        widget._fetch_results.put(
            (token, OSM_TILE_URL, TileFetchResult(b"old image", 1200.0), None)
        )

        widget.update_canvas_tile_images()

        widget._make_tile_photo.assert_not_called()
        tile.set_image.assert_not_called()
        self.assertFalse(widget._pending_requests)

    def test_repositioned_or_removed_canvas_tile_result_is_ignored(self):
        for remove_tile in (False, True):
            with self.subTest(remove_tile=remove_tile):
                widget = make_widget()
                position = (13, 100, 200)
                tile = add_tile(widget, position)
                widget.image_load_queue_tasks.clear()
                token = (1, position, id(tile))
                widget._pending_requests[token] = tile
                if remove_tile:
                    widget.canvas_tile_array.clear()
                else:
                    tile.tile_name_position = (101, 201)
                widget._fetch_results.put(
                    (token, OSM_TILE_URL, TileFetchResult(b"old image", 1200.0), None)
                )

                widget.update_canvas_tile_images()

                widget._make_tile_photo.assert_not_called()
                tile.set_image.assert_not_called()

    def test_error_callback_runs_from_gui_poll(self):
        widget = make_widget()
        position = (13, 100, 200)
        tile = add_tile(widget, position)
        widget.image_load_queue_tasks.clear()
        token = (1, position, id(tile))
        widget._pending_requests[token] = tile
        error = TileRequestError("blocked", url=OSM_TILE_URL, status_code=403)
        widget._fetch_results.put((token, OSM_TILE_URL, None, error))

        widget.update_canvas_tile_images()

        widget._on_tile_error.assert_called_once_with(error)
        widget._make_tile_photo.assert_not_called()
        tile.set_image.assert_called_once_with(widget.empty_tile_image)

    def test_partial_recovery_keeps_visible_error(self):
        widget = make_widget()
        for pos, failed in [((13, 100, 200), True), ((13, 101, 200), False)]:
            tile = add_tile(widget, pos)
            token = (1, pos, id(tile))
            widget._pending_requests[token] = tile
            result = None if failed else TileFetchResult(b"image", 1200.0)
            error = TileRequestError("blocked", url=OSM_TILE_URL, status_code=403) if failed else None
            widget._fetch_results.put((token, OSM_TILE_URL, result, error))
        widget.image_load_queue_tasks.clear()
        widget.update_canvas_tile_images()
        widget._on_tile_error.assert_called_once()
        widget._on_tiles_recovered.assert_not_called()

    def test_stopped_widget_does_not_touch_tk_or_schedule_again(self):
        widget = make_widget()
        widget.running = False

        widget.update_canvas_tile_images()

        widget.after.assert_not_called()
        widget._make_tile_photo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
