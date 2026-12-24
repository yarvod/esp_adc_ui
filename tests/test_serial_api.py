import base64
import errno
import json
import os
import random
import select
import sys
import tempfile
import threading
import time
import unittest
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import serial

from api import EspAdc, routes
from api.constants import SERIAL
from api.exceptions import DeviceApiError, DeviceConnectionError, DownloadCancelled
from api.serial_adapter import (
    SerialAdapter,
    _FairLock,
    decode_frame,
    encode_frame,
    hold_serial_port,
    list_serial_ports,
    release_serial_port,
    serial_port_in_use,
)


class FakeDevice:
    """The firmware side of a pty: serial_session.cpp with log lines between frames and switchable faults."""

    def __init__(self, directory):
        self.port = str(Path(directory) / "ttyESP")  # A link, so that a replugged pty keeps its name.
        self.files = {}
        self.recording = False
        self.executed, self.frames = [], []
        self.faults = deque()  # One per answer: a function of the frame.
        self.delay = 0
        self.master = None
        self.plug()

    def plug(self, boot=0.0):
        self.master, self.slave = os.openpty()
        os.set_blocking(self.master, False)
        os.symlink(os.ttyname(self.slave), self.port)
        self.last_request = self.last_frame = None
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.serve, args=(self.master, self.stopped, boot), daemon=True)
        self.thread.start()

    def unplug(self):
        if self.stopped.is_set():
            return
        self.stopped.set()
        if threading.current_thread() is not self.thread:
            self.thread.join()
        os.unlink(self.port)
        os.close(self.master)
        os.close(self.slave)

    def write(self, data):
        while data and not self.stopped.is_set():  # Nobody may be reading any more.
            try:
                data = data[os.write(self.master, data) :]
            except BlockingIOError:
                time.sleep(0.002)

    def serve(self, master, stopped, boot):
        ready_at = time.monotonic() + boot
        booting = boot > 0
        buffer = b""
        while not stopped.is_set():
            readable = select.select([master], [], [], 0.01)[0]
            data = os.read(master, 4096) if readable else b""
            if booting:  # The driver is not installed yet: input is lost.
                if time.monotonic() < ready_at:
                    if data:
                        self.write(bytes([0xF8, 0x00, 0x40, 0x7B, 0x0A, 0xE0, 0x80, 0x40]))
                    continue
                booting = False
                self.write(b"\r\nI (31) boot: ESP-IDF v5.5\r\nW (900) main: SD mount failed\nBrownout detector\n")
            *lines, buffer = (buffer + data).split(b"\n")
            for line in lines:
                self.process(line)
                if stopped.is_set():
                    return

    def process(self, line):
        payload, _, checksum = line[1:].rpartition(b"*")
        if line[:1] != b"@" or checksum != b"%08X" % zlib.crc32(payload):
            return
        self.frames.append(payload)
        if payload != self.last_request:
            request = json.loads(payload)
            time.sleep(self.delay)
            self.executed.append((request["method"], request["path"], request.get("body")))
            status, body = self.handle(*self.executed[-1])
            answer = json.dumps({"id": request["id"], "status": status, "body": body}).encode()
            self.last_request, self.last_frame = payload, b"@%b*%08X\n" % (answer, zlib.crc32(answer))
        if self.stopped.is_set():
            return
        self.write(b"I (12345) http: some log line with @ and *\n")
        fault = self.faults.popleft() if self.faults else bytes
        self.write(fault(self.last_frame))

    def handle(self, method, target, body):
        url = urlsplit(target)
        if url.path == routes.STATUS:
            return 200, {"device": "esp_adc", "api_version": 1}
        if url.path == routes.ADC:
            return 200, {"timestamp_ms": 1791819045123, "adc0_mv": 1, "adc1_mv": 2.5, "adc2_mv": -3}
        if url.path == routes.START:
            if self.recording:
                return 409, {"error": {"code": "conflict", "message": "Recording already active"}}
            self.recording = True
            return 200, {"recording": True, "filename": body["filename"], "error": ""}
        if url.path == routes.RECORDING:
            return 200, {"recording": self.recording, "filename": "", "error": "", "written": 7, "dropped": 1}
        if url.path == routes.FILES:
            return 200, {"files": [{"name": name, "size": len(data)} for name, data in self.files.items()]}
        if url.path == routes.WIFI:
            return 200, {"message": body["ssid"]}
        name = url.path.rpartition("/")[2]
        if name in self.files:
            query = {key: int(value[0]) for key, value in parse_qs(url.query).items()}
            offset, data = query["offset"], self.files[name]
            if offset > len(data):
                return 400, {"error": {"code": "invalid_argument", "message": "Offset is outside the file"}}
            chunk = data[offset : offset + min(query["length"], 3072)]
            return 200, {"offset": offset, "size": len(data), "data": base64.b64encode(chunk).decode()}
        return 404, {"error": {"code": "not_found", "message": "Unknown API endpoint"}}


