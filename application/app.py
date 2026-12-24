import logging

from PyQt5 import QtCore, QtWidgets
from PyQt5.QtGui import QIcon

from api.serial_adapter import hold_serial_port, release_serial_port
from application.widgets import PlotWidget, SdMeasureGroup, SdData, MonitorGroup, MeasureGroup
from application.widgets.base_init import BaseInit
from application.widgets.config_group import ConfigGroup
from application.widgets.log import LogWidget, LogHandler
from application.widgets.thermostat import ThermostatWidget
from application.widgets.dialogs.update_dialog import UpdateController
from application.version import __version__
from store.snapshot import load_snapshot, save_snapshot
from store.state import State, setting_value


class MainWidget(QtWidgets.QWidget):
    def __init__(self, parent):
        super().__init__(parent)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        self.vertical_splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical, self)
        self.vertical_splitter.setChildrenCollapsible(False)
        self.vertical_splitter.setHandleWidth(8)
        layout.addWidget(self.vertical_splitter)
        self.tabs = QtWidgets.QTabWidget(self.vertical_splitter)
        self.tabs.setTabPosition(QtWidgets.QTabWidget.North)
        self.tabs.setDocumentMode(True)
        self.vertical_splitter.addWidget(self.tabs)

        # Widgets are created once: switching tabs preserves acquisition and state.
        measurements = QtWidgets.QWidget()
        measurements_layout = QtWidgets.QHBoxLayout(measurements)
        measurements_layout.setContentsMargins(8, 12, 8, 8)
        readings = QtWidgets.QWidget(measurements)
        readings_layout = QtWidgets.QVBoxLayout(readings)
        readings_layout.setContentsMargins(0, 0, 0, 0)
        self.monitor_widget = MonitorGroup(readings)
        self.monitor_widget.setTitle("Текущие измерения")
        self.plot_widget = PlotWidget(readings)
        self.plot_widget.layout().setContentsMargins(0, 0, 0, 0)
        readings_layout.addWidget(self.monitor_widget)
        readings_layout.addWidget(self.plot_widget, 1)
        measurements_layout.addWidget(readings, 1)

        self.measure_group = MeasureGroup(
            measurements, plot_widget=self.plot_widget, monitor_widget=self.monitor_widget
        )
        self.measure_group.setTitle("Параметры мониторинга")
        self.measure_group.setMaximumWidth(290)
        measurements_layout.addWidget(self.measure_group, 0, QtCore.Qt.AlignTop)
        self._add_tab(measurements, "Измерения")

        self.thermostat_widget = ThermostatWidget(self.tabs)
        self._add_tab(self.thermostat_widget, "Термостат")

        connection = QtWidgets.QWidget()
        connection_layout = QtWidgets.QVBoxLayout(connection)
        self.connection_group = BaseInit(connection)
        connection_layout.addWidget(self.connection_group)
        connection_layout.addStretch()
        self._add_tab(connection, "Подключение")

        settings = QtWidgets.QWidget()
        settings_layout = QtWidgets.QVBoxLayout(settings)
        self.config_group = ConfigGroup(settings)
        self.config_group.setTitle("Настройки ESP")
        settings_layout.addWidget(self.config_group)
        settings_layout.addStretch()
        self._add_tab(settings, "Настройки")

        sd_page = QtWidgets.QWidget()
        sd_layout = QtWidgets.QVBoxLayout(sd_page)
        self.sd_measure_group = SdMeasureGroup(sd_page)
        self.sd_measure_group.setTitle("Запись на SD-карту")
        self.sd_data = SdData(sd_page)
        sd_layout.addWidget(self.sd_measure_group)
        sd_layout.addWidget(self.sd_data, 1)
        self._add_tab(sd_page, "SD-карта")

        self.measure_group.recording_changed.connect(self.sd_measure_group.show_recording)
        self.sd_measure_group.recording_changed.connect(self.measure_group.update_recording)
        self.connection_group.initialize_group.connection_changed.connect(self._connection_changed)

        self.log_splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal, self.vertical_splitter)
        self.log_splitter.setHandleWidth(8)
        self.log_widget = LogWidget(self.log_splitter)
        self.log_splitter.addWidget(self.log_widget)
        self.log_splitter.addWidget(QtWidgets.QWidget(self.log_splitter))
        self.log_splitter.setCollapsible(0, False)
        self.log_splitter.setStretchFactor(0, 1)
        self.log_splitter.setSizes([1000, 0])
        self.log_splitter.handle(1).setToolTip("Перетащите для изменения ширины журнала")
        self.vertical_splitter.addWidget(self.log_splitter)
        self.vertical_splitter.setStretchFactor(0, 1)
        self.vertical_splitter.setSizes([480, 155])
        self.vertical_splitter.handle(1).setToolTip("Перетащите для изменения высоты журнала")

        logger = logging.getLogger()
        logger.setLevel(logging.INFO)
        log_widget_handler = LogHandler(self.log_widget)
        log_widget_handler.setFormatter(
            logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(log_widget_handler)
        self.log_widget.destroyed.connect(lambda: logger.removeHandler(log_widget_handler))

    def _add_tab(self, content, title):
        # Scroll only when needed on small screens; tab contents cannot enlarge the window.
        scroll = QtWidgets.QScrollArea(self.tabs)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        scroll.setWidget(content)
        self.tabs.addTab(scroll, title)

    def _connection_changed(self, status):
        self.sd_data.connection_changed()
        if self.measure_group.thread_measure is None:
            recording = status.get("recording")
            self.measure_group.last_recording = None
            self.measure_group.update_recording(recording)
            self.sd_measure_group.show_recording(recording)

    def shutdown(self):
        """Ask the workers to stop; the threads end by themselves."""
        self.measure_group.stop_measure()
        self.sd_measure_group.shutdown()
        self.sd_data.shutdown()
        self.connection_group.wifi_group.shutdown()
        return self.thermostat_widget.shutdown()

    def restore_preferences(self, settings):
        self.vertical_splitter.restoreState(setting_value(settings, "Window/vertical_splitter", QtCore.QByteArray()))
        self.log_splitter.restoreState(setting_value(settings, "Window/log_splitter", QtCore.QByteArray()))
        for key, tabs in (("Window/tab", self.tabs), ("Window/settings_tab", self.config_group.tabs)):
            index = setting_value(settings, key, tabs.currentIndex())
            if 0 <= index < tabs.count():
                tabs.setCurrentIndex(index)
        self.connection_group.restore_preferences(settings)
        self.thermostat_widget.restore_preferences(settings)
        self.config_group.acquisition.restore_preferences(settings)
        self.sd_data.file_filter.setText(setting_value(settings, "SD/filter", ""))

    def save_preferences(self, settings):
        settings.setValue("Window/vertical_splitter", self.vertical_splitter.saveState())
        settings.setValue("Window/log_splitter", self.log_splitter.saveState())
        settings.setValue("Window/tab", self.tabs.currentIndex())
        settings.setValue("Window/settings_tab", self.config_group.tabs.currentIndex())
        self.connection_group.save_preferences(settings)
        self.thermostat_widget.save_preferences(settings)
        self.config_group.acquisition.save_preferences(settings)
        settings.setValue("SD/filter", self.sd_data.file_filter.text())

    def restore_content(self, snapshot):
        self.log_widget.restore_snapshot(snapshot.get("journal"))
        self.sd_data.restore_listing(snapshot.get("sd_listing"))
        paths = snapshot.get("thermostat_files")
        if isinstance(paths, str):
            self.thermostat_widget.files.setText(paths)

    def content_snapshot(self):
        return {
            "journal": self.log_widget.snapshot(),
            "sd_listing": self.sd_data.listing_snapshot(),
            "thermostat_files": self.thermostat_widget.files.text(),
        }


class App(QtWidgets.QMainWindow):
    def __init__(
        self,
        title: str = "ESP ADC",
    ):
        super().__init__()
        self.setWindowTitle(f"{title} — {__version__}")
        self.setWindowIcon(QIcon("assets/volt16.png"))
        self.setCentralWidget(MainWidget(self))
        self.update_controller = UpdateController(self)
        self._close_timer = QtCore.QTimer(self)
        self._close_timer.setSingleShot(True)
        self._close_timer.timeout.connect(self.close)
        # The port is opened by the first request and stays open: opening it again can reset the ESP.
        hold_serial_port(State.connection().get("serial_port"))
        self.centralWidget().restore_preferences(State.settings)
        geometry = setting_value(State.settings, "Window/geometry", QtCore.QByteArray())
        if not self.restoreGeometry(geometry):
            screen = self.screen() or QtWidgets.QApplication.primaryScreen()
            if screen:
                available = screen.availableGeometry()
                self.resize(min(1050, available.width() - 48), min(680, available.height() - 64))
                self.move(available.center() - self.rect().center())
            else:
                self.resize(1050, 680)
        self.show()
        self.centralWidget().restore_content(load_snapshot())

    def closeEvent(self, event):
        main = self.centralWidget()
        thermostat_ready = main.shutdown()
        # Keep the event loop alive until serial cleanup, exports and other workers finish.
        if not thermostat_ready or any(thread.isRunning() for thread in self.findChildren(QtCore.QThread)):
            event.ignore()
            self._close_timer.start(100)
            return
        State.settings.setValue("Window/geometry", self.saveGeometry())
        main.save_preferences(State.settings)
        State.store_state()
        save_snapshot(main.content_snapshot())
        if not self.update_controller.launch_pending():
            event.ignore()
            return
        release_serial_port(State.connection().get("serial_port"))
        event.accept()
