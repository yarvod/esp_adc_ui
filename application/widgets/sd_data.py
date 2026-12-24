from functools import partial
import logging
import os
import threading

from PyQt5 import QtWidgets
from PyQt5.QtCore import QLocale, QThread, Qt, pyqtSignal, pyqtSlot

from api import EspAdc
from api.exceptions import DownloadCancelled
from application.mixins.log_mixin import LogMixin
from application.recording_names import recording_sort_key
from store.state import State

logger = logging.getLogger(__name__)


def format_file_size(size):
    try:
        size = int(size)
    except (TypeError, ValueError, OverflowError):
        return "—"
    if not 0 <= size <= 2**63 - 1:
        return "—"
    return QLocale().formattedDataSize(size, 2, QLocale.DataSizeTraditionalFormat)


def sd_connection():
    """Identify the device whose file list is shown."""
    connection = State.connection()
    if "port" in connection:
        connection["port"] = str(connection["port"])  # Saved settings return a number or a string.
    return connection


class DeleteThread(QThread):
    log = pyqtSignal(dict)

    def __init__(self, file: str, parent):
        self.file = file
        self.connection = sd_connection()
        super().__init__(parent)

    def run(self):
        try:
            with EspAdc(**self.connection) as daq:
                response = daq.delete_file(self.file)
                log_type = "error" if "Error" in response else "info"
                self.log.emit({"type": log_type, "msg": response})
        except Exception as e:
            self.log.emit({"type": "error", "msg": str(e)})


class DownloadThread(QThread):
    log = pyqtSignal(dict)
    progress = pyqtSignal(object, object)  # downloaded, total; a Qt int cannot hold 2 GB

    def __init__(self, file: str, target_dir: str, parent):
        self.file = file
        self.target_dir = target_dir
        self.connection = sd_connection()
        self.cancelled = threading.Event()
        super().__init__(parent)

    def run(self):
        try:
            with EspAdc(**self.connection) as daq:
                target_path = os.path.join(self.target_dir, os.path.basename(self.file))
                self.log.emit({"type": "info", "msg": f"Downloading to {target_path}"})
                ok, response = daq.download_file(
                    self.file,
                    on_progress=self._emit_progress,
                    chunk_size=16 * 1024,
                    dest_path=target_path,
                )
                log_type = "error" if not ok else "info"
                self.log.emit({"type": log_type, "msg": response})
        except DownloadCancelled:
            self.log.emit({"type": "info", "msg": "Download cancelled"})
        except Exception as e:
            self.log.emit({"type": "error", "msg": str(e)})

    def _emit_progress(self, downloaded: int, total: int):
        if self.cancelled.is_set():
            raise DownloadCancelled
        self.progress.emit(downloaded, total)

    def cancel(self):
        self.cancelled.set()


class GetFilesThread(QThread):
    log = pyqtSignal(dict)
    files = pyqtSignal(list)

    def __init__(self, parent):
        super().__init__(parent)
        self.connection = sd_connection()

    def run(self):
        try:
            with EspAdc(**self.connection) as daq:
                files = daq.get_files()
                self.files.emit(files)
                self.log.emit({"type": "info", "msg": f"Список файлов SD-карты получен ({len(files)})"})
        except Exception as e:
            self.log.emit({"type": "error", "msg": f"Не удалось получить список файлов SD-карты: {e}"})