def lost(frame):
    return b""


def damaged(frame):
    middle = len(frame) // 2
    return frame[:middle] + bytes([frame[middle] ^ 1]) + frame[middle + 1 :]


def truncated(frame):
    return frame[: len(frame) // 2]


class FrameTests(unittest.TestCase):
    def test_frame_survives_logs_in_the_same_line(self):
        message = {"id": 7, "body": {"ssid": "сеть @{*"}}
        frame = encode_frame(message).rstrip(b"\n")
        self.assertRegex(frame, rb"^@\{.*\}\*[0-9A-F]{8}$")
        self.assertEqual(decode_frame(frame + b"\r"), message)
        self.assertEqual(decode_frame(b'\x00\xf8 log @{"id":1' + frame), message)

    def test_logs_and_damaged_frames_are_not_messages(self):
        frame = encode_frame({"id": 7}).rstrip(b"\n")
        for line in (b"", b"@{", b"I (1) main: ok", frame[:-1], damaged(frame), frame.lower() + b" ", b"@[]*0D4A1185"):
            with self.subTest(line=line):
                self.assertIsNone(decode_frame(line))


class FairLockTests(unittest.TestCase):
    def test_waiting_thread_goes_before_the_previous_owner(self):
        lock, order = _FairLock(), []

        def work():
            with lock:
                order.append("waiting")

        for _ in range(20):
            order.clear()
            thread = threading.Thread(target=work)
            with lock:
                thread.start()
                while len(lock._queue) < 2:
                    time.sleep(0.001)
            with lock:
                order.append("previous")
            thread.join()
            self.assertEqual(order, ["waiting", "previous"])


@unittest.skipIf(os.name == "nt", "Requires a pseudo-terminal")
class SerialIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.device = FakeDevice(self.directory)
        self.addCleanup(self.device.unplug)
        self.addCleanup(release_serial_port, self.device.port)
        self.opened = []

        def open_port(*args, **kwargs):
            self.opened.append(real_serial(*args, **kwargs))
            return self.opened[-1]

        real_serial = serial.Serial
        for target, value in (
            ("serial.Serial", open_port),
            ("api.serial_adapter.SERIAL_BAUDRATE", 115200),  # A pty has no 460800 on macOS.
            ("api.serial_adapter.RESEND_INTERVAL", 0.15),
            ("api.files.PAUSE", 0.02),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def esp(self, **options):
        return EspAdc(adapter=SERIAL, serial_port=self.device.port, **options)

    def test_requests_and_device_errors(self):
        with self.esp() as esp:
            self.assertEqual(esp.get_status()["api_version"], 1)
            self.assertEqual(esp.read_sample(), (1791819045123, (1, 2.5, -3)))
            self.assertEqual(esp.get_recording()["written"], 7)
            self.assertEqual(esp.set_wifi("own", "сеть", "12345678"), "сеть")
            self.assertIn("a.txt", esp.start_record("a.txt"))
            with self.assertRaises(DeviceApiError) as error:
                esp.start_record("b.txt")
            self.assertEqual((error.exception.status, error.exception.code), (409, "conflict"))
            with self.assertRaises(DeviceApiError) as error:
                esp.delete_file("missing.txt")
            self.assertEqual(error.exception.status, 404)
        self.assertEqual(len(self.device.frames), len(self.device.executed))

    def test_oversized_request_is_not_sent(self):
        with self.esp() as esp, self.assertRaises(DeviceApiError) as error:
            esp.set_wifi("own", "x" * 2048, "12345678")
        self.assertEqual(error.exception.status, 413)
        self.assertEqual(self.device.frames, [])

    def test_lost_and_damaged_answers_do_not_repeat_the_command(self):
        for fault in (lost, damaged, truncated):
            with self.subTest(fault=fault.__name__), self.esp() as esp:
                self.device.recording = False
                self.device.frames.clear()
                self.device.executed.clear()
                self.device.faults.append(fault)
                esp.start_record("a.txt")
                self.assertEqual(len(self.device.executed), 1)
                self.assertEqual(len(self.device.frames), 2)
                self.assertEqual(self.device.frames[0], self.device.frames[1])

    def test_answers_to_other_requests_are_ignored(self):
        foreign = encode_frame({"id": 1, "status": 200, "body": {"device": "other"}})
        self.device.faults.append(lambda frame: foreign + frame)
        with self.esp() as esp:
            self.assertEqual(esp.get_status()["device"], "esp_adc")

    def test_slow_boot_with_garbage_and_device_log(self):
        self.device.unplug()
        self.device.plug(boot=0.6)
        with self.assertLogs("esp32", "WARNING") as log, self.esp() as esp:
            self.assertEqual(esp.get_status()["api_version"], 1)
        messages = [(record.levelname, record.getMessage()) for record in log.records]
        self.assertEqual(messages, [("WARNING", "W (900) main: SD mount failed"), ("ERROR", "Brownout detector")])
        self.assertEqual(len(self.device.executed), 1)

    def test_long_answer_is_not_requested_again(self):
        self.device.files = {f"data_{i:04}.txt": b"" for i in range(200)}

        def slowly(frame):
            for start in range(0, len(frame) - 1000, 1000):
                self.device.write(frame[start : start + 1000])
                time.sleep(0.05)
            return frame[start + 1000 :]

        self.device.faults.append(slowly)
        with self.esp() as esp:
            self.assertEqual(len(esp.get_files()), 200)
        self.assertEqual(len(self.device.frames), 1)

    def test_silent_device_is_reported_without_mentioning_http(self):
        self.device.faults.extend([lost] * 20)
        with self.esp(timeout=0.4) as esp, self.assertRaises(DeviceConnectionError) as error:
            esp.get_status()
        self.assertIn(self.device.port, str(error.exception))
        self.assertNotIn("HTTP", str(error.exception))
        self.assertGreaterEqual(len(self.device.frames), 2)

    def test_cable_can_be_replugged(self):
        with self.esp() as esp:
            esp.get_status()
            self.device.unplug()
            for _ in range(2):
                with self.assertRaises(DeviceConnectionError):
                    esp.get_status()
            self.assertTrue(serial_port_in_use(self.device.port))
            self.device.plug()
            self.assertEqual(esp.get_status()["api_version"], 1)

    def test_adapters_share_one_connection(self):
        with ThreadPoolExecutor(8) as pool, self.esp():

            def read(_):
                with self.esp() as esp:
                    return [esp.read_sample()[1] for _ in range(5)]

            for values in pool.map(read, range(8)):
                self.assertEqual(values, [(1, 2.5, -3)] * 5)
        self.assertEqual(len(self.opened), 1)
        self.assertFalse(self.opened[0].is_open)
        self.assertFalse(serial_port_in_use(self.device.port))

    def test_held_port_stays_open_between_adapters(self):
        port = self.device.port
        hold_serial_port(port)
        hold_serial_port(port)
        for _ in range(3):
            with self.esp() as esp:
                esp.get_status()
        self.assertEqual(len(self.opened), 1)
        self.assertTrue(self.opened[0].is_open)
        self.assertTrue(serial_port_in_use(port))
        self.assertTrue(serial_port_in_use(os.path.realpath(port)))
        release_serial_port(port)
        release_serial_port(port)
        self.assertFalse(self.opened[0].is_open)
        self.assertFalse(serial_port_in_use(port))

    def test_close_does_not_wait_for_a_request_of_another_thread(self):
        self.device.delay = 0.4
        esp = self.esp()
        with ThreadPoolExecutor(1) as pool, esp:
            result = pool.submit(esp.get_status)
            time.sleep(0.1)
            started = time.monotonic()
            esp.close()
            self.assertLess(time.monotonic() - started, 0.1)
            self.assertEqual(result.result(5)["api_version"], 1)
        self.assertFalse(self.opened[0].is_open)

    def test_port_is_exclusive(self):
        with self.esp() as esp:
            esp.get_status()
            with self.assertRaises(serial.SerialException):
                serial.Serial(self.device.port, exclusive=True)

    def test_download_with_damaged_and_lost_blocks(self):
        content = random.Random(1).randbytes(10000)
        self.device.files["a.txt"] = content
        self.device.faults.extend([bytes, damaged, bytes, lost])
        progress = []
        with self.esp() as esp:
            ok, _ = esp.download_file("a.txt", lambda *args: progress.append(args), dest_path=self.directory / "a")
        self.assertTrue(ok)
        self.assertEqual((self.directory / "a").read_bytes(), content)
        self.assertEqual(progress, [(3072, 10000), (6144, 10000), (9216, 10000), (10000, 10000)])

    def test_download_continues_after_replugging(self):
        content = random.Random(2).randbytes(9000)
        self.device.files["a.txt"] = content
        replugged = []

        def replug(downloaded, total):
            if downloaded > 3000 and not replugged:
                replugged.append(downloaded)
                self.device.unplug()
                self.device.plug()

        with self.esp() as esp:
            esp.download_file("a.txt", replug, dest_path=self.directory / "a")
        self.assertEqual((self.directory / "a").read_bytes(), content)
        offsets = [parse_qs(urlsplit(path).query)["offset"][0] for _, path, _ in self.device.executed]
        self.assertEqual(offsets, ["0", "3072", "6144"])

    def test_download_of_empty_and_growing_files(self):
        self.device.files = {"empty.txt": b"", "active.txt": b"1" * 5000}

        def grow(downloaded, total):
            self.device.files["active.txt"] += b"2" * 100

        with self.esp() as esp:
            esp.download_file("empty.txt", dest_path=self.directory / "empty")
            esp.download_file("active.txt", grow, dest_path=self.directory / "active")
        self.assertEqual((self.directory / "empty").read_bytes(), b"")
        self.assertEqual((self.directory / "active").read_bytes(), b"1" * 5000)

    def test_failed_download_keeps_the_existing_file(self):
        target = self.directory / "a"
        target.write_bytes(b"existing recording")
        self.device.files["a.txt"] = b"1" * 9000

        def cancel(downloaded, total):
            raise DownloadCancelled

        def shrink(downloaded, total):
            self.device.files["a.txt"] = b"1" * 4000

        with self.esp() as esp:
            for error, name, on_progress in (
                (DeviceApiError, "missing.txt", None),
                (DownloadCancelled, "a.txt", cancel),
                (DeviceApiError, "a.txt", shrink),
            ):
                with self.subTest(name=name, error=error), self.assertRaises(error):
                    esp.download_file(name, on_progress, dest_path=target)
        self.assertEqual(target.read_bytes(), b"existing recording")
        self.assertEqual(list(self.directory.glob("*.part")) + list(self.directory.glob(".*.part")), [])

    def test_monitor_takes_turns_with_a_download(self):
        self.device.files["big.txt"] = bytes(3072 * 60)
        self.device.delay = 0.003
        with ThreadPoolExecutor(1) as pool, self.esp() as esp:

            def download():
                with self.esp() as other:
                    return other.download_file("big.txt", dest_path=self.directory / "big")

            transfer = pool.submit(download)
            while not transfer.done():
                esp.read_sample()
            self.assertTrue(transfer.result()[0])
        kinds = "".join("m" if path == routes.ADC else "d" for _, path, _ in self.device.executed)
        self.assertEqual(kinds.count("d"), 60)
        self.assertGreater(kinds.count("m"), 30, kinds)


class SerialPortTests(unittest.TestCase):
    def test_open_keeps_both_control_lines_equal_and_reports_a_busy_port(self):
        events = []

        class Port:
            def __init__(self, **options):
                events.append(options)

            def __setattr__(self, name, value):
                events.append((name, value))

            def open(self):
                events.append("open")
                raise serial.SerialException(errno.EBUSY, "busy")

        with patch("serial.Serial", Port), EspAdc(adapter=SERIAL, serial_port="COM250") as esp:
            with self.assertRaisesRegex(DeviceConnectionError, "COM250 занят"):
                esp.get_status()
        self.assertTrue(events[0]["exclusive"])
        self.assertEqual(events[0]["baudrate"], 460800)
        self.assertEqual(set(events[1:-1]), {("port", "COM250"), ("dtr", True), ("rts", True)})
        self.assertEqual(events[-1], "open")

    def test_port_must_be_chosen_and_present(self):
        for port in ("", None, "  "):
            with self.subTest(port=port), self.assertRaisesRegex(DeviceConnectionError, "Выберите"):
                SerialAdapter(port)
        hold_serial_port("")
        release_serial_port("")
        self.assertFalse(serial_port_in_use(""))
        with EspAdc(adapter=SERIAL, serial_port="COM251") as esp:
            with self.assertRaisesRegex(DeviceConnectionError, "COM251"):
                esp.get_status()

    def test_missing_pyserial_is_explained(self):
        with patch.dict(sys.modules, {"serial": None}), EspAdc(adapter=SERIAL, serial_port="COM250") as esp:
            with self.assertRaisesRegex(DeviceConnectionError, "pyserial"):
                esp.get_status()

    def list_ports(self, platform, *ports):
        class Port(SimpleNamespace):
            def __lt__(self, other):
                return self.device < other.device

        ports = [Port(device=d, name=d.rpartition("/")[2], description=text, vid=vid) for d, text, vid in ports]
        with patch("serial.tools.list_ports.comports", return_value=ports), patch(
            "api.serial_adapter.sys.platform", platform
        ), patch("serial.Serial", side_effect=AssertionError("port opened")):
            return list_serial_ports()

    def test_port_list_on_macos(self):
        self.assertEqual(
            self.list_ports(
                "darwin",
                ("/dev/cu.Bluetooth-Incoming-Port", "n/a", None),
                ("/dev/cu.debug-console", "n/a", None),
                ("/dev/cu.other", "n/a", None),
                ("/dev/tty.usbserial-0001", "CP2102", 0x10C4),
                ("/dev/cu.usbserial-0001", "CP2102", 0x10C4),
            ),
            [("/dev/cu.usbserial-0001", "CP2102"), ("/dev/cu.other", "cu.other")],
        )

    def test_usb_ports_come_first(self):
        ports = self.list_ports("win32", ("COM1", "Communications Port", None), ("COM7", "Silicon Labs", 0x10C4))
        self.assertEqual([device for device, _ in ports], ["COM7", "COM1"])


if __name__ == "__main__":
    unittest.main()
