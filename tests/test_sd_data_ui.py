import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtCore, QtWidgets

from api import EspAdc, routes
from application.recording_names import recording_filename
from application.widgets.sd_data import GetFilesThread, SdData, sd_connection
from application.widgets.sd_measure_group import SdMeasureGroup


class SdDataUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.widget = SdData(None)
        self.widget.show()
        self.addCleanup(self.widget.deleteLater)
        self.addCleanup(self.widget.close)

    def visible_names(self):
        return [name for name, widgets in self.widget.file_rows if not widgets[0].isHidden()]

    def test_recent_timestamp_names_come_first_and_input_is_unchanged(self):
        files = [
            {"name": name, "size": 10}
            for name in (
                "data_20261011_235959_999.txt",
                "data_20261012_120000_001.txt",
                "data_20261012_120000_010.txt",
            )
        ]
        original = list(files)
        self.widget.set_files_list(files)
        self.assertEqual(self.visible_names(), [item["name"] for item in reversed(files)])
        self.assertEqual(files, original)

    def test_new_and_legacy_names_are_sorted_by_utc_across_timezones(self):
        earliest = "20261211_000000.000_UTCp0930.txt"
        middle = "data_20261210_160000_000.txt"
        latest = "20261210_123000.050_UTCm0330.txt"
        self.widget.set_files_list([earliest, latest, middle])
        self.assertEqual(self.visible_names(), [latest, middle, earliest])

    def test_start_passes_a_local_timestamp_and_explicit_offset_to_the_device(self):
        widget = SdMeasureGroup(None)
        self.addCleanup(widget.deleteLater)
        device = EspAdc()
        device.adapter = Mock()
        filename = "20261210_180000.123_UTCp0300.txt"
        device.adapter.request.return_value = {"filename": filename}
        rtc = Mock()
        rtc.astimezone.return_value = datetime(2026, 12, 10, 18, 0, 0, 123000, tzinfo=timezone(timedelta(hours=3)))
        with patch("application.widgets.sd_measure_group.EspAdc", return_value=device), patch.object(
            device, "get_rtc_time", return_value=rtc
        ) as read_rtc:
            widget.btn_start.click()
            self.assertTrue(widget.thread_start.wait(2000))
            self.app.processEvents()
        self.assertTrue(widget.btn_start.isEnabled())
        read_rtc.assert_called_once_with()
        rtc.astimezone.assert_called_once_with()
        device.adapter.request.assert_called_once_with("POST", routes.START, {"filename": filename})

    def test_recording_name_supports_negative_offsets_with_minutes(self):
        local_time = datetime(2026, 12, 10, 12, tzinfo=timezone(timedelta(minutes=-210)))
        self.assertEqual(recording_filename(local_time), "20261210_120000.000_UTCm0330.txt")

    def test_filter_is_case_insensitive_local_and_preserved_on_refresh(self):
        self.widget.set_files_list(["data_20261012_120000.txt", "DATA_20261011_090000.TXT", "notes.txt"])
        with patch("application.widgets.sd_data.EspAdc", side_effect=AssertionError("filter accessed device")):
            self.widget.file_filter.setText("  DATA_20261011  ")
            self.assertEqual(self.visible_names(), ["DATA_20261011_090000.TXT"])
            self.widget.set_files_list(["data_20261012_120000.txt", "data_20261011_090000.txt"])
            self.assertEqual(self.visible_names(), ["data_20261011_090000.txt"])
            self.widget.file_filter.clear()
        self.assertEqual(len(self.visible_names()), 2)

    def test_filter_preserves_buttons_and_correct_download_target(self):
        self.widget.set_files_list(["data_20261011_090000.txt", "data_20261012_120000.txt"])
        newest, buttons = self.widget.file_rows[0]
        download = buttons[1]
        download.setEnabled(False)
        self.widget.file_filter.setText("no-match")
        self.assertEqual(self.visible_names(), [])
        self.widget.file_filter.clear()
        self.assertIs(self.widget.file_rows[0][1][1], download)
        self.assertFalse(download.isEnabled())
        download.setEnabled(True)
        calls = []

        def start(file, index):
            calls.append((file, index))

        with patch.object(self.widget, "download_file", new=start):
            # Rebuild connects the mocked slot, preserving file identity after sorting.
            self.widget.set_files_list(["data_20261011_090000.txt", newest])
            self.widget.file_rows[0][1][1].click()
        self.assertEqual(calls, [(newest, 0)])

    def test_system_files_stay_hidden_and_empty_list_is_supported(self):
        self.widget.set_files_list([".hidden", "System Volume Information", "SYSTEM~1", "data_20261012_120000.txt"])
        self.assertEqual(self.visible_names(), ["data_20261012_120000.txt"])
        self.widget.set_files_list([])
        self.assertEqual(self.visible_names(), [])

    def test_fetch_sends_filenames_to_the_file_view_and_only_a_count_to_the_log(self):
        files = [{"name": "data_20261012_120000.txt", "size": 20}]
        logs, results = [], []
        worker = GetFilesThread(self.widget)
        worker.files.connect(results.append)
        worker.log.connect(logs.append)
        with patch("application.widgets.sd_data.EspAdc") as esp:
            daq = esp.return_value.__enter__.return_value
            daq.get_files.return_value = files
            worker.run()
            daq.get_files.side_effect = OSError("SD offline")
            worker.run()
        self.assertEqual(results, [files])
        self.assertEqual(
            logs,
            [
                {"type": "info", "msg": "Список файлов SD-карты получен (1)"},
                {"type": "error", "msg": "Не удалось получить список файлов SD-карты: SD offline"},
            ],
        )

    def test_file_labels_choose_units_and_show_empty_files(self):
        old_locale = QtCore.QLocale()
        QtCore.QLocale.setDefault(QtCore.QLocale.c())
        self.addCleanup(QtCore.QLocale.setDefault, old_locale)
        self.widget.set_files_list(
            [
                {"name": "zero", "size": 0},
                {"name": "small", "size": 512},
                {"name": "medium", "size": 1536},
                {"name": "large", "size": 3 * 1024**2},
                {"name": "huge", "size": 2 * 1024**3},
                "unknown",
            ]
        )
        labels = {name: widgets[0].text() for name, widgets in self.widget.file_rows}
        self.assertIn("0 bytes", labels["zero"])
        self.assertIn("512 bytes", labels["small"])
        self.assertIn("1.50 kB", labels["medium"])
        self.assertIn("3.00 MB", labels["large"])
        self.assertIn("2.00 GB", labels["huge"])
        self.assertIn("—", labels["unknown"])

    def test_cached_listing_waits_for_refresh_before_allowing_file_operations(self):
        files = [{"name": "saved.txt", "size": 1536}]
        connection = sd_connection()
        self.widget.restore_listing({"connection": {**connection, "host": "other-device"}, "files": files})
        self.assertEqual(self.widget.file_rows, [])
        self.widget.restore_listing({"connection": connection, "files": files})
        self.assertTrue(self.widget.cached_notice.isVisible())
        self.assertFalse(self.widget.file_rows[0][1][2].isEnabled())
        with patch("application.widgets.sd_data.EspAdc") as esp:
            esp.return_value.__enter__.return_value.get_files.return_value = [{"name": "fresh.txt", "size": 0}]
            self.widget.get_files()
            deadline = time.monotonic() + 2
            while self.widget.thread_get_files is not None and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.002)
        self.assertIsNone(self.widget.thread_get_files)
        self.assertEqual(self.visible_names(), ["fresh.txt"])
        self.assertTrue(self.widget.file_rows[0][1][2].isEnabled())
        self.assertFalse(self.widget.cached_notice.isVisible())


if __name__ == "__main__":
    unittest.main()
