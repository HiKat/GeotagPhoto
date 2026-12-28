"""地図UIのエラー通知と再生成を、実ファイル変更なしで確認する。"""

import queue
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from main import MainApp
from map_tiles import TileRequestError


class MapUiTests(unittest.TestCase):
    def test_tile_error_queue_displays_http_failure(self):
        errors = queue.Queue()
        errors.put(TileRequestError("拒否", url="https://tile.openstreetmap.org/0/0/0.png", status_code=403))
        label = Mock()
        app = SimpleNamespace(
            _map_tile_error_queue=errors,
            map_error_label=label,
            after=Mock(),
            _poll_map_tile_errors=Mock(),
        )

        MainApp._poll_map_tile_errors(app)

        self.assertIn("HTTP 403", label.configure.call_args.kwargs["text"])
        label.place.assert_called_once()
        self.assertTrue(errors.empty())
        app.after.assert_called_once_with(100, app._poll_map_tile_errors)

    def test_recovery_clears_visible_and_queued_errors(self):
        app = SimpleNamespace(
            _map_tile_error_queue=queue.Queue(),
            map_error_label=Mock(),
            after=Mock(),
            _poll_map_tile_errors=Mock(),
        )
        app._map_tile_error_queue.put(TileRequestError("拒否", url="https://example.test/"))
        MainApp._clear_map_tile_error(app)
        MainApp._poll_map_tile_errors(app)
        app.map_error_label.place_forget.assert_called_once()
        app.map_error_label.place.assert_not_called()
        self.assertTrue(app._map_tile_error_queue.empty())

    def test_regeneration_restores_tracks_with_or_without_photo_markers(self):
        for photos in ([], [{"lat": 35.68, "lon": 139.77}]):
            with self.subTest(photos=photos):
                self.check_regeneration(photos)

    def check_regeneration(self, photos):
        app = SimpleNamespace(
            map_markers=[],
            map_paths=[Mock()],
            right_frame=Mock(),
            _map_tile_error_queue=queue.Queue(),
            _clear_map_tile_error=Mock(),
            setup_map_ui=Mock(),
            photo_locations=photos,
            matching_gpx_files=["track.gpx"],
            update_map_markers=Mock(),
            update_gpx_paths=Mock(),
        )
        app.right_frame.winfo_children.return_value = [Mock()]

        MainApp.regenerate_map_widget(app)

        app.setup_map_ui.assert_called_once_with(app.right_frame)
        app.update_gpx_paths.assert_called_once_with(["track.gpx"])
        self.assertEqual(int(bool(photos)), app.update_map_markers.call_count)


if __name__ == "__main__":
    unittest.main()
