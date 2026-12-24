from PyQt5 import QtWidgets

from application.widgets.initialize_group import InitializeGroup
from application.widgets.setup_wifi_group import SetUpWifiGroup
from store.state import State, setting_value


class BaseInit(QtWidgets.QWidget):
    def __init__(self, parent):
        super().__init__(parent)

        layout = QtWidgets.QHBoxLayout(self)
        self.initialize_group = InitializeGroup(self)
        self.wifi_group = SetUpWifiGroup(self)
        layout.addWidget(self.initialize_group, 1)
        layout.addWidget(self.wifi_group, 1)
        self.initialize_group.connection_changed.connect(
            lambda status: self.wifi_group.ip.setText(status.get("ip") or "Undefined")
        )

    def _connection_fields(self):
        return (
            ("host", self.initialize_group.host, State.host),
            ("port", self.initialize_group.port_line, str(State.port)),
            ("ssid", self.wifi_group.ssid, State.ssid),
            ("pwd", self.wifi_group.pwd, str(State.pwd)),
            ("mac", self.wifi_group.mac, State.mac),
        )

    def restore_preferences(self, settings):
        wifi = self.wifi_group.wifi
        mode = setting_value(settings, "ConnectionForm/wifi", State.wifi)
        index = wifi.findData(mode)
        if index >= 0:
            wifi.setCurrentIndex(index)
        initialize = self.initialize_group
        initialize.adapter.setCurrentText(setting_value(settings, "ConnectionForm/adapter", State.adapter))
        initialize.select_serial_port(setting_value(settings, "ConnectionForm/serial_port", State.serial_port))
        for name, field, _ in self._connection_fields():
            field.setText(setting_value(settings, f"ConnectionForm/{name}", field.text()))

    def save_preferences(self, settings):
        drafts = [(name, field.text(), applied) for name, field, applied in self._connection_fields()]
        drafts += [
            ("wifi", self.wifi_group.wifi.currentData(), State.wifi),
            ("adapter", self.initialize_group.adapter.currentText(), State.adapter),
            ("serial_port", self.initialize_group.serial_port.currentData() or "", State.serial_port),
        ]
        for name, value, applied_value in drafts:
            key = f"ConnectionForm/{name}"
            if value != applied_value:
                settings.setValue(key, value)
            else:
                settings.remove(key)
