import logging
import threading
import time
from typing import Dict, Optional

from PyQt5 import QtWidgets, QtCore
from PyQt5.QtCore import pyqtSignal

from api import EspAdc
from api.exceptions import DeviceApiError, DeviceConnectionError
from application.device_status import recording_changes, reset_reason_text
from store.state import State

logger = logging.getLogger(__name__)


class MeasureThread(QtCore.QThread):
    REQUEST_TIMEOUT = 3
    RECONNECT_DELAYS = (0.5, 1, 2, 4, 5)
    RECORDING_INTERVAL = 2
    NOT_READY_INTERVAL = 2
    SLOW_ANSWER = 1

    data_plot = pyqtSignal(list)
    log = pyqtSignal(dict)
    clock_changed = pyqtSignal()
    link = pyqtSignal(str, bool)  # text, problem
    recording = pyqtSignal(object)  # None while the state is unknown

    def __init__(self, parent, rps: int):
        super().__init__(parent)
        self.connection = State.connection()
        self.duration = State.duration
        self.rps = rps
        self.failed = False
        self.stop_event = threading.Event()
        self.lost_at = None
        self.answered_at = None
        self.unavailable_since = None
        self.fault_reported = False
        self.first_timestamp = None
        self.previous_timestamp = None
        self.previous_sent = None
        self.previous_read = None
        self.clock_tolerance = 2

    def stop(self):
        # A queued slot cannot interrupt the polling loop.
        self.stop_event.set()

    def _report(self, level, message):
        if not self.stop_event.is_set():
            self.log.emit({"type": level, "msg": message})

    def run(self) -> None:
        try:
            with EspAdc(**self.connection, timeout=self.REQUEST_TIMEOUT) as daq:
                self._check_status(daq.get_status())
                self._report("info", "Device Connected!")
                self.link.emit("Связь с ESP установлена", False)
                self._poll(daq)
        except Exception as e:
            self.failed = True
            self._report("error", str(e))

    def _poll(self, daq):
        now = time.monotonic()
        deadline = now + self.duration
        sample_due = recording_due = now
        attempt = 0
        while not self.stop_event.is_set() and now < deadline:
            try:
                if self.lost_at is not None:
                    self._reconnect(daq)
                if time.monotonic() >= recording_due:
                    recording_due = time.monotonic() + self.RECORDING_INTERVAL
                    self._read_recording(daq)
                started = time.monotonic()
                self._read_sample(daq)
                if time.monotonic() - started > self.SLOW_ANSWER:
                    # Over USB a request can survive a restart of the device.
                    self._read_status(daq)
            except (DeviceConnectionError, OSError) as exc:
                self._connection_lost(exc)
                sample_due = time.monotonic() + self.RECONNECT_DELAYS[min(attempt, len(self.RECONNECT_DELAYS) - 1)]
                recording_due = sample_due
                attempt += 1
            else:
                attempt = 0
                self.answered_at = time.monotonic()
                # Keep the requested rate; after a delay continue from now without a burst.
                sample_due = max(sample_due + 1 / self.rps, self.answered_at)
            self.stop_event.wait(max(0.0, min(sample_due, deadline) - time.monotonic()))
            now = time.monotonic()

    def _connection_lost(self, exc):
        if self.lost_at is not None:
            return
        self.lost_at = time.monotonic()
        self.unavailable_since = None
        self.fault_reported = False
        self.recording.emit(None)
        self.link.emit("Нет связи с ESP, переподключение…", True)
        self._report("warning", f"Связь с ESP потеряна, переподключение… ({exc})")

    def _reconnect(self, daq):
        try:
            status = daq.get_status()
        except DeviceApiError as exc:
            raise DeviceConnectionError(str(exc)) from exc  # Still starting or out of memory.
        pause = time.monotonic() - self.answered_at
        self.lost_at = None
        self.link.emit("Связь с ESP установлена", False)
        self._report("info", f"Связь с ESP восстановлена (перерыв {pause:.0f} с)")
        self._check_status(status)

    def _read_status(self, daq):
        try:
            status = daq.get_status()
        except DeviceApiError:
            return None
        self._check_status(status)
        return status

    def _check_status(self, status):
        now = time.monotonic()
        uptime_ms = status.get("uptime_ms")
        # The device started after its last answer: comparing raw uptimes would miss
        # a restart if the previous value was read long ago.
        if uptime_ms is not None and self.answered_at is not None and now - uptime_ms / 1000 > self.answered_at:
            self._report("warning", f"ESP перезапустилась: {reset_reason_text(status)}")
        self.answered_at = now
        if status.get("output_hz"):
            # The latest point can be as old as one averaging window.
            self.clock_tolerance = 2 + 1 / status["output_hz"]

    def _read_recording(self, daq):
        try:
            self.recording.emit(daq.get_recording())
        except DeviceApiError:
            self.recording.emit(None)

    def _read_sample(self, daq):
        sent_at = time.monotonic()
        try:
            timestamp_ms, data = daq.read_sample()
        except DeviceApiError as exc:
            self._sample_unavailable(daq, exc)
            return
        self.unavailable_since = None
        if self.fault_reported:
            self.fault_reported = False
            self.link.emit("Связь с ESP установлена", False)
            self._report("info", "Измерения ESP возобновлены")
        read_at = time.monotonic()
        if timestamp_ms == self.previous_timestamp:
            return  # Polling can be faster than acquisition; only plot new points.
        if self.first_timestamp is None:
            self.first_timestamp = timestamp_ms
        elif self._is_clock_change(timestamp_ms, sent_at, read_at):
            self.first_timestamp = timestamp_ms
            self.clock_changed.emit()
            self._report("info", "RTC time updated; plot timer restarted")
        self.previous_timestamp = timestamp_ms
        self.previous_sent = sent_at
        self.previous_read = read_at
        duration = (timestamp_ms - self.first_timestamp) / 1000
        self.data_plot.emit(
            [
                {"channel": channel, "voltage": voltage, "time": duration, "timestamp_ms": timestamp_ms}
                for channel, voltage in enumerate(data, 1)
            ]
        )

    def _is_clock_change(self, timestamp_ms, sent_at, read_at):
        step = (timestamp_ms - self.previous_timestamp) / 1000
        # A slow answer is not a clock change: the point was taken between the request and the answer.
        earliest = sent_at - self.previous_read - self.clock_tolerance
        latest = read_at - self.previous_sent + self.clock_tolerance
        return step < 0 or not earliest <= step <= latest

    def _sample_unavailable(self, daq, exc):
        now = time.monotonic()
        if self.unavailable_since is None:
            self.unavailable_since = now
        if now - self.unavailable_since < self.NOT_READY_INTERVAL:
            return
        self.unavailable_since = now
        reason = str(exc)
        status = self._read_status(daq)
        if status is not None:
            names = (("adc_ready", "АЦП"), ("rtc_ready", "часы RTC"))
            missing = [name for key, name in names if status.get(key) is False]
            if missing:
                reason = f"не готовы {', '.join(missing)}"
            elif exc.status == 503 and exc.code == "not_ready":
                return  # A long averaging window legitimately has no completed point yet.
        if not self.fault_reported:
            self.fault_reported = True
            self.link.emit(f"Нет измерений: {reason}", True)
            self._report("warning", f"Нет измерений ESP: {reason}. Мониторинг ждёт восстановления.")


