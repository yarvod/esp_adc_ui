import logging

from PyQt5 import QtWidgets
from PyQt5.QtCore import QThread, Qt, pyqtSignal, pyqtSlot

from api import EspAdc
from api.constants import ADAPTERS, HTTP, SERIAL
from api.serial_adapter import hold_serial_port, release_serial_port
from application.device_status import device_warnings
from application.widgets.thermostat import PortScanThread

from store.state import State

logger = logging.getLogger(__name__)


class InitializeThread(QThread):
    connected = pyqtSignal(dict, dict)  # connection, device status
    error = pyqtSignal(str)

    def __init__(self, connection: dict, parent):
        self.connection = connection
        super().__init__(parent)

    def run(self):
        try:
            with EspAdc(**self.connection) as daq:
                status = daq.get_status()
                # Opening a port again can reset the ESP, so keep it open for the next operations.
                hold_serial_port(self.connection.get("serial_port"))
            self.connected.emit(self.connection, status)
        except Exception as e:
            self.error.emit(str(e))


class InitializeGroup(QtWidgets.QGroupBox):
    connection_changed = pyqtSignal(dict)  # device status

    def __init__(self, parent):
        super(InitializeGroup, self).__init__(parent)

        self.thread_initialize = None
        self.thread_scan = None

        self.setTitle("Device init")

        layout = QtWidgets.QFormLayout()
        layout.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)

        self.host = QtWidgets.QLineEdit(self)
        self.host.setText(State.host)

        self.adapter = QtWidgets.QComboBox(self)
        self.adapter.addItems(ADAPTERS.keys())
        self.adapter.setCurrentText(State.adapter)
        self.adapter.setToolTip("HTTP — по сети Wi-Fi; USB — по кабелю, без Wi-Fi")

        self.port_line = QtWidgets.QLineEdit(self)
        self.port_line.setText(f"{State.port}")

        self.serial_port = QtWidgets.QComboBox(self)
        self.serial_port.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.serial_port.setMinimumContentsLength(12)
        self.serial_port.currentTextChanged.connect(self.serial_port.setToolTip)
        self.select_serial_port(State.serial_port)
        self.btn_refresh = QtWidgets.QPushButton("Обновить порты", self)
        self.btn_refresh.clicked.connect(self.refresh_ports)

        self.status = QtWidgets.QLabel("Not initialized", self)
        self.problems = QtWidgets.QLabel(self)
        self.problems.setStyleSheet("color: #d62728;")
        self.problems.setTextFormat(Qt.PlainText)
        self.problems.setWordWrap(True)
        self.btnInitialize = QtWidgets.QPushButton("Initialize", self)
        self.btnInitialize.clicked.connect(self.initialize)

        layout.addRow("Device:", QtWidgets.QLabel("ESP32 ADC", self))
        layout.addRow("Adapter:", self.adapter)
        layout.addRow("Host:", self.host)
        layout.addRow("Port:", self.port_line)
        layout.addRow("USB port:", self.serial_port)
        layout.addRow(self.btn_refresh)
        layout.addRow("Status:", self.status)
        layout.addRow(self.problems)
        layout.addRow(self.btnInitialize)

        self.setLayout(layout)
        self.problems.hide()
        self.adapter.currentTextChanged.connect(self.show_adapter_fields)
        self.show_adapter_fields()
        # Requests are independent for both adapters, including during monitoring.

    def show_adapter_fields(self):
        adapter = self.adapter.currentText()
        for field, owner in (
            (self.host, HTTP),
            (self.port_line, HTTP),
            (self.serial_port, SERIAL),
            (self.btn_refresh, SERIAL),
        ):
            field.setVisible(adapter == owner)
            label = self.layout().labelForField(field)
            if label is not None:
                label.setVisible(adapter == owner)
        if adapter == SERIAL and self.isVisible():
            self.refresh_ports()

    def showEvent(self, event):
        super().showEvent(event)
        if self.adapter.currentText() == SERIAL:
            self.refresh_ports()

    def select_serial_port(self, port: str):
        if port and self.serial_port.findData(port) < 0:
            self.serial_port.addItem(port, port)
        self.serial_port.setCurrentIndex(max(0, self.serial_port.findData(port)))

    def refresh_ports(self):
        if self.thread_scan is not None:
            return
        self.btn_refresh.setEnabled(False)
        self.thread_scan = PortScanThread(self)
        self.thread_scan.ports.connect(self._ports_ready)
        self.thread_scan.error.connect(logger.error)
        self.thread_scan.finished.connect(self._scan_finished)
        self.thread_scan.start()

    @pyqtSlot(object)
    def _ports_ready(self, ports):
        selected = self.serial_port.currentData()
        self.serial_port.clear()
        for device, description in ports:
            self.serial_port.addItem(f"{device} ({description})", device)
        # Keep the chosen port in the list even while the cable is unplugged.
        self.select_serial_port(selected)

    @pyqtSlot()
    def _scan_finished(self):
        self.thread_scan.deleteLater()
        self.thread_scan = None
        self.btn_refresh.setEnabled(True)

    def entered_connection(self) -> dict:
        if self.adapter.currentText() == SERIAL:
            return {"adapter": SERIAL, "serial_port": self.serial_port.currentData() or ""}
        return {"adapter": HTTP, "host": self.host.text(), "port": self.port_line.text()}

    def initialize(self):
        if self.thread_initialize is not None:
            return
        self.thread_initialize = InitializeThread(self.entered_connection(), self)
        self.thread_initialize.connected.connect(self._connected)
        self.thread_initialize.error.connect(self._show_error)
        self.thread_initialize.finished.connect(self._initialize_finished)
        self.status.setText("Подключение…")
        self.show_problems([])
        self.btnInitialize.setEnabled(False)
        self.thread_initialize.start()

    @pyqtSlot(dict, dict)
    def _connected(self, connection, status):
        previous = State.connection()
        for name, value in connection.items():
            setattr(State, name, value)
        if previous.get("serial_port") != connection.get("serial_port"):
            release_serial_port(previous.get("serial_port"))
        self.status.setText("Success Connected!")
        logger.info("Подключено к ESP: %s", connection.get("serial_port") or connection.get("host"))
        warnings = device_warnings(status)
        self.show_problems(warnings)
        for warning in warnings:
            logger.warning(warning)
        self.connection_changed.emit(status)

    @pyqtSlot(str)
    def _show_error(self, message):
        self.status.setText("Not connected")
        self.show_problems([message])
        logger.error(message)

    def show_problems(self, messages):
        self.problems.setText("\n".join(messages))
        self.problems.setVisible(bool(messages))

    @pyqtSlot()
    def _initialize_finished(self):
        self.thread_initialize.deleteLater()
        self.thread_initialize = None
        self.btnInitialize.setEnabled(True)
