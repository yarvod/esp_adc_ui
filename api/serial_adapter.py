"""API v1 over the USB serial port of the board; the port also carries the device log."""

import base64
import errno
import json
import logging
import os
import random
import re
import sys
import threading
import time
import zlib
from collections import deque

from api.constants import SERIAL_BAUDRATE
from api.exceptions import DeviceApiError, DeviceConnectionError
from api.files import save_download

try:
    from termios import error as _TermiosError
except ImportError:  # Windows
    _TermiosError = OSError


logger = logging.getLogger("esp32")

# serial.SerialException is an OSError; termios.error is not, although pyserial lets it through.
PORT_ERRORS = (OSError, _TermiosError)
READ_TIMEOUT = 0.1
RESEND_INTERVAL = 1.0
MIN_WAIT = 2.5  # Time for one answer after waiting for other threads.
MAX_REQUEST = 2048
MAX_LINE = 131072
FILE_CHUNK = 3072

# ESP-IDF warns about the flash chip and the I2C driver at every start; users can do nothing about it.
_DEVICE_LOG = re.compile(r"^([WE]) \((?!\d+\) (?:spi_flash|i2c): )|Brownout")
_ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")


def encode_frame(message):
    data = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return b"@%b*%08X\n" % (data, zlib.crc32(data))


def decode_frame(line):
    """Return the message of one line, or None for logs and damaged frames."""
    line = line.rstrip(b"\r")
    start = line.find(b"@{")
    while start >= 0:  # The remains of an unfinished line can precede a frame.
        data, _, checksum = line[start + 1 :].rpartition(b"*")
        if checksum == b"%08X" % zlib.crc32(data):
            try:
                message = json.loads(data)
            except ValueError:
                return None
            return message if isinstance(message, dict) else None
        start = line.find(b"@{", start + 1)
    return None


class _FairLock:
    """FIFO lock: with threading.Lock a download could take the port again before a waiting monitor."""

    def __init__(self):
        self._guard = threading.Lock()
        self._queue = deque()

    def __enter__(self):
        turn = threading.Event()
        with self._guard:
            self._queue.append(turn)
            if self._queue[0] is turn:
                turn.set()
        try:
            turn.wait()
        except BaseException:  # Ctrl+C must not leave a dead place in the queue.
            self._leave(turn)
            raise

    def __exit__(self, *args):
        self._leave(self._queue[0])

    def _leave(self, turn):
        with self._guard:
            self._queue.remove(turn)
            if self._queue:
                self._queue[0].set()


class _SerialLink:
    """The only owner of an open port in this process; opens it on demand."""

    def __init__(self, port):
        self.port = port
        self.users = 0  # Guarded by _registry.
        self.held = False
        self._lock = _FairLock()
        self._connection = None
        self._buffer = b""
        # The device repeats its last answer for a known request, also to a restarted program.
        self._id = random.randrange(1, 2**31)

    def request(self, method, path, body, timeout):
        queued = time.monotonic()
        with self._lock:
            deadline = max(queued + timeout, time.monotonic() + min(timeout, MIN_WAIT))
            self._id += 1
            message = {"id": self._id, "method": method, "path": path}
            if body is not None:
                message["body"] = body
            frame = encode_frame(message)
            if len(frame) > MAX_REQUEST:
                raise DeviceApiError("Слишком длинный запрос к ESP32", 413, "body_too_large")
            if self._connection is None:
                self._open()
            try:
                return self._exchange(frame, deadline)
            except PORT_ERRORS as exc:
                self._disconnect()
                raise DeviceConnectionError(f"Связь с ESP32 по USB потеряна ({self.port}): {exc}") from exc

    def close_unused(self):
        with self._lock:
            if self.users == 0:
                self._disconnect()

    def _open(self):
        try:
            import serial
        except ImportError as exc:
            raise DeviceConnectionError("Для подключения по USB установите пакет pyserial") from exc
        try:
            connection = serial.Serial(baudrate=SERIAL_BAUDRATE, timeout=READ_TIMEOUT, write_timeout=2, exclusive=True)
            connection.port = self.port
            # RTS without DTR resets the ESP32. The system sets both lines when it opens a port, so
            # keep both set: clearing them, one after the other, would pass through the reset state.
            connection.dtr = connection.rts = True
            connection.open()
        except PORT_ERRORS as exc:
            code = getattr(exc, "errno", None)
            # Windows reports a port opened by another program as "PermissionError(13, ...)".
            if code in (errno.EAGAIN, errno.EBUSY) or "PermissionError(13" in str(exc):
                raise DeviceConnectionError(f"USB-порт {self.port} занят другой программой") from exc
            reason = os.strerror(code) if code else exc
            raise DeviceConnectionError(f"Не удалось открыть USB-порт {self.port}: {reason}") from exc
        self._connection = connection
        self._buffer = b""

    def _disconnect(self):
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.close()
            except PORT_ERRORS as exc:
                logger.debug("%s: %s", self.port, exc)

    def _exchange(self, frame, deadline):
        # Free the system buffer from the log collected since the previous request.
        waiting = self._connection.in_waiting
        if waiting:
            self._receive(waiting)
        resend_at = 0
        while True:
            now = time.monotonic()
            if now >= deadline:
                raise DeviceConnectionError(
                    f"ESP32 не отвечает по USB ({self.port}). Проверьте порт и версию прошивки"
                )
            if now >= resend_at:
                # The device answers identical bytes once, so repeating is safe during a reboot
                # or after a damaged answer. The line break ends a possibly unfinished line.
                self._connection.write(b"\n" + frame)
                resend_at = time.monotonic() + RESEND_INTERVAL
            received, messages = self._receive(self._connection.in_waiting or 1)
            for message in messages:
                if message.get("id") == self._id:
                    return message
            if received and self._buffer.startswith(b"@"):
                resend_at = time.monotonic() + RESEND_INTERVAL  # A long answer is still arriving.

    def _receive(self, size):
        """Read up to `size` bytes; return their number and the messages completed by them."""
        data = self._connection.read(size)
        messages = []
        if b"\n" in data:
            *lines, self._buffer = (self._buffer + data).split(b"\n")
            for line in lines:
                message = decode_frame(line)
                if message is None:
                    self._forward_log(line)
                else:
                    messages.append(message)
        else:
            self._buffer += data
            if len(self._buffer) > MAX_LINE:
                self._buffer = b""
        return len(data), messages

    @staticmethod
    def _forward_log(line):
        text = _ANSI_COLOR.sub("", line.decode("utf-8", errors="replace")).strip()
        match = _DEVICE_LOG.search(text)
        if match:
            logger.log(logging.WARNING if match.group(1) == "W" else logging.ERROR, text)


