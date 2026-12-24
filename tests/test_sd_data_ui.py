import os
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtCore, QtWidgets

from api import EspAdc, routes
from api.constants import HTTP
from api.exceptions import DeviceApiError, DeviceConnectionError, DownloadCancelled
from application.recording_names import recording_filename
from application.widgets.sd_data import GetFilesThread, SdData, sd_connection
from application.widgets.sd_measure_group import SdMeasureGroup, SdThread
from store.state import State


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
            self.assertTrue(widget.thread.wait(2000))
            self.app.processEvents()
        self.assertTrue(widget.btn_start.isEnabled())
        read_rtc.assert_called_once_with()
        rtc.astimezone.assert_called_once_with()
        device.adapter.request.assert_called_once_with("POST", routes.START, {"filename": filename})

    def run_command(self, command, device):
        """Run one command and return its log records, the reported states and the widget."""
        widget = SdMeasureGroup(None)
        self.addCleanup(widget.deleteLater)
        logs, states = [], []
        widget.recording_changed.connect(states.append)
        with patch("application.widgets.sd_measure_group.EspAdc") as esp, patch.multiple(
            SdThread, CONFIRM_TIME=0.1, CONFIRM_INTERVAL=0.01
        ):
            esp.return_value.__enter__.return_value = device
            esp.return_value.__exit__.return_value = False
            widget.set_log = logs.append  # Connected before the worker starts.
            widget.execute(command)
            self.assertFalse(widget.btn_start.isEnabled() or widget.btn_stop.isEnabled())
            deadline = time.monotonic() + 5
            while widget.thread is not None and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.002)
        self.assertIsNone(widget.thread)
        self.assertTrue(widget.btn_start.isEnabled() and widget.btn_stop.isEnabled())
        return logs, states, widget

    @staticmethod
    def recorder(start_error=None):
        """Device double which remembers the file of the last start request."""
        device = Mock()
        device.get_rtc_time.return_value = datetime(2026, 12, 10, 15, tzinfo=timezone.utc)
        device.state = {"recording": False, "filename": "", "error": ""}
        device.get_recording.side_effect = lambda: dict(device.state)

        def start(filename):
            if start_error is not None:
                raise start_error
            device.state.update(recording=True, filename=filename)

        device.start_record.side_effect = start
        return device

    def test_timed_out_start_is_checked_instead_of_reported_as_failed(self):
        device = self.recorder()
        begin = device.start_record.side_effect
        polls = []

        def lose_answer(filename):
            begin(filename)
            raise DeviceConnectionError("timed out")

        def slow_state():
            polls.append(1)
            if len(polls) == 1:
                raise DeviceConnectionError("timed out")
            # The file is still being created during the second check.
            return dict(device.state, recording=len(polls) > 2)

        device.start_record.side_effect = lose_answer
        device.get_recording.side_effect = slow_state
        logs, states, widget = self.run_command("start", device)
        self.assertEqual([item["type"] for item in logs], ["warning", "info"])
        self.assertIn("Recording started in", logs[-1]["msg"])
        self.assertTrue(states[-1]["recording"])
        self.assertIn("идёт", widget.status.text())
        device.start_record.assert_called_once()

    def test_start_reports_a_real_failure_and_an_unknown_state(self):
        device = self.recorder(start_error=DeviceConnectionError("timed out"))
        logs, states, _ = self.run_command("start", device)
        self.assertEqual(logs[-1]["type"], "error")
        self.assertIn("Запись не началась", logs[-1]["msg"])
        self.assertFalse(states[-1]["recording"])

        device.get_recording.side_effect = DeviceConnectionError("no link")
        logs, states, widget = self.run_command("start", device)
        self.assertIn("неизвестно", logs[-1]["msg"])
        self.assertIsNone(states[-1])
        self.assertIn("неизвестно", widget.status.text())

    def test_conflict_shows_the_active_recording(self):
        device = self.recorder(start_error=DeviceApiError("Recording already active", 409, "conflict"))
        device.state.update(recording=True, filename="other.txt")
        logs, _, widget = self.run_command("start", device)
        self.assertEqual(logs, [{"type": "error", "msg": "Recording already active"}])
        self.assertIn("other.txt", widget.status.text())

    def test_stop_shows_the_final_counters_and_survives_a_lost_answer(self):
        device = self.recorder()
        device.state.update(filename="a.txt", written=120, dropped=3)
        device.stop_record.return_value = "Recording stopped in a.txt"
        logs, _, widget = self.run_command("stop", device)
        self.assertEqual(logs, [{"type": "info", "msg": "Recording stopped in a.txt"}])
        self.assertIn("записано точек: 120 · потеряно: 3", widget.status.text())
        device.stop_record.side_effect = DeviceConnectionError("timed out")
        logs, _, _ = self.run_command("stop", device)
        self.assertEqual(logs[-1], {"type": "info", "msg": "Recording stopped in a.txt"})

    def test_list_refresh_during_a_download_keeps_the_file_busy(self):
        release = threading.Event()

        def download(file, on_progress, chunk_size, dest_path):
            release.wait(5)
            on_progress(5, 3 * 2**30)
            return True, "done"

        with patch("application.widgets.sd_data.EspAdc") as esp, patch.object(
            QtWidgets.QFileDialog, "getExistingDirectory", return_value="/nonexistent"
        ):
            esp.return_value.__enter__.return_value.download_file.side_effect = download
            self.widget.set_files_list(["a.txt", "b.txt"])
            buttons = {name: widgets[1:] for name, widgets in self.widget.file_rows}
            buttons["a.txt"][0].click()
            self.widget.set_files_list(["a.txt", "b.txt"])
            self.app.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
            buttons = {name: widgets[1:] for name, widgets in self.widget.file_rows}
            self.assertFalse(buttons["a.txt"][0].isEnabled() or buttons["a.txt"][1].isEnabled())
            self.assertTrue(buttons["b.txt"][0].isEnabled())
            release.set()
            deadline = time.monotonic() + 5
            while self.widget.busy_files and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.002)
        self.assertEqual(self.widget.busy_files, set())
        self.assertTrue(buttons["a.txt"][0].isEnabled() and buttons["a.txt"][1].isEnabled())

    def test_shutdown_cancels_a_download(self):
        cancelled = threading.Event()

        def download(file, on_progress, chunk_size, dest_path):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    on_progress(1, 10)
                except DownloadCancelled:
                    cancelled.set()
                    raise
                time.sleep(0.002)

        with patch("application.widgets.sd_data.EspAdc") as esp, patch.object(
            QtWidgets.QFileDialog, "getExistingDirectory", return_value="/nonexistent"
        ):
            esp.return_value.__enter__.return_value.download_file.side_effect = download
            esp.return_value.__exit__.return_value = False
            self.widget.download_file("a.txt")
            self.widget.shutdown()
            self.assertTrue(cancelled.wait(3))
            while self.widget.busy_files:
                self.app.processEvents()

    def test_files_of_another_connection_are_removed(self):
        self.widget._file_snapshot = {"connection": sd_connection(), "files": ["a.txt"]}
        self.widget.set_files_list(["a.txt"])
        self.widget.connection_changed()
        self.assertEqual(self.visible_names(), ["a.txt"])
        with patch.object(State, "host", "another-device"), patch.object(State, "adapter", HTTP):
            self.widget.connection_changed()
        self.assertEqual(self.visible_names(), [])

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

        def start(file):
            calls.append(file)

        with patch.object(self.widget, "download_file", new=start):
            # Rebuild connects the mocked slot, preserving file identity after sorting.
            self.widget.set_files_list(["data_20261011_090000.txt", newest])
            self.widget.file_rows[0][1][1].click()
        self.assertEqual(calls, [newest])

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
