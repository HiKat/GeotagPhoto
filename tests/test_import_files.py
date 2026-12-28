"""実際のファイルを一時ディレクトリに置き、取り込みの上書き防止を確認する。"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import main


class ImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.source, self.dest, self.gpx = root / "input", root / "output", root / "tracks"
        for folder in (self.source, self.dest, self.gpx):
            folder.mkdir()
        (self.gpx / "test.gpx").write_bytes(b"<gpx/>")
        self.popup = Mock(spec=main.ProcessingPopup)
        for name, folder in (("source", self.source), ("dest", self.dest), ("gpx", self.gpx)):
            entry = Mock()
            entry.get.return_value = str(folder)
            setattr(self.popup, name + "_entry", entry)
        self.popup.master_app = None
        self.popup.is_processing = True
        self.popup.close_button = Mock()
        self.popup.log_title_label = Mock()
        self.popup.after.side_effect = lambda delay, action: action()
        self.popup.verify_destination_writable.return_value = True
        self.popup.organize_and_update_map.side_effect = (
            lambda *args, **kw: main.ProcessingPopup.organize_and_update_map(self.popup, *args, **kw)
        )
        self.settings = {"custom_extensions": ".jpg,.raf,.mp4", "overwrite_existing_geotag": True}
        self.mock_method(main.SettingsManager, "load", return_value=self.settings)
        self.mock_method(main, "find_exiftool", return_value="exiftool")
        self.exif = self.mock_method(main, "_run_exiftool_argfile", side_effect=self.fake_exif)
        self.log_popup = self.mock_method(main, "LogPopup")
        self.written = []
        self.has_gps = True

    def log(self):
        return "\n".join(call.args[0] for call in self.popup.log_message.call_args_list)

    def mock_method(self, target, name, **kwargs):
        context = patch.object(target, name, **kwargs)
        self.addCleanup(context.stop)
        return context.start()

    def fake_exif(self, executable, args, files, **kwargs):
        if "-geotag" in args:
            self.written.extend(files)
            return Mock(returncode=0)
        records = []
        for path in files:
            item = {"FileName": path.name, "DateTimeOriginal": "2026:12:25 09:10:11"}
            if self.has_gps:
                item.update(GPSLatitude=35.68, GPSLongitude=139.77)
            records.append(item)
        return Mock(stdout=json.dumps(records), stderr="", returncode=0)

    def put(self, path, contents):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def snapshot(self):
        return {p: p.read_bytes() for folder in (self.source, self.dest)
                for p in folder.rglob("*") if p.is_file()}

    def assert_stopped_before_copy(self, *paths):
        self.put(self.source / "unique.jpg", b"unrelated")
        before = self.snapshot()
        main.ProcessingPopup.process_logic(self.popup)
        self.assertEqual(before, self.snapshot())
        self.exif.assert_not_called()
        self.popup.verify_destination_writable.assert_not_called()
        self.popup.organize_and_update_map.assert_not_called()
        self.popup.show_error_banner.assert_called_once()
        self.assertIn("同名", self.popup.show_error_banner.call_args.args[0])
        for path in paths:
            self.assertIn(str(path), self.log())
        self.assertNotIn("正常に完了", self.log())
        self.assertFalse(self.popup.is_processing)
        self.popup.close_button.configure.assert_called_with(state="normal")

    def test_collisions_across_inputs_and_output_are_reported_together(self):
        a = self.put(self.source / "A" / "DSCF0001.JPG", b"A")
        b = self.put(self.source / "B" / "DSCF0001.JPG", b"B")
        video = self.put(self.source / "C" / "movie.mp4", b"new video")
        old = self.put(self.dest / "movie.mp4", b"original video")
        self.assert_stopped_before_copy(a, b, self.dest / a.name, video, old)

    def test_input_collision_with_empty_destination(self):
        a = self.put(self.source / "A" / "DSCF0001.JPG", b"A")
        b = self.put(self.source / "B" / "DSCF0001.JPG", b"B")
        self.assert_stopped_before_copy(a, b, self.dest / a.name)

    def test_case_only_difference_between_sources(self):
        a = self.put(self.source / "A" / "Photo.RAF", b"A")
        b = self.put(self.source / "B" / "photo.raf", b"B")
        self.assert_stopped_before_copy(a, b)

    def test_existing_file_with_different_case_and_overwrite_disabled(self):
        self.settings["overwrite_existing_geotag"] = False
        source = self.put(self.source / "DSCF0001.JPG", b"new")
        old = self.put(self.dest / "dscf0001.jpg", b"old")
        self.assert_stopped_before_copy(source, old)

    def test_existing_directory_is_not_used_as_copy_target(self):
        source = self.put(self.source / "DSCF0001.JPG", b"new")
        (self.dest / source.name).mkdir()
        self.assert_stopped_before_copy(source, self.dest / source.name)

    def test_destination_created_after_preflight_is_not_overwritten(self):
        src = self.put(self.source / "sample.jpg", b"new")
        dest = self.dest / src.name

        def create_during_copy(message, *_):
            if message.startswith("コピー中") and not dest.exists():
                dest.write_bytes(b"created meanwhile")

        self.popup.update_progress.side_effect = create_during_copy
        main.ProcessingPopup.process_logic(self.popup)
        self.assertEqual(b"created meanwhile", dest.read_bytes())
        self.assertEqual(b"new", src.read_bytes())
        self.exif.assert_not_called()
        self.popup.show_error_banner.assert_called_once()
        self.assertNotIn("正常に完了", self.log())

    def test_pairs_are_imported_without_touching_other_photos(self):
        pictures = [
            self.put(self.source / "camera" / "DSCF0001.JPG", b"jpeg"),
            self.put(self.source / "camera" / "DSCF0001.RAF", b"raw"),
            self.put(self.source / "video.mp4", b"movie"),
        ]
        old = self.put(self.dest / "unrelated.jpg", b"previous")
        previous = self.put(self.dest / "without_geotag" / "2026-01-01" / "old.jpg", b"old")
        self.put(self.source / "ignore.txt", b"ignored")
        os.utime(pictures[0], (1700000000, 1700000000))
        main.ProcessingPopup.process_logic(self.popup)
        self.assertIn("正常に完了", self.log())
        self.popup.show_error_banner.assert_not_called()
        self.assertEqual({p.name for p in pictures},
                         {entry.filename for entry in self.log_popup.call_args.args[1]})
        self.assertEqual({p.name for p in pictures}, {p.name for p in self.written})
        self.assertEqual(b"previous", old.read_bytes())
        self.assertEqual(b"old", previous.read_bytes())
        self.assertFalse((self.dest / "ignore.txt").exists())
        for src in pictures:
            dest = self.dest / "with_geotag" / "2026-12-25" / src.name
            self.assertEqual(src.read_bytes(), dest.read_bytes())
            self.assertEqual(src.stat().st_mtime, dest.stat().st_mtime)

    def test_classification_does_not_replace_a_previous_photo(self):
        self.put(self.source / "first.jpg", b"first")
        src = self.put(self.source / "photo.jpg", b"new")
        old = self.put(self.dest / "with_geotag" / "2026-12-25" / "PHOTO.JPG", b"old")
        before = self.snapshot()
        main.ProcessingPopup.process_logic(self.popup)
        self.assertEqual(before, self.snapshot())
        self.assertNotIn(old, self.written)
        self.assertIn(str(src), self.log())
        self.assertIn(str(old), self.log())
        self.popup.show_error_banner.assert_called_once()
        self.assertNotIn("正常に完了", self.log())
        self.assertEqual(["with_geotag"], [p.name for p in self.dest.iterdir()])

    def test_output_inside_source_is_not_imported_again(self):
        self.dest = self.source / "output"
        self.popup.dest_entry.get.return_value = str(self.dest)
        src = self.put(self.source / "photo.jpg", b"new")
        earlier = self.put(self.dest / "with_geotag" / "2026-12-24" / src.name, b"earlier")
        main.ProcessingPopup.process_logic(self.popup)
        self.popup.show_error_banner.assert_not_called()
        self.assertEqual(b"earlier", earlier.read_bytes())
        self.assertEqual(b"new", (self.dest / "with_geotag" / "2026-12-25" / src.name).read_bytes())
        self.assertEqual(1, len(self.written))

    def test_missing_date_does_not_overwrite_unknown_date(self):
        src = self.put(self.source / "photo.jpg", b"new")
        old = self.put(self.dest / "without_geotag" / "unknown_date" / src.name, b"old")
        entry = main.GeotagLogEntry(src.name, None, None, None)
        self.mock_method(main, "collect_exif_log", return_value=[entry])
        before = self.snapshot()
        main.ProcessingPopup.process_logic(self.popup)
        self.assertEqual(before, self.snapshot())
        self.assertIn(str(old), self.log())
        self.popup.show_error_banner.assert_called_once()

    def test_incomplete_metadata_aborts_before_publishing(self):
        src = self.put(self.source / "photo.jpg", b"new")
        self.mock_method(main, "collect_exif_log", return_value=[])
        main.ProcessingPopup.process_logic(self.popup)
        self.assertEqual([], list(self.dest.iterdir()))
        self.assertIn(str(src), self.log())
        self.popup.show_error_banner.assert_called_once()
        self.log_popup.assert_not_called()

    def test_same_name_is_allowed_on_other_days_and_in_other_gps_folder(self):
        self.has_gps = False
        src = self.put(self.source / "photo.jpg", b"new")
        earlier = self.put(self.dest / "without_geotag" / "2026-12-24" / src.name, b"earlier")
        tagged = self.put(self.dest / "with_geotag" / "2026-12-25" / src.name, b"tagged")
        main.ProcessingPopup.process_logic(self.popup)
        self.popup.show_error_banner.assert_not_called()
        self.assertEqual(b"earlier", earlier.read_bytes())
        self.assertEqual(b"tagged", tagged.read_bytes())
        self.assertEqual(b"new", (self.dest / "without_geotag" / "2026-12-25" / src.name).read_bytes())
        self.assertEqual(1, len(self.written))
        self.assertEqual(1, len(self.log_popup.call_args.args[1]))

    def test_map_uses_saved_path_of_new_photo_only(self):
        src = self.put(self.source / "photo.jpg", b"new")
        self.put(self.dest / "with_geotag" / "2026-12-24" / src.name, b"earlier")
        app = self.popup.master_app = Mock(spec=main.MainApp)
        app.photo_locations = []
        app.downloaded_gpx_files = []
        app.matching_gpx_files = []
        app.after.side_effect = lambda delay, action: action()
        self.popup.parse_gps_coordinate.side_effect = lambda s: main.ProcessingPopup.parse_gps_coordinate(self.popup, s)
        main.ProcessingPopup.process_logic(self.popup)
        self.popup.show_error_banner.assert_not_called()
        app.update_map_markers.assert_called_once()
        self.assertEqual(1, len(app.photo_locations))
        location = app.photo_locations[0]
        self.assertEqual((35.68, 139.77), (location["lat"], location["lon"]))
        self.assertEqual(self.dest / "with_geotag" / "2026-12-25" / src.name, Path(location["file_path"]))

    def test_final_destination_created_after_check_is_not_replaced(self):
        src = self.put(self.source / "photo.jpg", b"new")
        destination = self.dest / "with_geotag" / "2026-12-25" / src.name
        publish = main.publish_import_file

        def race(staged, target):
            self.put(target, b"created meanwhile")
            publish(staged, target)

        self.mock_method(main, "publish_import_file", side_effect=race)
        main.ProcessingPopup.process_logic(self.popup)
        self.assertEqual(b"created meanwhile", destination.read_bytes())
        self.assertEqual(b"new", src.read_bytes())
        self.assertIn(str(src), self.log())
        self.assertIn(str(destination), self.log())
        self.popup.show_error_banner.assert_called_once()
        self.assertNotIn("正常に完了", self.log())

    def test_copy_failure_stops_before_geotagging(self):
        src = self.put(self.source / "photo.jpg", b"new")
        self.mock_method(main, "copy_to_staging", side_effect=OSError("copy failed"))
        main.ProcessingPopup.process_logic(self.popup)
        self.exif.assert_not_called()
        self.assertIn(str(src), self.log())
        self.assertIn(str(self.dest / src.name), self.log())
        self.assertIn("copy failed", self.log())
        self.assertEqual([], list(self.dest.iterdir()))
        self.popup.show_error_banner.assert_called_once()

    def test_geotag_failure_cleans_up_only_the_current_import(self):
        self.put(self.source / "photo.jpg", b"new")
        self.put(self.dest / "unrelated.jpg", b"existing")
        before = self.snapshot()
        self.mock_method(main, "run_exiftool_geotag", side_effect=subprocess.CalledProcessError(
            1, ["exiftool"], stderr="Cannot write GPS"))
        main.ProcessingPopup.process_logic(self.popup)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(["unrelated.jpg"], [p.name for p in self.dest.iterdir()])
        self.assertIn("Cannot write GPS", self.log())
        self.popup.show_error_banner.assert_called_once()
        self.popup.open_write_permission_dialog.assert_called_once()
        self.log_popup.assert_not_called()