class SdData(QtWidgets.QWidget, LogMixin):
    def __init__(self, parent):
        super().__init__(parent)
        self.logger = logger
        self.file_rows = []
        self._file_snapshot = None
        self.thread_get_files = None
        self.busy_files = set()
        layout = QtWidgets.QVBoxLayout()

        hlayout_buttons = QtWidgets.QHBoxLayout()

        self.scroll_files = QtWidgets.QScrollArea(self)
        self.scroll_files.setWidgetResizable(True)
        self.scroll_files_content = QtWidgets.QWidget()
        self.glayout_files = QtWidgets.QGridLayout(self.scroll_files_content)
        self.glayout_files.setAlignment(Qt.AlignTop)
        self.scroll_files.setWidget(self.scroll_files_content)

        self.btn_get_files = QtWidgets.QPushButton("Get files list", self)
        self.btn_get_files.clicked.connect(self.get_files)
        self.file_filter = QtWidgets.QLineEdit(self)
        self.file_filter.setPlaceholderText("Фильтр по имени файла")
        self.file_filter.setClearButtonEnabled(True)
        self.file_filter.setToolTip("Записи отсортированы по времени: самые свежие сверху")
        self.file_filter.textChanged.connect(self.filter_files)

        hlayout_buttons.addWidget(self.btn_get_files)
        hlayout_buttons.addWidget(self.file_filter, 1)

        layout.addLayout(hlayout_buttons)
        self.cached_notice = QtWidgets.QLabel(
            "Последний список с SD-карты. Обновите список для работы с файлами.", self
        )
        self.cached_notice.setWordWrap(True)
        self.cached_notice.hide()
        layout.addWidget(self.cached_notice)
        layout.addWidget(self.scroll_files)

        self.setLayout(layout)

    def get_files(self):
        self.thread_get_files = GetFilesThread(self)
        self.thread_get_files.finished.connect(self._files_finished)
        self.thread_get_files.log.connect(self.set_log)
        self.thread_get_files.files.connect(self._files_received)
        self.thread_get_files.start()
        self.btn_get_files.setEnabled(False)

    @pyqtSlot(list)
    def _files_received(self, files):
        worker = self.sender()
        if worker is self.thread_get_files and worker.connection == sd_connection():
            self._file_snapshot = {"connection": worker.connection, "files": files}
            self.set_files_list(files)

    @pyqtSlot()
    def _files_finished(self):
        worker = self.sender()
        if worker is self.thread_get_files:
            self.thread_get_files = None
            self.btn_get_files.setEnabled(True)
        worker.deleteLater()

    def listing_snapshot(self):
        if self._file_snapshot and self._file_snapshot["connection"] == sd_connection():
            return self._file_snapshot
        return None

    @pyqtSlot()
    def connection_changed(self):
        # Buttons of another device's files must not act on the new one.
        if self._file_snapshot and self._file_snapshot["connection"] != sd_connection():
            self._file_snapshot = None
            self.set_files_list([])

    def restore_listing(self, snapshot):
        if not isinstance(snapshot, dict) or snapshot.get("connection") != sd_connection():
            return
        files = snapshot.get("files")
        if isinstance(files, list):
            self._file_snapshot = snapshot
            self.set_files_list(files, cached=True)

    def set_files_list(self, files, *, cached=False):
        self.file_rows = []
        self.cached_notice.setVisible(cached)
        # Очистка макета перед добавлением новых элементов
        while self.glayout_files.count():
            child = self.glayout_files.takeAt(0)
            if child.widget():
                child.widget().deleteLater()

        skip_prefixes = ("SYSTEM~", "FSEVE~", "SPOTL~", "TRASH~")
        entries = []
        for info in files:
            name, size = (info.get("name"), info.get("size")) if isinstance(info, dict) else (info, None)
            if isinstance(name, str):
                entries.append((name, size))
        entries.sort(key=lambda entry: recording_sort_key(entry[0]), reverse=True)
        for i, (file, size) in enumerate(entries):
            if (
                not file
                or file.startswith(".")
                or file == "System Volume Information"
                or file.startswith(skip_prefixes)
            ):
                continue
            btn_download = QtWidgets.QPushButton("Download", self)
            btn_download.clicked.connect(partial(self.download_file, file))
            btn_download.setEnabled(not cached and file not in self.busy_files)
            btn_delete = QtWidgets.QPushButton("Delete", self)
            btn_delete.clicked.connect(partial(self.delete_file, file))
            btn_delete.setEnabled(not cached and file not in self.busy_files)
            label = QtWidgets.QLabel(f"{file} ({format_file_size(size)})", self)
            label.setTextFormat(Qt.PlainText)
            self.glayout_files.addWidget(label, i, 0)
            self.glayout_files.addWidget(btn_download, i, 1)
            self.glayout_files.addWidget(btn_delete, i, 2)
            self.file_rows.append((file, (label, btn_download, btn_delete)))
        self.filter_files()

    def filter_files(self):
        query = self.file_filter.text().strip().casefold()
        # Hide existing rows instead of recreating buttons: an active download
        # keeps the same button and callbacks when the filter changes.
        for name, widgets in self.file_rows:
            visible = query in name.casefold()
            for widget in widgets:
                widget.setVisible(visible)

    def _set_file_busy(self, file: str, busy: bool):
        # The list can be refreshed during the operation, so find the current buttons.
        if busy:
            self.busy_files.add(file)
        else:
            self.busy_files.discard(file)
        for name, (_, *buttons) in self.file_rows:
            if name == file:
                for button in buttons:
                    button.setEnabled(not busy and self.cached_notice.isHidden())

    def download_file(self, file: str):
        target_dir = QtWidgets.QFileDialog.getExistingDirectory(self, "Select folder to save")
        if not target_dir or file in self.busy_files:
            return
        thread = DownloadThread(parent=self, file=file, target_dir=target_dir)
        progress_dialog = QtWidgets.QProgressDialog(f"Downloading {file}...", "Cancel", 0, 100, self)
        progress_dialog.setWindowTitle("Download")
        progress_dialog.setAutoClose(True)
        progress_dialog.setAutoReset(True)
        progress_dialog.setMinimumDuration(0)
        progress_dialog.setValue(0)

        def on_progress(downloaded: int, total: int):
            if total <= 0:
                progress_dialog.setLabelText(f"Downloading {file}: {format_file_size(downloaded)}")
                return
            percent = int(downloaded * 100 / total)
            progress_dialog.setValue(percent)
            progress_dialog.setLabelText(
                f"{file}: {percent}% ({format_file_size(downloaded)} / {format_file_size(total)})"
            )

        def on_finished():
            progress_dialog.close()
            progress_dialog.deleteLater()
            self._set_file_busy(file, False)
            thread.deleteLater()

        progress_dialog.canceled.connect(thread.cancel)
        thread.progress.connect(on_progress)
        thread.finished.connect(on_finished)
        thread.log.connect(self.set_log)
        self._set_file_busy(file, True)
        thread.start()

    def delete_file(self, file: str):
        dlg = QtWidgets.QMessageBox(self)
        dlg.setWindowTitle("Deleting file")
        dlg.setText(f"Аre you sure you want to delete file {file}")
        dlg.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No)
        dlg.setIcon(QtWidgets.QMessageBox.Icon.Question)
        button = dlg.exec()

        if button == QtWidgets.QMessageBox.StandardButton.Yes and file not in self.busy_files:
            thread = DeleteThread(parent=self, file=file)

            def on_finished():
                self._set_file_busy(file, False)
                thread.deleteLater()
                self.get_files()

            thread.finished.connect(on_finished)
            thread.log.connect(self.set_log)
            self._set_file_busy(file, True)
            thread.start()

    def shutdown(self):
        for thread in self.findChildren(DownloadThread):
            thread.cancel()
