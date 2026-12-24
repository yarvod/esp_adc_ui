import logging
import threading
import time

from PyQt5 import QtWidgets
from PyQt5.QtCore import QThread, pyqtSignal

from api import EspAdc
from api.constants import SERIAL, WIFI_TYPES, WIFI, WIFI_LABELS, DEVICE_MAC, DEVICE_AP_MAC
from api.exceptions import DeviceApiError, DeviceConnectionError

from store.state import State

logger = logging.getLogger(__name__)


def wifi_report(wifi):
    """Return (log level, message) for the state read from the device itself."""
    station, access_point = wifi["station"], wifi["access_point"]
    if wifi["radio_off"]:
        return "error", "Wi-Fi на ESP выключен из-за повторных просадок питания: нужен более мощный блок питания."
    own = f"сеть ESP «{access_point['ssid']}», IP {access_point['ip']}" if access_point["enabled"] else ""
    if station["enabled"] and not station["connected"]:
        return "warning", "ESP не подключена к роутеру" + (f"; доступна {own}" if own else "")
    router = f"роутер «{wifi['ssid']}», IP {station['ip']}" if station["enabled"] else ""
    return "info", "Wi-Fi ESP: " + "; ".join(filter(None, (router, own)))


class SetUpWifiThread(QThread):
    HTTP_PAUSE = 5
    RESTART_PAUSE = 3  # The device restarts one second after its answer.
    RESTART_TIME = 25  # Including the connection to a router.

    log = pyqtSignal(dict)
    ip = pyqtSignal(str)

    def __init__(self, wifi: WIFI_TYPES, ssid: str, pwd: str, parent):
        self.wifi = wifi
        self.ssid = ssid
        self.pwd = pwd
        self.connection = State.connection()
        self.stop_event = threading.Event()
        super().__init__(parent)

    def stop(self):
        self.stop_event.set()

    def run(self):
        try:
            with EspAdc(**self.connection) as daq:
                daq.set_wifi(self.wifi, self.ssid, self.pwd)
                State.wifi = self.wifi
                State.ssid = self.ssid
                State.pwd = self.pwd
                self.log.emit({"type": "info", "msg": "Setting up wifi ..."})
                if self.connection["adapter"] == SERIAL:
                    self._wait_for_wifi(daq)
                elif not self.stop_event.wait(self.HTTP_PAUSE):
                    self.log.emit({"type": "info", "msg": f"Wifi {self.wifi} {self.ssid} is Set up"})
        except Exception as e:
            self.log.emit({"type": "error", "msg": str(e)})

    def _wait_for_wifi(self, daq):
        """The USB port survives the restart, so the device itself reports the result."""
        deadline = time.monotonic() + self.RESTART_TIME
        state, pause = None, self.RESTART_PAUSE
        while time.monotonic() < deadline and not self.stop_event.wait(pause):
            pause = 1
            try:
                state = daq.get_wifi()
            except (DeviceConnectionError, DeviceApiError, OSError):
                continue  # Still starting.
            if state["radio_off"] or not state["station"]["enabled"] or state["station"]["connected"]:
                break
        if self.stop_event.is_set():
            return
        if state is None:
            raise DeviceConnectionError("Настройки Wi-Fi сохранены, но ESP не отвечает по USB после перезапуска")
        level, message = wifi_report(state)
        self.ip.emit(state["ip"])
        self.log.emit({"type": level, "msg": message})


class CheckIPThread(QThread):
    ip = pyqtSignal(str)
    log = pyqtSignal(dict)

    def __init__(self, parent, mac: str):
        super().__init__(parent)
        self.mac = mac
        self.connection = State.connection()

    def run(self):
        try:
            if self.connection["adapter"] == SERIAL:
                with EspAdc(**self.connection) as daq:
                    state = daq.get_wifi()
                level, message = wifi_report(state)
                self.ip.emit(state["ip"])
                self.log.emit({"type": level, "msg": message})
                return
            from api.utils import find_ip_by_mac

            ip = find_ip_by_mac(self.mac)
            if not ip:
                self.ip.emit("Undefined")
                self.log.emit({"type": "error", "msg": f"IP not found for MAC {self.mac}"})
            else:
                self.ip.emit(ip)
                self.log.emit({"type": "info", "msg": f"IP is {ip}"})
        except Exception as e:
            self.log.emit({"type": "error", "msg": str(e)})


