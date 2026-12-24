import os
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtWidgets

from api.exceptions import DeviceApiError, DeviceConnectionError
from application.device_status import recording_changes, recording_text
from application.widgets import MeasureGroup, MonitorGroup, PlotWidget
from application.widgets.measure_group import MeasureThread
from store.state import State


class FakeDevice:
    """Scripted device: the monitor thread calls it, the test changes its state."""

    def __init__(self):
        self.online = True
        self.booted_at = time.monotonic() - 1000
        self.reset_reason = "power_on"
        self.old_firmware = False
        self.adc_ready = True
        self.recording = {"recording": False, "filename": "", "error": "", "written": 0, "dropped": 0}
        self.answer_time = 0
        self.blocked = threading.Event()
        self.unblock = threading.Event()
        self.calls = []
        self.connections = []

    def factory(self, **connection):
        self.connections.append(connection)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.calls.append("close")

    def _answer(self, name):
        self.calls.append(name)
        if self.answer_time:
            time.sleep(self.answer_time)
        if not self.online:
            raise DeviceConnectionError("cable unplugged")

    def restart(self, reason):
        self.booted_at = time.monotonic()
        self.reset_reason = reason

    def get_status(self):
        self._answer("status")
        status = {"device": "esp_adc", "api_version": 1, "adc_ready": self.adc_ready, "rtc_ready": True}
        if not self.old_firmware:
            uptime_ms = (time.monotonic() - self.booted_at) * 1000
            status.update(uptime_ms=uptime_ms, reset_reason=self.reset_reason, output_hz=100)
        return status

    def get_recording(self):
        self._answer("recording")
        keys = ("recording", "filename", "error") if self.old_firmware else self.recording
        return {key: self.recording[key] for key in keys}

    def read_sample(self):
        self._answer("sample")
        if self.blocked.is_set():
            self.unblock.wait(5)
        if not self.adc_ready:
            raise DeviceApiError("ADS1115 or RTC sample unavailable", 503, "not_ready")
        return int(time.time() * 1000), (1.0, 2.0, 3.0)


class MonitorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.device = FakeDevice()
        for patcher in (
            patch("application.widgets.measure_group.EspAdc", side_effect=self.device.factory),
            patch.multiple(State, duration=60, rps=100, is_plot_data=True, plot_window=50),
            patch.multiple(
                MeasureThread, RECONNECT_DELAYS=(0.01, 0.02), RECORDING_INTERVAL=0.02, NOT_READY_INTERVAL=0.05
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.window = QtWidgets.QWidget()
        self.monitor = MonitorGroup(self.window)
        self.plot = PlotWidget(self.window)
        self.group = MeasureGroup(self.window, plot_widget=self.plot, monitor_widget=self.monitor)
        self.addCleanup(self.close)
        capture = self.assertLogs(level="INFO")
        self.logs = capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def close(self):
        self.device.unblock.set()
        self.group.stop_measure()
        self.pump_until(lambda: not self.group.findChildren(MeasureThread))
        self.window.deleteLater()
        self.app.processEvents()

    def pump_until(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(condition(), "\n".join(self.logs.output))

    def log_lines(self, text):
        return [line for line in self.logs.output if text in line]

    def points(self):
        return self.device.calls.count("sample")

    def start(self):
        self.group.start_measure()
        self.pump_until(lambda: "N\\A" not in self.monitor.ai1.text())

    def lose_connection(self, attempts=4):
        self.device.online = False
        self.pump_until(lambda: self.log_lines("потеряна"))
        before = self.device.calls.count("status")
        self.pump_until(lambda: self.device.calls.count("status") >= before + attempts)

    def test_finishes_with_an_error_when_the_device_never_answered(self):
        self.device.online = False
        self.group.start_measure()
        self.assertFalse(self.group.btn_start.isEnabled())
        self.pump_until(lambda: self.group.thread_measure is None)
        self.assertEqual(self.device.calls, ["status", "close"])
        self.assertEqual(len(self.log_lines("cable unplugged")), 1)
        self.assertEqual(len(self.log_lines("Measure finished due to Error!")), 1)
        self.assertTrue(self.group.btn_start.isEnabled())
        self.assertFalse(State.is_measuring)

    def test_reconnects_after_a_loss_with_one_line_per_transition(self):
        self.start()
        self.assertEqual(self.device.connections[0]["timeout"], 3)
        self.lose_connection()
        self.assertIn("переподключение", self.monitor.link.text())
        self.assertIn("неизвестно", self.monitor.recording.text())
        self.device.online = True
        self.pump_until(lambda: self.log_lines("восстановлена"))
        count = self.points()
        self.pump_until(lambda: self.points() > count + 3)
        self.assertIsNotNone(self.group.thread_measure)
        self.assertEqual(len(self.log_lines("потеряна")), 1)
        self.assertEqual(len(self.log_lines("восстановлена")), 1)
        self.assertEqual(self.log_lines("перезапустилась"), [])
        self.assertEqual(self.log_lines("RTC time updated"), [])
        self.assertIn("установлена", self.monitor.link.text())
        # The same adapter is used again: a new one could reopen the serial port.
        self.assertEqual(len(self.device.connections), 1)

    def test_reports_the_reason_of_a_restart(self):
        self.start()
        self.lose_connection(1)
        self.device.restart("brownout")
        self.device.online = True
        self.pump_until(lambda: self.log_lines("перезапустилась"))
        self.assertIn("просадка питания", self.log_lines("перезапустилась")[0])

    def test_notices_a_restart_hidden_by_a_slow_answer(self):
        with patch.object(MeasureThread, "SLOW_ANSWER", 0.05):
            self.start()
            self.device.blocked.set()
            time.sleep(0.05)
            self.device.restart("watchdog")
            time.sleep(0.06)
            self.device.blocked.clear()
            self.device.unblock.set()
            self.pump_until(lambda: self.log_lines("перезапустилась"))
        self.assertEqual(self.log_lines("потеряна"), [])

    def test_old_firmware_without_uptime_and_counters_keeps_working(self):
        self.device.old_firmware = True
        self.device.recording.update(recording=True, filename="old.txt")
        self.start()
        self.pump_until(lambda: "old.txt" in self.monitor.recording.text())
        self.assertNotIn("записано", self.monitor.recording.text())
        self.lose_connection(1)
        self.device.online = True
        self.pump_until(lambda: self.log_lines("восстановлена"))
        self.assertEqual(self.log_lines("перезапустилась"), [])

    def test_stop_is_immediate_during_a_pause_and_a_blocked_request(self):
        with patch.object(MeasureThread, "RECONNECT_DELAYS", (30,)):
            self.start()
            self.device.online = False
            self.pump_until(lambda: self.log_lines("потеряна"))
            worker = self.group.thread_measure
            started = time.monotonic()
            self.group.btn_stop.click()
            self.assertTrue(worker.wait(300))
            self.assertLess(time.monotonic() - started, 0.3)
            self.assertTrue(self.group.btn_start.isEnabled())

        self.device.online = True
        self.group.start_measure()
        self.device.blocked.set()
        count = self.points()
        self.pump_until(lambda: self.points() > count)
        blocked = self.group.thread_measure
        self.group.btn_stop.click()
        self.assertTrue(self.group.btn_start.isEnabled())
        self.assertIsNone(self.group.thread_measure)
        # The next session must not be affected by the end of the blocked request.
        self.device.blocked.clear()
        self.group.start_measure()
        current = self.group.thread_measure
        self.device.unblock.set()
        self.assertTrue(blocked.wait(1000))
        self.app.processEvents()
        self.assertIs(self.group.thread_measure, current)
        self.assertFalse(self.group.btn_start.isEnabled())

    def test_duration_ends_during_a_connection_loss(self):
        State.duration = 0.3
        self.group.start_measure()
        self.pump_until(lambda: self.points() > 0)
        self.device.online = False
        self.pump_until(lambda: self.group.thread_measure is None, timeout=2)
        self.assertEqual(len(self.log_lines("Measure finished successfully!")), 1)

    def test_waits_for_the_adc_and_reports_it_once(self):
        self.device.adc_ready = False
        self.group.start_measure()
        self.pump_until(lambda: self.log_lines("не готовы АЦП"))
        statuses = self.device.calls.count("status")
        self.pump_until(lambda: self.device.calls.count("status") > statuses + 2)
        self.assertEqual(len(self.log_lines("не готовы АЦП")), 1)
        self.assertIn("Нет измерений", self.monitor.link.text())
        self.device.adc_ready = True
        self.pump_until(lambda: self.log_lines("возобновлены"))
        self.assertIn("установлена", self.monitor.link.text())

    def test_requests_follow_the_schedule(self):
        State.rps = 20
        self.group.rps.setValue(20)
        self.device.answer_time = 0.03
        with patch.object(MeasureThread, "RECORDING_INTERVAL", 60):
            self.group.start_measure()
            self.pump_until(lambda: self.points() > 0)
            count, started = self.points(), time.monotonic()
            self.pump_until(lambda: time.monotonic() - started >= 1)
        # A pause of 1/RpS after every answer would give only 12 requests.
        self.assertGreaterEqual(self.points() - count, 16)
        self.assertLessEqual(self.points() - count, 22)

    def test_recording_is_shown_and_only_transitions_are_logged(self):
        self.start()
        self.pump_until(lambda: "остановлена" in self.monitor.recording.text())
        states = []
        self.group.recording_changed.connect(states.append)
        self.device.recording.update(recording=True, filename="a.txt", written=10)
        self.pump_until(lambda: "записано точек: 10" in self.monitor.recording.text())
        self.device.recording.update(written=20, dropped=5, error="Card write failed")
        self.pump_until(lambda: "потеряно: 5 · ошибка: Card write failed" in self.monitor.recording.text())
        self.device.recording.update(written=30, dropped=7)
        self.pump_until(lambda: "потеряно: 7" in self.monitor.recording.text())
        self.assertEqual(states[-1]["dropped"], 7)
        self.device.recording.update(error="")
        self.pump_until(lambda: self.log_lines("продолжается"))
        self.device.recording.update(recording=False)
        self.pump_until(lambda: self.log_lines("остановлена"))
        for text in ("Идёт запись на SD: a.txt", "Ошибка записи на SD: Card write failed", "потеряно точек: 5"):
            self.assertEqual(len(self.log_lines(text)), 1, text)


class MonitorPartsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def test_recording_transitions(self):
        idle = {"recording": False, "filename": "", "error": ""}
        active = {"recording": True, "filename": "a.txt", "error": "", "written": 1, "dropped": 0}
        self.assertEqual(recording_changes(None, idle), [])
        self.assertEqual(recording_changes(active, dict(active, written=9)), [])
        self.assertEqual(recording_changes(idle, active), [("info", "Идёт запись на SD: a.txt")])
        self.assertEqual(recording_changes(active, dict(active, filename="b.txt"))[0][1], "Идёт запись на SD: b.txt")
        failed = recording_changes(active, dict(active, recording=False, error="Partial write"))
        self.assertEqual(failed, [("error", "Запись на SD в a.txt остановлена из-за ошибки: Partial write")])
        self.assertIn("неизвестно", recording_text(None))

    def test_a_slow_answer_is_not_a_clock_change(self):
        thread = MeasureThread(None, rps=1)
        thread.previous_timestamp, thread.previous_sent, thread.previous_read = 100_000, 10.0, 10.1
        self.assertFalse(thread._is_clock_change(101_000, 11.0, 14.0))
        self.assertFalse(thread._is_clock_change(104_000, 11.0, 14.0))
        self.assertTrue(thread._is_clock_change(99_000, 11.0, 11.1))
        self.assertTrue(thread._is_clock_change(200_000, 11.0, 11.1))
        thread._check_status({"output_hz": 0.1})
        self.assertFalse(thread._is_clock_change(110_000, 11.0, 11.1))

    @patch.multiple(State, plot_window=50)
    def test_plot_buffers_are_bounded_and_drawing_is_limited(self):
        plot = PlotWidget(None)
        self.addCleanup(plot.deleteLater)
        with patch.object(plot, "redraw", wraps=plot.redraw) as redraw:
            plot.redraw_timer.timeout.disconnect()
            plot.redraw_timer.timeout.connect(redraw)
            started = time.monotonic()
            count = 0
            while time.monotonic() - started < 0.5:
                plot.add_plots([{"channel": c, "voltage": c, "time": count} for c in (1, 2, 3)])
                count += 1
                self.app.processEvents()
                time.sleep(0.001)
            self.assertGreater(count, 100)
            self.assertGreater(redraw.call_count, 1)
            self.assertLessEqual(redraw.call_count, 11)
        self.assertEqual([len(points) for points in plot.buffers.values()], [50, 50, 50])
        plot.redraw()
        items = plot.get_plot_items()
        self.assertEqual(set(items), {"AI1", "AI2", "AI3"})
        self.assertEqual(list(items["AI2"].xData), list(range(count - 50, count)))

        State.plot_window = 10
        plot.add_plots([{"channel": 1, "voltage": 0, "time": count}])
        self.assertEqual(len(plot.buffers[1]), 10)
        plot.clear()
        self.assertFalse(plot.redraw_timer.isActive())
        self.assertEqual(plot.get_plot_items(), {})
        self.assertEqual(plot.buffers, {})


if __name__ == "__main__":
    unittest.main()
