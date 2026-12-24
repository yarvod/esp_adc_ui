import logging
import threading
import time

from PyQt5 import QtWidgets
from PyQt5.QtCore import QThread, Qt, pyqtSignal, pyqtSlot

from api import EspAdc
from api.exceptions import DeviceApiError, DeviceConnectionError
from application.device_status import recording_text
from application.mixins.log_mixin import LogMixin
from application.recording_names import recording_filename
from store.state import State


logger = logging.getLogger(__name__)


class SdThread(QThread):
    CONFIRM_TIME = 6
    CONFIRM_INTERVAL = 0.5

    log = pyqtSignal(dict)
    recording = pyqtSignal(object)  # None while the state is unknown

    def __init__(self, parent, command):
        super().__init__(parent)
        self.connection = State.connection()
        self.command = command
        self.stop_event = threading.Event()

    def stop(self):
        self.stop_event.set()

    def run(self):
        commands = {
            "start": self._start_recording,
            "stop": self._stop_recording,
            "status": self._check_status,
            "init": lambda daq: daq.init_sd(),
            "deinit": lambda daq: daq.deinit_sd(),
        }
        try:
            with EspAdc(**self.connection) as daq:
                response = commands[self.command](daq)
            self.log.emit({"type": "info", "msg": response})
        except Exception as e:
            self.log.emit({"type": "error", "msg": str(e)})

    def _start_recording(self, daq):
        filename = recording_filename(daq.get_rtc_time().astimezone())

        def started(state):
            return bool(state["recording"]) and state["filename"].casefold() == filename.casefold()

        try:
            daq.start_record(filename)
        except (DeviceConnectionError, OSError) as exc:
            state = self._confirm(daq, started, exc)
            if not started(state):
                raise DeviceApiError(f"Запись не началась. {recording_text(state)}") from exc
        except DeviceApiError as exc:
            state = self._show_state(daq)
            # A repeated request can find the recording which it has already started.
            if exc.status != 409 or state is None or not started(state):
                raise
        else:
            self.recording.emit({"recording": True, "filename": filename, "error": ""})
        return f"Recording started in {filename}"

    def _stop_recording(self, daq):
        try:
            response = daq.stop_record()
        except (DeviceConnectionError, OSError) as exc:
            state = self._confirm(daq, lambda state: not state["recording"], exc)
            if state["recording"]:
                raise DeviceApiError(f"Запись не остановлена. {recording_text(state)}") from exc
            return f"Recording stopped in {state['filename']}"
        except DeviceApiError:
            self._show_state(daq)
            raise
        self._show_state(daq)
        return response

    def _check_status(self, daq):
        try:
            state = daq.get_recording()
        except Exception:
            self.recording.emit(None)
            raise
        self.recording.emit(state)
        return recording_text(state)

    def _show_state(self, daq):
        try:
            state = daq.get_recording()
        except (DeviceApiError, DeviceConnectionError, OSError):
            state = None
        self.recording.emit(state)
        return state

    def _confirm(self, daq, expected, cause):
        """A lost answer does not tell whether the command was executed, so ask the device."""
        self.log.emit({"type": "warning", "msg": f"Ответ ESP не получен, проверяю состояние записи… ({cause})"})
        deadline = time.monotonic() + self.CONFIRM_TIME
        state = None
        while True:
            try:
                state = daq.get_recording()
                if expected(state):
                    break
            except (DeviceApiError, DeviceConnectionError, OSError):
                pass
            # The device can still be executing the command: opening a file takes time.
            if time.monotonic() >= deadline or self.stop_event.wait(self.CONFIRM_INTERVAL):
                break
        self.recording.emit(state)
        if state is None:
            raise DeviceConnectionError(
                "Нет связи с ESP: состояние записи на SD неизвестно. Нажмите Check status после восстановления связи."
            ) from cause
        return state


class SdMeasureGroup(QtWidgets.QGroupBox, LogMixin):
    recording_changed = pyqtSignal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self.logger = logger
        self.thread = None
        self.setTitle("SD Measure")
        layout = QtWidgets.QVBoxLayout()

        hlayout_buttons = QtWidgets.QHBoxLayout()
        hlayout_buttons_sd = QtWidgets.QHBoxLayout()

        self.btn_start = QtWidgets.QPushButton("Start", self)
        self.btn_start.setToolTip("Имя файла содержит время RTC в часовом поясе компьютера и смещение от UTC")
        self.btn_start.clicked.connect(lambda: self.execute("start"))

        self.btn_stop = QtWidgets.QPushButton("Stop", self)
        self.btn_stop.clicked.connect(lambda: self.execute("stop"))

        self.btn_check_status = QtWidgets.QPushButton("Check status", self)
        self.btn_check_status.clicked.connect(lambda: self.execute("status"))

        self.btn_init_sd = QtWidgets.QPushButton("Init SD", self)
        self.btn_init_sd.clicked.connect(lambda: self.execute("init"))

        self.btn_deinit_sd = QtWidgets.QPushButton("Deinit SD", self)
        self.btn_deinit_sd.clicked.connect(lambda: self.execute("deinit"))

        hlayout_buttons.addWidget(self.btn_start)
        hlayout_buttons.addWidget(self.btn_stop)
        hlayout_buttons.addWidget(self.btn_check_status)
        hlayout_buttons_sd.addWidget(self.btn_init_sd)
        hlayout_buttons_sd.addWidget(self.btn_deinit_sd)

        self.status = QtWidgets.QLabel(recording_text(None), self)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)

        layout.addLayout(hlayout_buttons)
        layout.addLayout(hlayout_buttons_sd)
        layout.addWidget(self.status)
        layout.addStretch()

        self.setLayout(layout)

    def execute(self, command):
        # One command at a time: a Stop overtaking a slow Start would leave the recording running.
        if self.thread is not None:
            return
        self.thread = SdThread(self, command)
        self.thread.log.connect(self.set_log)
        self.thread.recording.connect(self.show_recording)
        self.thread.recording.connect(self.recording_changed)
        self.thread.finished.connect(self._finished)
        self._set_busy(True)
        self.thread.start()

    @pyqtSlot()
    def _finished(self):
        self.thread.deleteLater()
        self.thread = None
        self._set_busy(False)

    def _set_busy(self, busy):
        for button in (
            self.btn_start,
            self.btn_stop,
            self.btn_check_status,
            self.btn_init_sd,
            self.btn_deinit_sd,
        ):
            button.setEnabled(not busy)

    @pyqtSlot(object)
    def show_recording(self, recording):
        self.status.setText(recording_text(recording))

    def shutdown(self):
        if self.thread is not None:
            self.thread.stop()
