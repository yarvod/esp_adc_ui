import json
import logging
from pathlib import Path

from PyQt5.QtCore import QIODevice, QSaveFile, QStandardPaths


logger = logging.getLogger(__name__)


def snapshot_path():
    data_directory = QStandardPaths.writableLocation(QStandardPaths.GenericDataLocation)
    return Path(data_directory) / "ASC" / "EspAdc" / "session.json"


def load_snapshot():
    try:
        snapshot = json.loads(snapshot_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Не удалось восстановить содержимое окна: %s", exc)
        return {}
    return snapshot if isinstance(snapshot, dict) else {}


def save_snapshot(snapshot):
    path = snapshot_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Не удалось сохранить содержимое окна: %s", exc)
        return
    data = json.dumps(snapshot).encode("utf-8")
    file = QSaveFile(str(path))
    if not file.open(QIODevice.WriteOnly) or file.write(data) != len(data) or not file.commit():
        logger.warning("Не удалось сохранить содержимое окна: %s", file.errorString())
