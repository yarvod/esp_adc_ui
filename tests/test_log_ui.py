import logging
import os
import threading
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtCore, QtWidgets

from application.app import MainWidget
from application.widgets.log import LogWidget


class LogUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def test_capped_history_preserves_the_visible_line_or_follows_the_tail(self):
        journal = LogWidget(None)
        self.addCleanup(journal.deleteLater)
        self.addCleanup(journal.close)
        journal.resize(400, 200)
        journal.show()
        self.app.processEvents()
        for index in range(1000):
            journal.set_log(f"Line {index}")

        content = journal.content
        scroll = content.verticalScrollBar()
        self.assertEqual(scroll.value(), scroll.maximum())
        scroll.setValue(500)
        visible_line = content.firstVisibleBlock().text()
        journal.set_log("Line 1000\nLine 1001")
        self.assertEqual(content.document().blockCount(), 1000)
        self.assertEqual(content.document().firstBlock().text(), "Line 2")
        self.assertEqual(content.firstVisibleBlock().text(), visible_line)
        scroll.setValue(scroll.maximum())
        journal.set_log("Line 1002")
        self.assertEqual(content.document().lastBlock().text(), "Line 1002")
        self.assertEqual(scroll.value(), scroll.maximum())

    def test_journal_is_shared_across_tabs_and_colors_messages_from_workers(self):
        root = logging.getLogger()
        old_level = root.level
        window = MainWidget(None)
        try:
            window.resize(1000, 680)
            window.show()
            logger = logging.getLogger(__name__)
            worker = threading.Thread(target=lambda: logger.warning("SD warning"))
            worker.start()
            worker.join()
            self.app.processEvents()
            for index in range(window.tabs.count()):
                self.assertNotEqual(window.tabs.tabText(index), "Журнал")
                window.tabs.setCurrentIndex(index)
                self.assertTrue(window.log_widget.isVisible())
            block = window.log_widget.content.document().lastBlock()
            self.assertTrue(block.text().endswith("[WARNING] SD warning"))
            colors = [span.format.foreground().color().name() for span in block.layout().formats()]
            self.assertIn("#ffd179", colors)
        finally:
            window.close()
            window.deleteLater()
            self.app.sendPostedEvents(window, QtCore.QEvent.DeferredDelete)
            root.setLevel(old_level)