class MeasureGroup(QtWidgets.QGroupBox):
    recording_changed = pyqtSignal(object)

    def __init__(self, parent, plot_widget=None, monitor_widget=None):
        super().__init__(parent)
        self.thread_measure = None
        self.last_recording = None
        self.plot_widget = plot_widget
        self.monitor_widget = monitor_widget
        self.setTitle("Monitor")

        vlayout = QtWidgets.QVBoxLayout()
        hlayout = QtWidgets.QHBoxLayout()
        flayout = QtWidgets.QFormLayout()

        self.duration = QtWidgets.QSpinBox(self)
        self.duration.setRange(1, 100000)
        self.duration.setValue(State.duration)
        self.duration.valueChanged.connect(self.set_duration)

        self.is_plot_data = QtWidgets.QCheckBox(self)
        self.is_plot_data.setText("Plot data")
        self.is_plot_data.setToolTip("Plotting might take a lot CPU resources!")
        self.is_plot_data.setChecked(State.is_plot_data)
        self.is_plot_data.stateChanged.connect(self.set_is_plot_data)

        self.plot_window = QtWidgets.QSpinBox(self)
        self.plot_window.setRange(1, 10000)
        self.plot_window.setValue(State.plot_window)
        self.plot_window.valueChanged.connect(self.set_plot_window)

        self.rps = QtWidgets.QSpinBox(self)
        self.rps.setToolTip("Requests per Second")
        self.rps.setRange(1, 100)
        self.rps.setValue(State.rps)
        self.rps.valueChanged.connect(self.set_rps)

        flayout.setLabelAlignment(QtCore.Qt.AlignmentFlag.AlignLeft)
        flayout.setFormAlignment(QtCore.Qt.AlignmentFlag.AlignLeft)
        flayout.addRow("Monitor Time, s:", self.duration)
        flayout.addRow("RpS:", self.rps)
        flayout.addRow(self.is_plot_data, self.plot_window)

        self.btn_start = QtWidgets.QPushButton("Start", self)
        self.btn_start.clicked.connect(self.start_measure)
        self.btn_stop = QtWidgets.QPushButton("Stop", self)
        self.btn_stop.clicked.connect(self.stop_measure)
        hlayout.addWidget(self.btn_start)
        hlayout.addWidget(self.btn_stop)

        vlayout.addLayout(flayout)
        vlayout.addLayout(hlayout)

        self.setLayout(vlayout)

    def start_measure(self):
        if self.thread_measure is not None:
            return
        if self.plot_widget is not None:
            self.plot_widget.clear()
        if self.monitor_widget is not None:
            self.monitor_widget.reset_values()
        self.show_link("Подключение к ESP…")
        self.thread_measure = MeasureThread(self, rps=self.rps.value())
        self.thread_measure.data_plot.connect(self.plot_data)
        self.thread_measure.log.connect(self.set_log)
        self.thread_measure.link.connect(self._link_changed)
        self.thread_measure.recording.connect(self._recording_received)
        self.thread_measure.clock_changed.connect(self._clock_changed)
        self.thread_measure.finished.connect(self._thread_finished)
        self.btn_start.setEnabled(False)
        State.is_measuring = True
        self.thread_measure.start()

    def stop_measure(self):
        if self.thread_measure is None:
            return
        self.thread_measure.stop()
        # The last request can take seconds to time out: it ends in the background.
        self.finish_measure()

    @QtCore.pyqtSlot()
    def _thread_finished(self):
        worker = self.sender()
        if worker is self.thread_measure:
            self.finish_measure(int(worker.failed))
        worker.deleteLater()

    def finish_measure(self, code: int = 0):
        self.thread_measure = None
        State.is_measuring = False
        self.btn_start.setEnabled(True)
        if code == 0:
            self.show_link("Мониторинг остановлен")
            logger.info("Measure finished successfully!")
        else:
            self.show_link("Мониторинг остановлен из-за ошибки", True)
            logger.error("Measure finished due to Error!")

    def show_link(self, text: str, problem: bool = False):
        if self.monitor_widget is not None:
            self.monitor_widget.show_link(text, problem)

    @QtCore.pyqtSlot(str, bool)
    def _link_changed(self, text, problem):
        if self.sender() is self.thread_measure:
            self.show_link(text, problem)

    @QtCore.pyqtSlot()
    def _clock_changed(self):
        if self.sender() is self.thread_measure and self.plot_widget is not None:
            self.plot_widget.clear()

    @QtCore.pyqtSlot(object)
    def _recording_received(self, recording):
        if self.sender() is not self.thread_measure:
            return
        if recording is not None:
            for level, message in recording_changes(self.last_recording, recording):
                getattr(logger, level)(message)
        self.update_recording(recording)
        self.recording_changed.emit(recording)

    def update_recording(self, recording: Optional[Dict]):
        """Show the state of the SD recording without reporting it in the log."""
        if recording is not None:
            self.last_recording = recording
        if self.monitor_widget is not None:
            self.monitor_widget.show_recording(recording)

    @QtCore.pyqtSlot(list)
    def plot_data(self, data: list):
        if self.sender() is not self.thread_measure:
            return  # A stopped monitor can still deliver its last point.
        if self.is_plot_data.isChecked() and self.plot_widget is not None:
            self.plot_widget.add_plots(data)
        if self.monitor_widget is not None:
            self.monitor_widget.add_data(data)

    @staticmethod
    def set_duration(value):
        State.duration = int(value)

    @staticmethod
    def set_rps(value):
        State.rps = int(value)

    def set_is_plot_data(self, state):
        if state == QtCore.Qt.CheckState.Checked:
            State.is_plot_data = True
            return
        State.is_plot_data = False

    @staticmethod
    def set_plot_window(value):
        State.plot_window = int(value)

    @staticmethod
    def set_log(log: Dict):
        log_type = log.get("type")
        if not log_type:
            return
        method = getattr(logger, log_type, None)
        if not method:
            return
        method(log.get("msg"))
