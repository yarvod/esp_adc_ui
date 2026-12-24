"""Russian texts for the state reported by the ESP."""

from datetime import datetime

RESET_REASONS = {
    "power_on": "включение питания",
    "software": "программный перезапуск",
    "panic": "сбой прошивки",
    "watchdog": "зависание, сработал сторожевой таймер",
    "brownout": "просадка питания — блок питания или кабель слишком слабый",
    "external": "внешний сброс (кнопка или USB)",
}


def reset_reason_text(status):
    return RESET_REASONS.get(status.get("reset_reason"), "причина неизвестна")


def device_warnings(status):
    """Old firmware does not report some fields; they are not a reason for a warning."""
    warnings = []
    if status.get("reset_reason") == "brownout":
        warnings.append("ESP перезапустилась из-за просадки питания: блок питания или кабель слишком слабый.")
    elif status.get("brownouts"):
        warnings.append(f"Просадок питания ESP: {status['brownouts']}. Проверьте блок питания и кабель.")
    for key, message in (
        ("adc_ready", "АЦП ADS1115 не отвечает."),
        ("rtc_ready", "Часы RTC не готовы: проверьте батарейку или установите время."),
        ("sd_mounted", "SD-карта не подключена."),
    ):
        if status.get(key) is False:
            warnings.append(message)
    return warnings


def recording_text(recording):
    if recording is None:
        return "Запись на SD: состояние неизвестно"
    filename = recording.get("filename")
    # The time shows how old the state is when nothing polls the device.
    text = f"Запись на SD ({datetime.now():%H:%M:%S}): "
    text += f"идёт, {filename}" if recording.get("recording") else "остановлена"
    if not recording.get("recording") and filename:
        text += f", последний файл {filename}"
    if filename and recording.get("written") is not None:
        text += f" · записано точек: {recording['written']}"
    if recording.get("dropped"):
        text += f" · потеряно: {recording['dropped']}"
    if recording.get("error"):
        text += f" · ошибка: {recording['error']}"
    return text


def recording_changes(previous, current):
    """Describe transitions between two polls as (log level, message) pairs."""
    active, was_active = current.get("recording"), bool(previous and previous.get("recording"))
    filename, error = current.get("filename"), current.get("error")
    same_file = previous is not None and previous.get("filename") == filename
    changes = []
    if active and not (was_active and same_file):
        changes.append(("info", f"Идёт запись на SD: {filename}"))
    elif was_active and not active:
        level, reason = ("error", f" из-за ошибки: {error}") if error else ("info", "")
        changes.append((level, f"Запись на SD в {previous.get('filename')} остановлена{reason}"))
        return changes
    previous_error = previous.get("error") if same_file else None
    if error and error != previous_error:
        changes.append(("error", f"Ошибка записи на SD: {error}"))
    elif active and previous_error and not error:
        changes.append(("info", "Запись на SD продолжается"))
    if current.get("dropped") and not (same_file and previous.get("dropped")):
        changes.append(("warning", f"SD-карта не принимает данные, потеряно точек: {current['dropped']}"))
    return changes
