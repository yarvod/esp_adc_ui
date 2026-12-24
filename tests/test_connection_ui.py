import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtCore, QtWidgets

from api.constants import HTTP, SERIAL
from api.exceptions import DeviceConnectionError
from application.app import App
from application.widgets.base_init import BaseInit
from application.widgets.measure_group import MeasureThread
from application.widgets.setup_wifi_group import CheckIPThread, SetUpWifiThread, wifi_report
from store.state import State, stored_adapter

PORT = "/dev/cu.fake-esp"


def ini(path):
    return QtCore.QSettings(str(path), QtCore.QSettings.IniFormat)


def wifi_state(connected=True, **values):
    return {
        "mode": "both",
        "ssid": "lab",
        "ip": "10.0.0.7" if connected else "192.168.4.1",
        "radio_off": False,
        "station": {"enabled": True, "connected": connected, "ip": "10.0.0.7" if connected else ""},
        "access_point": {"enabled": True, "ip": "192.168.4.1", "ssid": "esp"},
        **values,
    }


class ConnectionUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.settings = ini(self.directory / "settings.ini")
        self.ports = [(PORT, "CP2102 USB to UART Bridge Controller"), ("/dev/cu.other", "Marlin")]
        for patcher in (
            patch("serial.Serial", side_effect=AssertionError("a test opened a serial port")),
            patch("application.widgets.thermostat.list_serial_ports", side_effect=lambda: self.ports),
            patch("store.snapshot.snapshot_path", return_value=self.directory / "session.json"),
            patch.multiple(
                State,
                settings=self.settings,
                adapter=HTTP,
                host="192.168.4.1",
                port=80,
                serial_port="",
                wifi="both",
                ssid="lab",
                pwd="password",
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def pump_until(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(condition(), "Qt worker did not finish in time")

    def form(self):
        widget = BaseInit(None)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(widget.deleteLater)
        self.addCleanup(self.pump_until, lambda: widget.initialize_group.thread_scan is None)
        return widget

    def initialize(self, group, status=None, error=None):
        with patch("application.widgets.initialize_group.EspAdc") as esp, patch.multiple(
            "application.widgets.initialize_group", hold_serial_port=DEFAULT, release_serial_port=DEFAULT
        ) as links:
            device = esp.return_value.__enter__.return_value
            device.get_status.return_value = status or {}
            device.get_status.side_effect = error
            group.btnInitialize.click()
            self.assertFalse(group.btnInitialize.isEnabled())
            self.pump_until(lambda: group.thread_initialize is None)
        self.assertTrue(group.btnInitialize.isEnabled())
        held = [call.args[0] for call in links["hold_serial_port"].call_args_list if call.args[0]]
        released = [call.args[0] for call in links["release_serial_port"].call_args_list if call.args[0]]
        return esp.call_args.kwargs, held, released

    def test_adapter_and_port_are_stored_and_unknown_adapters_become_http(self):
        self.assertEqual(stored_adapter(self.settings), HTTP)
        self.settings.setValue("Init/adapter", "TCP")
        self.assertEqual(stored_adapter(self.settings), HTTP)
        self.assertEqual(State.connection(), {"adapter": HTTP, "host": "192.168.4.1", "port": 80})
        State.adapter, State.serial_port = SERIAL, PORT
        self.assertEqual(State.connection(), {"adapter": SERIAL, "serial_port": PORT})
        State.store_state()
        saved = ini(self.directory / "settings.ini")
        self.assertEqual(stored_adapter(saved), SERIAL)
        self.assertEqual(saved.value("Init/serial_port"), PORT)

    def test_fields_follow_the_adapter_and_a_missing_port_stays_selected(self):
        widget = self.form()
        group = widget.initialize_group
        widget.show()
        self.assertTrue(group.host.isVisible() and group.port_line.isVisible())
        self.assertFalse(group.serial_port.isVisible() or group.btn_refresh.isVisible())
        group.adapter.setCurrentText(SERIAL)
        self.assertFalse(group.host.isVisible() or group.port_line.isVisible())
        self.assertFalse(group.layout().labelForField(group.host).isVisible())
        self.assertTrue(group.serial_port.isVisible() and group.btn_refresh.isVisible())
        self.pump_until(lambda: group.serial_port.count() == 2 and group.thread_scan is None)
        group.serial_port.setCurrentIndex(1)
        self.ports = self.ports[:1]
        group.btn_refresh.click()
        self.pump_until(lambda: group.thread_scan is None)
        self.assertEqual(group.serial_port.currentData(), "/dev/cu.other")
        group.adapter.setCurrentText(HTTP)
        self.assertTrue(group.host.isVisible())

    def test_usb_port_is_held_until_another_connection_is_chosen(self):
        form = self.form()
        group = form.initialize_group
        changes = []
        group.connection_changed.connect(lambda status: changes.append(State.connection()))
        group.adapter.setCurrentText(SERIAL)
        group.select_serial_port(PORT)
        status = {"ip": "0.0.0.0", "reset_reason": "brownout", "brownouts": 2, "adc_ready": True}
        connection, held, released = self.initialize(group, status)
        self.assertEqual(connection, {"adapter": SERIAL, "serial_port": PORT})
        self.assertEqual((held, released), ([PORT], []))
        self.assertEqual(State.connection(), connection)
        self.assertEqual(group.status.text(), "Success Connected!")
        self.assertIn("просадки питания", group.problems.text())

        group.adapter.setCurrentText(HTTP)
        group.host.setText("10.0.0.7")
        _, held, released = self.initialize(group, error=DeviceConnectionError("no route"))
        self.assertEqual((held, released), ([], []))
        self.assertEqual(State.adapter, SERIAL)
        self.assertEqual(group.status.text(), "Not connected")
        self.assertEqual(group.problems.text(), "no route")

        _, held, released = self.initialize(group, {"ip": "10.0.0.7"})
        self.assertEqual((held, released), ([], [PORT]))
        self.assertEqual(State.connection(), {"adapter": HTTP, "host": "10.0.0.7", "port": "80"})
        self.assertTrue(group.problems.isHidden())
        self.assertEqual(form.wifi_group.ip.text(), "10.0.0.7")
        self.assertEqual([item["adapter"] for item in changes], [SERIAL, HTTP])

    def test_connection_drafts_are_restored_without_being_applied(self):
        first = self.form()
        first.initialize_group.adapter.setCurrentText(SERIAL)
        first.initialize_group.select_serial_port(PORT)
        first.save_preferences(self.settings)
        second = self.form()
        second.restore_preferences(self.settings)
        self.assertEqual(second.initialize_group.entered_connection(), {"adapter": SERIAL, "serial_port": PORT})
        self.assertEqual(State.adapter, HTTP)
        State.adapter, State.serial_port = SERIAL, PORT
        second.save_preferences(self.settings)
        self.assertFalse(self.settings.contains("ConnectionForm/adapter"))
        self.assertFalse(self.settings.contains("ConnectionForm/serial_port"))

    def test_check_ip_asks_the_device_over_usb(self):
        State.adapter, State.serial_port = SERIAL, PORT
        worker = CheckIPThread(None, mac="68:09:47:9f:21:2c")
        addresses, logs = [], []
        worker.ip.connect(addresses.append)
        worker.log.connect(logs.append)
        with patch("application.widgets.setup_wifi_group.EspAdc") as esp, patch(
            "api.utils.find_ip_by_mac", side_effect=AssertionError("searched the network")
        ):
            esp.return_value.__enter__.return_value.get_wifi.return_value = wifi_state()
            worker.run()
        esp.assert_called_once_with(adapter=SERIAL, serial_port=PORT)
        self.assertEqual(addresses, ["10.0.0.7"])
        self.assertEqual(logs[0]["type"], "info")
        self.assertIn("роутер «lab», IP 10.0.0.7; сеть ESP «esp», IP 192.168.4.1", logs[0]["msg"])
        self.assertEqual(wifi_report(wifi_state(connected=False))[0], "warning")
        self.assertIn("питания", wifi_report(wifi_state(radio_off=True))[1])

    def test_wifi_setup_over_usb_waits_for_the_restarted_device(self):
        State.adapter, State.serial_port = SERIAL, PORT
        worker = SetUpWifiThread(wifi="both", ssid="new", pwd="new-password", parent=None)
        logs = []
        worker.log.connect(logs.append)
        with patch("application.widgets.setup_wifi_group.EspAdc") as esp, patch.object(
            SetUpWifiThread, "RESTART_PAUSE", 0
        ), patch.object(worker.stop_event, "wait", return_value=False):
            device = esp.return_value.__enter__.return_value
            device.get_wifi.side_effect = [
                DeviceConnectionError("booting"),
                wifi_state(connected=False),
                wifi_state(),
            ]
            worker.run()
        device.set_wifi.assert_called_once_with("both", "new", "new-password")
        self.assertEqual(State.ssid, "new")
        self.assertEqual([item["type"] for item in logs], ["info", "info"])
        self.assertIn("IP 10.0.0.7", logs[-1]["msg"])
        self.assertFalse(any("password" in item["msg"] for item in logs))

    def test_window_holds_the_usb_port_and_waits_for_a_blocked_monitor(self):
        State.adapter, State.serial_port = SERIAL, PORT
        entered, unblock = threading.Event(), threading.Event()

        def read_sample():
            entered.set()
            unblock.wait(5)
            raise DeviceConnectionError("closed")

        with patch("application.widgets.measure_group.EspAdc") as esp, patch.multiple(
            "application.app", hold_serial_port=DEFAULT, release_serial_port=DEFAULT
        ) as links:
            device = esp.return_value.__enter__.return_value
            device.get_status.return_value = {"adc_ready": True, "rtc_ready": True}
            device.get_recording.return_value = {"recording": False, "filename": "", "error": ""}
            device.read_sample.side_effect = read_sample
            window = App()
            try:
                links["hold_serial_port"].assert_called_once_with(PORT)
                main = window.centralWidget()
                main.measure_group.start_measure()
                self.assertTrue(entered.wait(3))
                started = time.monotonic()
                self.assertFalse(window.close())
                self.assertLess(time.monotonic() - started, 0.2)
                self.assertTrue(window.isVisible())
                links["release_serial_port"].assert_not_called()
                unblock.set()
                self.pump_until(lambda: not window.isVisible())
                self.assertFalse(any(t.isRunning() for t in window.findChildren(MeasureThread)))
                links["release_serial_port"].assert_called_once_with(PORT)
            finally:
                unblock.set()
                window.deleteLater()
                self.app.sendPostedEvents(window, QtCore.QEvent.DeferredDelete)

    def test_recording_state_is_shared_by_the_monitor_and_the_sd_tab(self):
        with patch.multiple("application.app", hold_serial_port=DEFAULT, release_serial_port=DEFAULT):
            window = App()
            try:
                main = window.centralWidget()
                state = {"recording": True, "filename": "a.txt", "error": ""}
                main.sd_measure_group.recording_changed.emit(state)
                self.assertIn("a.txt", main.monitor_widget.recording.text())
                self.assertEqual(main.measure_group.last_recording, state)
                main.measure_group.recording_changed.emit(dict(state, written=7))
                self.assertIn("записано точек: 7", main.sd_measure_group.status.text())
                changed = main.connection_group.initialize_group.connection_changed
                changed.emit({"recording": dict(state, filename="b.txt")})
                self.assertIn("b.txt", main.sd_measure_group.status.text())
                self.assertIn("b.txt", main.monitor_widget.recording.text())
                changed.emit({})
                self.assertIn("неизвестно", main.sd_measure_group.status.text())
                self.pump_until(window.close)
            finally:
                window.deleteLater()
                self.app.sendPostedEvents(window, QtCore.QEvent.DeferredDelete)


if __name__ == "__main__":
    unittest.main()
