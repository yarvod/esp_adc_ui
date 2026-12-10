import logging
import threading
from collections import deque
from pathlib import Path

import pyqtgraph as pg
from pyqtgraph.exporters import ImageExporter
from PyQt5 import QtCore, QtGui, QtWidgets
from serial.tools import list_ports

from api.thermostat import ThermostatConfig, ThermostatSession
from store.state import setting_value


logger = logging.getLogger(__name__)


class TemperatureThread(QtCore.QThread):
    sample = QtCore.pyqtSignal(object)
    status = QtCore.pyqtSignal(str, bool)
    message = QtCore.pyqtSignal(str)
    saved = QtCore.pyqtSignal(object)
    error = QtCore.pyqtSignal(str)

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.stop_event = threading.Event()
        self.session = ThermostatSession(config, self.stop_event)

    def run(self):
        try:
            result = self.session.run(self.sample.emit, self.status.emit, self.message.emit)
            self.saved.emit(result)
        except Exception as exc:
            self.error.emit(str(exc))

    def stop(self):
        # A queued slot cannot interrupt a blocking acquisition loop.
        self.stop_event.set()


class PortScanThread(QtCore.QThread):
    ports = QtCore.pyqtSignal(object)
    error = QtCore.pyqtSignal(str)

    def run(self):
        try:
            self.ports.emit([(p.device, p.description) for p in list_ports.comports()])
        except Exception as exc:
            self.error.emit(str(exc))


class GraphSaveThread(QtCore.QThread):
    error = QtCore.pyqtSignal(str)

    def __init__(self, image, path, parent=None):
        super().__init__(parent)
        self.image = image
        self.path = path

    def run(self):
        if not self.image.save(self.path, "PNG"):
            self.error.emit(f"Не удалось сохранить график: {self.path}")


