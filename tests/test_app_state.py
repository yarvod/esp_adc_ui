import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtCore, QtWidgets

from application.app import App
from application.widgets.sd_data import sd_connection
from store.state import State, import_legacy_settings


def ini(path):
    return QtCore.QSettings(str(path), QtCore.QSettings.IniFormat)


class AppStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def test_ini_migration_imports_once_and_preserves_existing_values(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy = ini(Path(directory) / "legacy.ini")
            native = ini(Path(directory) / "native.ini")
            legacy.setValue("Init/host", "old-host")
            legacy.setValue("Measure/duration", 125)
            legacy.setValue("Updates/check_on_startup", False)
            native.setValue("Init/host", "current-host")
            import_legacy_settings(native, legacy)
            self.assertEqual(native.value("Init/host"), "current-host")
            self.assertEqual(native.value("Measure/duration", type=int), 125)
            self.assertFalse(native.value("Updates/check_on_startup", type=bool))
            legacy.setValue("Measure/duration", 300)
            legacy.setValue("SD/filter", "old")
            import_legacy_settings(native, legacy)
            self.assertEqual(native.value("Measure/duration", type=int), 125)
            self.assertFalse(native.contains("SD/filter"))

    def test_window_reopens_with_layout_inputs_and_saved_content(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            settings_path = directory / "settings.ini"
            windows = []
            with patch.object(State, "settings", ini(settings_path)), patch(
                "store.snapshot.snapshot_path", return_value=directory / "session.json"
            ):
                try:
                    first = App()
                    windows.append(first)
                    first.resize(740, 570)
                    first.move(30, 45)
                    main = first.centralWidget()
                    main.tabs.setCurrentIndex(4)
                    main.config_group.tabs.setCurrentIndex(1)
                    main.vertical_splitter.setSizes([350, 160])
                    main.log_splitter.setSizes([500, 220])
                    thermostat = main.thermostat_widget
                    thermostat.port.addItem("COM7 (USB)", "COM7")
                    thermostat.port.setCurrentIndex(1)
                    thermostat.baudrate.setCurrentText("250000")
                    thermostat.heat_off.setValue(45)
                    thermostat.target.setValue(40)
                    thermostat.heater.setChecked(False)
                    thermostat.directory.setText(str(directory))
                    thermostat.files.setText("CSV: previous.csv")
                    main.connection_group.initialize_group.host.setText("draft-device")
                    main.connection_group.initialize_group.port_line.setText("8080")
                    main.connection_group.wifi_group.ssid.setText("draft-network")
                    main.config_group.acquisition.fields["average_samples"].setValue(8)
                    main.sd_data.file_filter.setText("saved")
                    main.sd_data.restore_listing(
                        {
                            "connection": sd_connection(),
                            "files": [{"name": "saved.txt", "size": 1300}],
                        }
                    )
                    for i in range(40):
                        main.log_widget.set_log(f"Event {i}")
                    self.app.processEvents()
                    main.log_widget.content.verticalScrollBar().setValue(7)
                    expected_geometry = first.geometry()
                    expected_sizes = (main.vertical_splitter.sizes(), main.log_splitter.sizes())
                    self.assertTrue(first.close())

                    with patch.object(State, "settings", ini(settings_path)):
                        second = App()
                        windows.append(second)
                        self.app.processEvents()
                        restored = second.centralWidget()
                        self.assertEqual(second.geometry(), expected_geometry)
                        actual_sizes = (restored.vertical_splitter.sizes(), restored.log_splitter.sizes())
                        self.assertEqual(actual_sizes, expected_sizes)
                        self.assertEqual(restored.tabs.currentIndex(), 4)
                        self.assertEqual(restored.config_group.tabs.currentIndex(), 1)
                        connection = restored.connection_group
                        self.assertEqual(connection.initialize_group.host.text(), "draft-device")
                        self.assertEqual(connection.initialize_group.port_line.text(), "8080")
                        self.assertEqual(connection.wifi_group.ssid.text(), "draft-network")
                        self.assertNotEqual(State.host, "draft-device")
                        self.assertEqual(restored.config_group.acquisition.fields["average_samples"].value(), 8)
                        self.assertEqual(restored.sd_data.file_filter.text(), "saved")
                        self.assertEqual(restored.sd_data.file_rows[0][0], "saved.txt")
                        self.assertFalse(restored.sd_data.file_rows[0][1][2].isEnabled())
                        self.assertEqual(restored.log_widget.content.document().lastBlock().text(), "Event 39")
                        self.assertEqual(restored.log_widget.content.firstVisibleBlock().text(), "Event 7")
                        thermostat = restored.thermostat_widget
                        self.assertEqual(thermostat.port.currentText(), "COM7")
                        self.assertEqual(thermostat.baudrate.currentText(), "250000")
                        self.assertEqual(thermostat.target.value(), 40)
                        self.assertFalse(thermostat.heater.isChecked())
                        self.assertEqual(thermostat.directory.text(), str(directory))
                        self.assertEqual(thermostat.files.text(), "CSV: previous.csv")
                        self.assertIsNone(thermostat.thread)
                        self.assertTrue(second.close())
                finally:
                    for window in windows:
                        window.deleteLater()
                        self.app.sendPostedEvents(window, QtCore.QEvent.DeferredDelete)
