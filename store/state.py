import platform
import logging
from typing import Union

from PyQt5.QtCore import QSettings

from api.constants import ADAPTERS, HTTP, SERIAL, DEVICE_MAC, WIFI_TYPES, WIFI, GAIN_TYPES

logger = logging.getLogger(__name__)


def import_legacy_settings(settings, legacy):
    if settings.value("Migration/ini_imported", False, type=bool):
        return
    for key in legacy.allKeys():
        if not settings.contains(key):
            settings.setValue(key, legacy.value(key))
    settings.setValue("Migration/ini_imported", True)
    settings.sync()


def application_settings():
    system = platform.system()
    if system in ("Windows", "Darwin"):
        settings = QSettings(QSettings.NativeFormat, QSettings.UserScope, "ASC", "EspAdc")
        if system == "Windows":
            import_legacy_settings(settings, QSettings("settings.ini", QSettings.IniFormat))
        return settings
    return QSettings("settings.ini", QSettings.IniFormat)


def setting_value(settings, key, default):
    try:
        return settings.value(key, default, type=type(default))
    except (TypeError, ValueError, OverflowError):
        return default


def stored_adapter(settings):
    adapter = setting_value(settings, "Init/adapter", HTTP)
    return adapter if adapter in ADAPTERS else HTTP


class State:
    settings = application_settings()
    adapter: str = stored_adapter(settings)
    serial_port: str = setting_value(settings, "Init/serial_port", "")
    host: str = settings.value("Init/host", "192.168.4.1")
    port: Union[int, str] = settings.value("Init/port", 80)
    if not str(port).isdigit():
        port = 80
    mac: str = settings.value("Init/mac", DEVICE_MAC)
    if mac.lower() in ("10:06:1c:a6:b1:94", "7c:b0:c2:f1:06:8f", "7e:b0:c2:f1:06:8f"):
        mac = DEVICE_MAC

    wifi: WIFI_TYPES = settings.value("WIFI/wifi", WIFI[0])
    ssid: str = settings.value("WIFI/ssid", "esp")
    pwd: str = settings.value("WIFI/pwd", "12345678")

    gain: GAIN_TYPES = setting_value(settings, "Config/gain", 0)

    is_measuring: bool = False
    duration: int = setting_value(settings, "Measure/duration", 60)
    is_plot_data: bool = setting_value(settings, "Measure/is_plot_data", True)
    plot_window: int = setting_value(settings, "Measure/plot_window", 20)
    rps: int = setting_value(settings, "Measure/rps", 5)

    @classmethod
    def connection(cls) -> dict:
        """EspAdc arguments of the initialized connection."""
        if cls.adapter == SERIAL:
            return {"adapter": cls.adapter, "serial_port": cls.serial_port}
        return {"adapter": cls.adapter, "host": cls.host, "port": cls.port}

    @classmethod
    def store_state(cls):
        cls.settings.setValue("Init/adapter", cls.adapter)
        cls.settings.setValue("Init/serial_port", cls.serial_port)
        cls.settings.setValue("Init/host", cls.host)
        cls.settings.setValue("Init/port", cls.port)
        cls.settings.setValue("Init/mac", cls.mac)

        cls.settings.setValue("WIFI/wifi", cls.wifi)
        cls.settings.setValue("WIFI/ssid", cls.ssid)
        cls.settings.setValue("WIFI/pwd", cls.pwd)

        cls.settings.setValue("Config/gain", cls.gain)

        cls.settings.setValue("Measure/duration", cls.duration)
        cls.settings.setValue("Measure/is_plot_data", cls.is_plot_data)
        cls.settings.setValue("Measure/plot_window", cls.plot_window)
        cls.settings.remove("Measure/store_data")
        cls.settings.setValue("Measure/rps", cls.rps)

        cls.settings.sync()