class ThermostatWidget(QtWidgets.QWidget):
    stopped = QtCore.pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.thread = self.scan_thread = self.save_thread = None
        self.export_graph = None
        self.closing = False
        self.result = None
        self.failed = False
        self.controlling_heater = True
        self.pending_temperatures = None
        self.dirty = False
        self.times, self.temps_t, self.temps_b = (deque(maxlen=500) for _ in range(3))

        layout = QtWidgets.QHBoxLayout(self)
        readings = QtWidgets.QVBoxLayout()
        self.status = QtWidgets.QLabel("Остановлено", self)
        self.values = QtWidgets.QLabel("T: — °C    B: — °C    Δ: — °C", self)
        self.values.setStyleSheet("font-size: 18px; font-weight: 600;")
        self.summary = QtWidgets.QLabel("Точек: 0 · Нагрев выключен", self)
        readings.addWidget(self.status)
        readings.addWidget(self.values)
        readings.addWidget(self.summary)
        self.graphs = pg.GraphicsLayoutWidget(self)
        self.graphs.setBackground("w")
        self.plot_t = self.graphs.addPlot(row=0, col=0, title="Температура T")
        self.plot_b = self.graphs.addPlot(row=1, col=0, title="Температура B")
        self.curve_t = self._prepare_plot(self.plot_t, "#1f77b4")
        self.curve_b = self._prepare_plot(self.plot_b, "#2ca02c")
        self.plot_b.setXLink(self.plot_t)
        self.graphs.setMinimumHeight(300)
        readings.addWidget(self.graphs, 1)
        self.statistics = QtWidgets.QTableWidget(3, 4, self)
        self.statistics.setHorizontalHeaderLabels(["Мин", "Макс", "Среднее", "σ"])
        self.statistics.setVerticalHeaderLabels(["T", "B", "Δ"])
        self.statistics.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        self.statistics.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.statistics.setSelectionMode(QtWidgets.QAbstractItemView.NoSelection)
        self.statistics.setMaximumHeight(130)
        readings.addWidget(self.statistics)
        layout.addLayout(readings, 1)

        panel = QtWidgets.QGroupBox("Термостат / Marlin", self)
        panel.setMaximumWidth(300)
        controls = QtWidgets.QVBoxLayout(panel)
        form = QtWidgets.QFormLayout()
        self.port = QtWidgets.QComboBox(self)
        self.port.setEditable(True)
        self.port.addItem("Авто", "")
        self.port.setToolTip("Автопоиск или имя порта, например COM3 / /dev/cu.usbserial-…")
        self.refresh = QtWidgets.QPushButton("Обновить порты", self)
        self.refresh.clicked.connect(self.refresh_ports)
        self.baudrate = QtWidgets.QComboBox(self)
        self.baudrate.addItems(["115200", "250000", "57600", "9600"])
        self.heat_on = self._temperature(29.5)
        self.heat_off = self._temperature(31.0)
        self.target = self._temperature(30.0)
        self.temperature_fields = {"heat_on": self.heat_on, "heat_off": self.heat_off, "target": self.target}
        for field in self.temperature_fields.values():
            field.setToolTip("Enter применяет пороги и уставку")
            for key in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter):
                shortcut = QtWidgets.QShortcut(QtGui.QKeySequence(key), field)
                shortcut.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
                shortcut.activated.connect(self.apply_temperatures)
        self.apply_button = QtWidgets.QPushButton("Применить (Enter)", self)
        self.apply_button.clicked.connect(self.apply_temperatures)
        self.temperature_feedback = QtWidgets.QLabel(self)
        self.temperature_feedback.setWordWrap(True)
        self.heater = QtWidgets.QCheckBox("Управлять нагревом", self)
        self.heater.setChecked(True)
        self.heater.setToolTip("При запуске включает управление нагревателем T и вентилятор (M106 S255)")
        self.window = QtWidgets.QSpinBox(self)
        self.window.setRange(50, 10000)
        self.window.setValue(500)
        self.directory = QtWidgets.QLineEdit(str(ThermostatConfig().data_dir), self)
        self.directory.setToolTip("CSV, статистика и полный график PNG сохраняются в эту папку")
        browse = QtWidgets.QPushButton("Выбрать папку…", self)
        browse.clicked.connect(self.choose_directory)
        form.addRow("Порт:", self.port)
        form.addRow(self.refresh)
        form.addRow("Скорость:", self.baudrate)
        form.addRow("Включение, °C:", self.heat_on)
        form.addRow("Выключение, °C:", self.heat_off)
        form.addRow("Цель, °C:", self.target)
        form.addRow(self.apply_button)
        form.addRow(self.temperature_feedback)
        form.addRow(self.heater)
        form.addRow("Точек на графике:", self.window)
        form.addRow("Папка сессий:", self.directory)
        form.addRow(browse)
        self.start_button = QtWidgets.QPushButton("Запустить", self)
        self.stop_button = QtWidgets.QPushButton("Остановить", self)
        self.stop_button.setEnabled(False)
        self.start_button.clicked.connect(self.start)
        self.stop_button.clicked.connect(self.stop)
        session_buttons = QtWidgets.QHBoxLayout()
        session_buttons.addWidget(self.start_button)
        session_buttons.addWidget(self.stop_button)
        controls.addLayout(session_buttons)
        controls.addLayout(form)
        note = QtWidgets.QLabel(
            "T — нагреватель, B — стол.\n"
            "Гистерезис работает по T.\n"
            "CSV содержит всю сессию;\nграфики показывают последние точки.",
            self,
        )
        note.setWordWrap(True)
        controls.addWidget(note)
        self.files = QtWidgets.QLabel("", self)
        self.files.setWordWrap(True)
        self.files.setTextFormat(QtCore.Qt.PlainText)
        self.files.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        controls.addWidget(self.files)
        controls.addStretch()
        layout.addWidget(panel, 0, QtCore.Qt.AlignTop)
        self.controls = [
            self.port,
            self.refresh,
            self.baudrate,
            self.heater,
            self.window,
            self.directory,
            browse,
        ]
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.redraw)

    @staticmethod
    def _prepare_plot(plot, color):
        plot.setLabel("left", "Температура", units="°C")
        plot.setLabel("bottom", "Время", units="s")
        # Fixed axis gutters also keep labels aligned in an offscreen PNG export.
        plot.getAxis("left").setWidth(75)
        plot.getAxis("bottom").setHeight(50)
        for axis in ("left", "bottom"):
            plot.getAxis(axis).setTextPen("#413C58")
        plot.showGrid(x=True, y=True, alpha=0.25)
        plot.setClipToView(True)
        plot.setDownsampling(auto=True, mode="peak")
        return plot.plot(pen=pg.mkPen(color, width=2))

    def _temperature(self, value):
        field = QtWidgets.QDoubleSpinBox(self)
        field.setRange(0, 300)
        field.setDecimals(2)
        field.setSingleStep(0.1)
        field.setValue(value)
        return field

    def _temperature_values(self):
        for field in self.temperature_fields.values():
            field.interpretText()
        return {name: field.value() for name, field in self.temperature_fields.items()}

    def _port_name(self):
        text = self.port.currentText().strip()
        if text == self.port.itemText(self.port.currentIndex()):
            return self.port.currentData() or ""
        return text

    def restore_preferences(self, settings):
        port = setting_value(settings, "Thermostat/port", "")
        if port:
            self.port.setEditText(port)
        baudrate = setting_value(settings, "Thermostat/baudrate", self.baudrate.currentText())
        self.baudrate.setCurrentText(baudrate)
        for name, field in self.temperature_fields.items():
            field.setValue(setting_value(settings, f"Thermostat/{name}", field.value()))
        self.heater.setChecked(setting_value(settings, "Thermostat/control_heater", self.heater.isChecked()))
        self.window.setValue(setting_value(settings, "Thermostat/plot_window", self.window.value()))
        self.directory.setText(setting_value(settings, "Thermostat/data_dir", self.directory.text()))

    def save_preferences(self, settings):
        settings.setValue("Thermostat/port", self._port_name())
        settings.setValue("Thermostat/baudrate", self.baudrate.currentText())
        for name, value in self._temperature_values().items():
            settings.setValue(f"Thermostat/{name}", value)
        settings.setValue("Thermostat/control_heater", self.heater.isChecked())
        settings.setValue("Thermostat/plot_window", self.window.value())
        settings.setValue("Thermostat/data_dir", self.directory.text())

    def apply_temperatures(self):
        try:
            values = self._temperature_values()
            if self.thread is None:
                ThermostatConfig(**values)
                self.temperature_feedback.setText("Будет применено при запуске сеанса.")
            elif self.controlling_heater and not self.thread.stop_event.is_set():
                self.pending_temperatures = self.thread.session.set_temperatures(**values)
                self.temperature_feedback.setText("Ожидает измерения температуры…")
        except ValueError as exc:
            self.pending_temperatures = None
            self.temperature_feedback.setText(str(exc))

    def choose_directory(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Папка сессий", self.directory.text())
        if path:
            self.directory.setText(path)

    def refresh_ports(self):
        if not self._is_idle() or self.closing:
            return
        self.refresh.setEnabled(False)
        self.scan_thread = PortScanThread(self)
        self.scan_thread.ports.connect(self._ports_ready)
        self.scan_thread.error.connect(self._error)
        self.scan_thread.finished.connect(self._scan_finished)
        self.scan_thread.start()

    @QtCore.pyqtSlot(object)
    def _ports_ready(self, ports):
        if self.closing or self.thread is not None:
            return
        selected = self._port_name()
        self.port.clear()
        self.port.addItem("Авто", "")
        for device, description in ports:
            self.port.addItem(f"{device} ({description})", device)
        index = self.port.findData(selected)
        if index >= 0:
            self.port.setCurrentIndex(index)
        elif selected:
            self.port.setEditText(selected)

    @QtCore.pyqtSlot()
    def _scan_finished(self):
        self.scan_thread.deleteLater()
        self.scan_thread = None
        self.refresh.setEnabled(self.thread is None and self.save_thread is None and not self.closing)
        self._notify_stopped()

    def start(self):
        if self.thread is not None or self.save_thread is not None or self.export_graph is not None or self.closing:
            return
        try:
            if not self.directory.text().strip():
                raise ValueError("Выберите папку сессий")
            config = ThermostatConfig(
                port=self._port_name(),
                baudrate=int(self.baudrate.currentText()),
                control_heater=self.heater.isChecked(),
                data_dir=Path(self.directory.text()).expanduser(),
                **self._temperature_values(),
            )
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "Параметры термостата", str(exc))
            return
        self.times, self.temps_t, self.temps_b = (deque(maxlen=self.window.value()) for _ in range(3))
        self.curve_t.setData([], [])
        self.curve_b.setData([], [])
        self.statistics.clearContents()
        self.values.setText("T: — °C    B: — °C    Δ: — °C")
        self.summary.setText("Точек: 0 · Нагрев выключен")
        self.files.clear()
        self.result = None
        self.failed = False
        self.controlling_heater = config.control_heater
        self.pending_temperatures = None
        self.temperature_feedback.clear()
        self.status.setText("Поиск устройства…")
        self.thread = TemperatureThread(config, self)
        self._set_running(True)
        self.thread.sample.connect(self._sample)
        self.thread.status.connect(self._status)
        self.thread.message.connect(self._message)
        self.thread.saved.connect(self._saved)
        self.thread.error.connect(self._error)
        self.thread.finished.connect(self._finished)
        self.timer.start()
        self.thread.start()

    def _set_running(self, running):
        active = self.thread is not None and not self.thread.stop_event.is_set() and not self.closing
        can_apply = not self.closing and (not running or (active and self.controlling_heater))
        for control in (*self.temperature_fields.values(), self.apply_button):
            control.setEnabled(can_apply)
        for control in self.controls:
            control.setEnabled(not running and not self.closing)
        self.refresh.setEnabled(not running and self.scan_thread is None and not self.closing)
        self.start_button.setEnabled(not running and not self.closing)
        self.stop_button.setEnabled(active)

    def stop(self):
        if self.thread is not None:
            self.thread.stop()
            self._set_running(True)
            self.status.setText("Остановка и сохранение…")

    @QtCore.pyqtSlot(object)
    def _sample(self, sample):
        self.times.append(sample["elapsed"])
        self.temps_t.append(sample["T"])
        self.temps_b.append(sample["B"])
        self.dirty = True
        t, b = sample["T"], sample["B"]
        self.values.setText(f"T: {t:.2f} °C    B: {b:.2f} °C    Δ: {t - b:+.2f} °C")
        heating = "Нагрев включён" if sample["heating"] else "Нагрев выключен"
        config = sample["temperature_config"]
        details = f"Цель {config.target:g} °C · {heating}" if self.controlling_heater else "Только мониторинг"
        self.summary.setText(f"Точек: {sample['count']} · {sample['elapsed']:.0f} с · {details}")
        if config == self.pending_temperatures:
            self.pending_temperatures = None
            self.temperature_feedback.setText(f"Применено: цель {config.target:g} °C")
            logger.info(
                "Термостат: цель %g °C, включение при %g °C, выключение при %g °C. %s",
                config.target,
                config.heat_on,
                config.heat_off,
                heating,
            )
        for row, name in enumerate(("T", "B", "delta")):
            for col, key in enumerate(("min", "max", "mean", "std")):
                self.statistics.setItem(row, col, QtWidgets.QTableWidgetItem(f"{sample['stats'][name][key]:.3f}"))

    @QtCore.pyqtSlot()
    def redraw(self):
        if self.dirty:
            self.curve_t.setData(list(self.times), list(self.temps_t))
            self.curve_b.setData(list(self.times), list(self.temps_b))
            self.dirty = False

    @QtCore.pyqtSlot(str, bool)
    def _status(self, message, heating):
        if self.thread is not None and not self.thread.stop_event.is_set():
            self.status.setText(message)
            if self.controlling_heater:
                state = "Нагрев выключен" if message.startswith("Подключено:") else "Нагрев: нет связи"
                self.summary.setText(self.summary.text().rsplit(" · ", 1)[0] + " · " + state)

    @QtCore.pyqtSlot(str)
    def _message(self, message):
        logger.info(message)

    @QtCore.pyqtSlot(str)
    def _error(self, message):
        self.failed = True
        self.status.setText(f"Ошибка: {message}")
        logger.error(message)

    @QtCore.pyqtSlot(object)
    def _saved(self, result):
        self.result = result
        if result["error"]:
            self._error(result["error"])
        self.files.setText(f"CSV: {result['csv']}\nСтатистика: {result['stats']}")

    @QtCore.pyqtSlot()
    def _finished(self):
        self.timer.stop()
        self.redraw()
        self.thread.deleteLater()
        self.thread = None
        self._set_running(True)
        if self.result and self.result["times"]:
            graph = None
            try:
                # Qt scenes are rendered only in the GUI thread; PNG encoding runs separately.
                graph = pg.GraphicsLayoutWidget()
                graph.setAttribute(QtCore.Qt.WA_DontShowOnScreen, True)
                graph.setBackground("w")
                graph.resize(1200, 720)
                for row, name, color in ((0, "T", "#1f77b4"), (1, "B", "#2ca02c")):
                    plot = graph.addPlot(row=row, col=0, title=f"Температура {name} — вся сессия")
                    self._prepare_plot(plot, color).setData(self.result["times"], self.result[name])
                    plot.autoRange()
                self.export_graph = graph
                graph.show()
                self.stop_button.setEnabled(False)
                if not self.failed:
                    self.status.setText("Сохранение полного графика…")
                # Let Qt settle text and layout without pumping events inside this slot.
                QtCore.QTimer.singleShot(10, self._save_graph)
                return
            except Exception as exc:
                self._error(f"Не удалось построить PNG: {exc}")
                if graph is not None:
                    graph.close()
                    graph.deleteLater()
                self.export_graph = None
        self._complete()

    @QtCore.pyqtSlot()
    def _save_graph(self):
        try:
            # Device caches from the hidden view cannot be reused by the export painter.
            for item in self.export_graph.scene().items():
                item.setCacheMode(QtWidgets.QGraphicsItem.NoCache)
            exporter = ImageExporter(self.export_graph.ci)
            exporter.parameters()["width"] = 1200
            image = exporter.export(toBytes=True)
            self.save_thread = GraphSaveThread(image, self.result["png"], self)
            self.save_thread.error.connect(self._error)
            self.save_thread.finished.connect(self._graph_saved)
            self.save_thread.start()
        except Exception as exc:
            self._error(f"Не удалось построить PNG: {exc}")
        finally:
            self.export_graph.close()
            self.export_graph.deleteLater()
            self.export_graph = None
        if self.save_thread is None:
            self._complete()

    @QtCore.pyqtSlot()
    def _graph_saved(self):
        if not self.failed:
            self.files.setText(self.files.text() + f"\nГрафик: {self.result['png']}")
            logger.info("График сессии: %s", self.result["png"])
        self.save_thread.deleteLater()
        self.save_thread = None
        self._complete()

    def _complete(self):
        self._set_running(False)
        if self.pending_temperatures is not None:
            self.pending_temperatures = None
            self.temperature_feedback.setText("Будет применено при запуске сеанса.")
        state = "Управление нагревом завершено" if self.controlling_heater else "Только мониторинг"
        self.summary.setText(self.summary.text().rsplit(" · ", 1)[0] + " · " + state)
        if not self.failed:
            self.status.setText("Остановлено · сессия сохранена")
        # Release complete-session arrays after exporting the image.
        if self.result:
            for key in ("times", "T", "B"):
                self.result[key] = []
        self._notify_stopped()

    def _notify_stopped(self):
        if self._is_idle():
            self.stopped.emit()

    def _is_idle(self):
        return all(worker is None for worker in (self.thread, self.scan_thread, self.save_thread, self.export_graph))

    def shutdown(self):
        self.closing = True
        self._set_running(self.thread is not None)
        self.stop()
        return self._is_idle()
