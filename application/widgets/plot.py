from collections import deque
from typing import List, Dict

from PyQt5 import QtCore, QtWidgets
import pyqtgraph as pg

from store.state import State


class PlotWidget(QtWidgets.QWidget):
    REDRAW_INTERVAL_MS = 50
    MAX_SYMBOLS = 500
    colors = [
        "#1f77b4",
        "#ff7f0e",
        "#2ca02c",
        "#d62728",
        "#9467bd",
        "#8c564b",
        "#e377c2",
        "#7f7f7f",
        "#bcbd22",
        "#17becf",
    ]

    def __init__(self, parent):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)

        self.buffers = {}
        self.redraw_timer = QtCore.QTimer(self)
        self.redraw_timer.setSingleShot(True)
        self.redraw_timer.setInterval(self.REDRAW_INTERVAL_MS)
        self.redraw_timer.timeout.connect(self.redraw)

        self.plot = pg.PlotWidget(self)
        self.prepare_plot()

        layout.addWidget(self.plot)
        self.setLayout(layout)

    def prepare_plot(self):
        x_label = "Time, s"
        y_label = "Voltage, mV"
        self.plot.setBackground("w")
        styles = {"color": "#413C58", "font-size": "15px"}
        self.plot.setLabel("left", y_label, **styles)
        self.plot.setLabel("bottom", x_label, **styles)
        self.plot.addLegend()
        self.plot.showGrid(x=True, y=True)

    def clear(self):
        self.redraw_timer.stop()
        self.buffers.clear()
        self.plot.clear()

    def get_plot_items(self):
        plot_item = self.plot.getPlotItem()
        return {item.name(): item for item in plot_item.items}

    def add_plots(self, data: List[Dict]):
        for dat in data:
            points = self.buffers.get(dat["channel"])
            if points is None or points.maxlen != State.plot_window:
                # The window can be changed while the monitor is running.
                points = self.buffers[dat["channel"]] = deque(points or (), maxlen=State.plot_window)
            points.append((dat["time"], dat["voltage"]))
        # Points only mark the plot as outdated: drawing is limited to 20 frames per second.
        if not self.redraw_timer.isActive():
            self.redraw_timer.start()

    def redraw(self):
        items = self.get_plot_items()
        for channel, points in self.buffers.items():
            graph_id = f"AI{channel}"
            item = items.get(graph_id)
            if item is None:
                pen = pg.mkPen(color=self.colors[channel - 1], width=2)
                item = self.plot.plot(name=graph_id, pen=pen, symbolSize=6, symbolBrush=pen.color())
            symbol = "o" if len(points) <= self.MAX_SYMBOLS else None
            if item.opts["symbol"] != symbol:
                item.setSymbol(symbol)
            item.setData(*zip(*points))