class SetUpWifiGroup(QtWidgets.QGroupBox):
    def __init__(self, parent):
        super().__init__(parent)

        layout = QtWidgets.QFormLayout()

        self.thread_setup_wifi = None

        self.setTitle("SetUp WiFi")

        layout = QtWidgets.QFormLayout()

        self.wifi = QtWidgets.QComboBox(self)
        for mode in WIFI:
            self.wifi.addItem(WIFI_LABELS[mode], mode)
        self.wifi.setCurrentIndex(max(0, self.wifi.findData(State.wifi)))
        self.wifi.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.wifi.setMinimumContentsLength(12)

        self.ssid = QtWidgets.QLineEdit(self)
        self.ssid.setText(State.ssid)

        self.pwd = QtWidgets.QLineEdit(self)
        self.pwd.setText(f"{State.pwd}")

        self.mac = QtWidgets.QLineEdit(self)
        self.mac.setText(State.mac)

        self.ip = QtWidgets.QLabel("Undefined", self)

        self.btn_setup = QtWidgets.QPushButton("Set Up WiFi", self)
        self.btn_setup.clicked.connect(self.setup_wifi)

        self.btn_check_ip = QtWidgets.QPushButton("Check IP", self)
        self.btn_check_ip.setToolTip("По USB адрес сообщает сама ESP, по HTTP он ищется в сети по MAC")
        self.btn_check_ip.clicked.connect(self.check_ip)

        layout.addRow("wifi:", self.wifi)
        self.ssid_label = QtWidgets.QLabel(self)
        self.pwd_label = QtWidgets.QLabel(self)
        layout.addRow(self.ssid_label, self.ssid)
        layout.addRow(self.pwd_label, self.pwd)
        layout.addRow("mac:", self.mac)
        layout.addRow("IP:", self.ip)
        layout.addRow(self.btn_setup)
        layout.addRow(self.btn_check_ip)
        self.mode_note = QtWidgets.QLabel(self)
        self.mode_note.setWordWrap(True)
        layout.addRow(self.mode_note)
        self.wifi.currentIndexChanged.connect(self.update_mode_note)
        self.update_mode_note()

        self.setLayout(layout)

    def setup_wifi(self):
        self.thread_setup_wifi = SetUpWifiThread(
            parent=self,
            wifi=self.wifi.currentData(),
            ssid=self.ssid.text(),
            pwd=self.pwd.text(),
        )
        self.thread_setup_wifi.finished.connect(lambda: self.btn_setup.setEnabled(True))
        self.thread_setup_wifi.log.connect(self.set_log)
        self.thread_setup_wifi.ip.connect(self.ip.setText)
        self.thread_setup_wifi.start()
        self.btn_setup.setEnabled(False)

    def update_mode_note(self):
        mode = self.wifi.currentData()
        self.ssid_label.setText("SSID ESP:" if mode == "own" else "SSID роутера:")
        self.pwd_label.setText("Пароль ESP:" if mode == "own" else "Пароль роутера:")
        self.mode_note.setText(
            "ESP создаёт сеть esp (пароль 12345678) и одновременно подключается к указанному роутеру."
            if mode == "both"
            else "ESP создаёт собственную сеть с указанными именем и паролем."
            if mode == "own"
            else "ESP подключается к указанному роутеру; при ошибке создаёт резервную сеть esp."
        )
        self.mac.setToolTip(f"Заводские MAC этой ESP32: роутер (STA) — {DEVICE_MAC}; сеть ESP (AP) — {DEVICE_AP_MAC}.")
        if self.mac.text() in (DEVICE_MAC, DEVICE_AP_MAC):
            self.mac.setText(DEVICE_AP_MAC if mode == "own" else DEVICE_MAC)

    def check_ip(self):
        State.mac = self.mac.text()
        self.thread_check_ip = CheckIPThread(parent=self, mac=State.mac)
        self.thread_check_ip.finished.connect(lambda: self.btn_check_ip.setEnabled(True))
        self.thread_check_ip.ip.connect(self.ip.setText)
        self.thread_check_ip.log.connect(self.set_log)
        self.thread_check_ip.start()
        self.btn_check_ip.setEnabled(False)

    def shutdown(self):
        for thread in self.findChildren(SetUpWifiThread):
            thread.stop()

    @staticmethod
    def set_log(log: dict):
        log_type = log.get("type")
        if not log_type:
            return
        method = getattr(logger, log_type, None)
        if not method:
            return
        method(log.get("msg"))
