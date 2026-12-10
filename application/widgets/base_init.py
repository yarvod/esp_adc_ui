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
        layout.addWidget(self.initialize_group)
        layout.addWidget(self.wifi_group)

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
        for name, field, _ in self._connection_fields():
            field.setText(setting_value(settings, f"ConnectionForm/{name}", field.text()))

    def save_preferences(self, settings):
        for name, field, applied_value in self._connection_fields():
            value = field.text()
            key = f"ConnectionForm/{name}"
            if value != applied_value:
                settings.setValue(key, value)
            else:
                settings.remove(key)
        mode = self.wifi_group.wifi.currentData()
        if mode == State.wifi:
            settings.remove("ConnectionForm/wifi")
        else:
            settings.setValue("ConnectionForm/wifi", mode)
