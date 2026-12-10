import logging
import re

from PyQt5 import QtCore, QtGui, QtWidgets


class LogHighlighter(QtGui.QSyntaxHighlighter):
    PREFIX = re.compile(r"^(\[(?:\d{4}-\d{2}-\d{2} )?\d{2}:\d{2}:\d{2}\]) (\[([A-Z]+)\]) ")
    COLORS = {
        "DEBUG": QtGui.QColor("#AAB6C7"),
        "INFO": QtGui.QColor("#7CCBFF"),
        "WARNING": QtGui.QColor("#FFD179"),
        "ERROR": QtGui.QColor("#FF9A99"),
        "CRITICAL": QtGui.QColor("#FF9CD2"),
    }

    def highlightBlock(self, text):
        prefix = self.PREFIX.match(text)
        if prefix is None:
            return
        self.setFormat(0, prefix.end(1), QtGui.QColor("#AAB6C7"))
        level = prefix.group(3)
        color = self.COLORS.get(level)
        if color is not None:
            start = prefix.start(2)
            length = prefix.end(2) - start if level in ("DEBUG", "INFO") else len(text)
            self.setFormat(start, length, color)


class LogWidget(QtWidgets.QWidget):
    entry_received = QtCore.pyqtSignal(str)
    MAX_LINES = 1000

    def __init__(self, parent):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("Журнал", self)
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        header.addWidget(title)
        header.addStretch()
        self.btn_clear = QtWidgets.QPushButton("Очистить", self)
        self.btn_clear.clicked.connect(self.clear_log)
        header.addWidget(self.btn_clear)
        layout.addLayout(header)

        self.content = QtWidgets.QPlainTextEdit(self)
        self.content.setReadOnly(True)
        self.content.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)
        self.content.setMaximumBlockCount(self.MAX_LINES)
        self.content.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont))
        palette = self.content.palette()
        palette.setColor(QtGui.QPalette.Base, QtGui.QColor("#151A23"))
        palette.setColor(QtGui.QPalette.Text, QtGui.QColor("#E3E9F2"))
        palette.setColor(QtGui.QPalette.Highlight, QtGui.QColor("#305C8F"))
        palette.setColor(QtGui.QPalette.HighlightedText, QtGui.QColor("#FFFFFF"))
        self.content.setPalette(palette)
        self.highlighter = LogHighlighter(self.content.document())
        layout.addWidget(self.content)
        self.entry_received.connect(self.set_log, QtCore.Qt.QueuedConnection)

    @QtCore.pyqtSlot(str)
    def set_log(self, text: str):
        lines = text.splitlines() or [""]
        scroll = self.content.verticalScrollBar()
        position = scroll.value()
        follow = position == scroll.maximum()
        # The scrollbar counts text blocks in NoWrap mode. Account for all evicted lines.
        evicted = max(0, self.content.blockCount() + len(lines) - self.MAX_LINES)
        self.content.appendPlainText("\n".join(lines[-self.MAX_LINES :]))
        scroll.setValue(scroll.maximum() if follow else max(0, position - evicted))

    def clear_log(self):
        self.content.clear()

    def snapshot(self):
        scroll = self.content.verticalScrollBar()
        position = scroll.value() if scroll.value() < scroll.maximum() else -1
        return {"text": self.content.toPlainText(), "position": position}

    def restore_snapshot(self, snapshot):
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("text"), str):
            return
        self.content.setPlainText(snapshot["text"])
        scroll = self.content.verticalScrollBar()
        position = snapshot.get("position")
        scroll.setValue(position if isinstance(position, int) and position >= 0 else scroll.maximum())


class LogHandler(logging.Handler):
    def __init__(self, log_widget):
        super().__init__()
        self.log_widget = log_widget

    def emit(self, record):
        self.log_widget.entry_received.emit(self.format(record))


class StdoutRedirector:
    def __init__(self, log_widget):
        self.log_widget = log_widget

    def write(self, message):
        if message.strip():
            self.log_widget.entry_received.emit(message.strip())

    def flush(self):
        pass