_registry = threading.Lock()
_links = {}


def _link(port):
    """Requires _registry. Links are never removed, so an old link cannot compete for the port with a new one."""
    if os.name == "nt":
        port = port.upper()
    elif sys.platform == "darwin":
        port = port.replace("/dev/tty.", "/dev/cu.")  # The same device; tty.* waits for a modem.
    if port not in _links:
        _links[port] = _SerialLink(port)
    return _links[port]


def _acquire(port):
    with _registry:
        link = _link(port)
        link.users += 1
        return link


def _release(link):
    with _registry:
        link.users -= 1
        unused = link.users == 0
    if unused:
        link.close_unused()


def hold_serial_port(port):
    """Keep the shared link open between adapters, until release_serial_port(). Repeated calls are harmless."""
    if not port:
        return
    with _registry:
        link = _link(port)
        if not link.held:
            link.held = True
            link.users += 1


def release_serial_port(port):
    if not port:
        return
    with _registry:
        link = _link(port)
        if not link.held:
            return
        link.held = False
    _release(link)


def serial_port_in_use(port):
    """True while this process uses the port for an ESP32, even if the cable is unplugged at the moment."""
    if not port:
        return False
    with _registry:
        port = _link(port).port
        used = [link.port for link in _links.values() if link.users]
    if os.name == "nt":
        return port in used
    # On Linux /dev/serial/by-id/* are links to the same devices.
    return os.path.realpath(port) in map(os.path.realpath, used)


def list_serial_ports():
    """Return (device, description) pairs, USB ports first. Opens no port: that could reset another device."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    ports = []
    for info in sorted(list_ports.comports()):
        name = f"{info.device} {info.description}".lower()
        if any(word in name for word in ("bluetooth", "debug-console", "wlan-debug")):
            continue
        if sys.platform == "darwin" and not info.device.startswith("/dev/cu."):
            continue
        ports.append(info)
    ports.sort(key=lambda info: info.vid is None)
    return [(info.device, info.name if info.description in (None, "n/a") else info.description) for info in ports]


class SerialAdapter:
    """Same operations as HttpAdapter. All adapters of one port share one link."""

    def __init__(self, serial_port, timeout=10, **kwargs):
        self.serial_port = (serial_port or "").strip()
        if not self.serial_port:
            raise DeviceConnectionError("Выберите USB-порт ESP32")
        self.timeout = timeout
        self._link = _acquire(self.serial_port)

    def close(self):
        link, self._link = self._link, None
        if link is not None:
            _release(link)

    def request(self, method, path, body=None):
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("API path must be absolute on the device")
        # Counted separately: close() in another thread must neither wait for this request nor break it.
        link = _acquire(self.serial_port)
        try:
            answer = link.request(method, path, body, self.timeout)
        finally:
            _release(link)
        status, result = answer.get("status"), answer.get("body")
        if not isinstance(status, int) or not isinstance(result, dict):
            raise DeviceApiError("Некорректный формат ответа ESP32")
        if not 200 <= status < 300:
            detail = result.get("error")
            detail = detail if isinstance(detail, dict) else {}
            raise DeviceApiError(
                detail.get("message", f"Ошибка ESP32: {status}"), status, detail.get("code", "device_error")
            )
        return result

    def download(self, path, target, on_progress=None, chunk_size=FILE_CHUNK):
        if chunk_size <= 0:
            raise ValueError("Download chunk size must be positive")
        length = min(chunk_size, FILE_CHUNK)
        return save_download(target, lambda offset: self._blocks(path, offset, length), on_progress)

    def _blocks(self, path, offset, length):
        # Every chunk is a separate request, so other threads take turns with a download.
        while True:
            answer = self.request("GET", f"{path}?offset={offset}&length={length}")
            try:
                size = int(answer["size"])
                data = base64.b64decode(answer["data"], validate=True)
                valid = answer["offset"] == offset and len(data) <= length and offset + len(data) <= size
            except (KeyError, TypeError, ValueError) as exc:
                raise DeviceApiError("Некорректный блок файла ESP32") from exc
            if not valid:
                raise DeviceApiError("Некорректный блок файла ESP32")
            yield size, data
            offset += len(data)
            if not data or offset == size:
                return
