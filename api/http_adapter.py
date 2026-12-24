import json
import threading
from http.client import HTTPConnection, HTTPException, IncompleteRead
from urllib.parse import urlsplit, urlunsplit

from api.exceptions import DeviceApiError, DeviceConnectionError
from api.files import save_download


MAX_JSON = 65536


class HttpAdapter:
    """Bounded HTTP requests over one kept connection; downloads use their own."""

    def __init__(self, host, port=80, timeout=10, **kwargs):
        raw = host.strip()
        parsed = urlsplit(raw if "://" in raw else f"http://{raw}")
        if (
            parsed.scheme != "http"
            or not parsed.hostname
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise DeviceConnectionError("Укажите IP/имя ESP32 или http://адрес без пути API")
        if parsed.username or parsed.password:
            raise DeviceConnectionError("Адрес устройства не должен содержать учётные данные")
        try:
            number = parsed.port or int(port)
        except (TypeError, ValueError) as exc:
            raise DeviceConnectionError("Некорректный HTTP-порт") from exc
        if not 1 <= number <= 65535:
            raise DeviceConnectionError("HTTP-порт должен быть от 1 до 65535")
        hostname = parsed.hostname
        # http.client never uses proxies and reconnects by itself after close().
        try:
            self._connection = HTTPConnection(hostname, number, timeout=timeout)
        except HTTPException as exc:
            raise DeviceConnectionError("Укажите IP/имя ESP32 или http://адрес без пути API") from exc
        self._lock = threading.Lock()
        if ":" in hostname:
            hostname = f"[{hostname}]"
        self.base_url = urlunsplit(("http", f"{hostname}:{number}", "", "", ""))
        self.timeout = timeout

    def close(self):
        with self._lock:
            self._connection.close()

    @staticmethod
    def _open(connection, method, path, body=None, headers=None):
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("API path must be absolute on the device")
        data = None if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        headers = {"Accept": "application/json", **(headers or {})}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if method == "POST":
            connection.close()  # Only a new connection excludes a silent repetition below.
        reused = connection.sock is not None
        try:
            try:
                connection.request(method, path, data, headers)
                return connection.getresponse()
            except TimeoutError:
                raise
            except (OSError, HTTPException):
                # The device closes idle connections and forgets them after a restart.
                if not reused:
                    raise
                connection.close()
                connection.request(method, path, data, headers)
                return connection.getresponse()
        except (OSError, HTTPException) as exc:
            connection.close()
            raise DeviceConnectionError(f"Не удалось обратиться к ESP32 по HTTP: {exc}") from exc

    @staticmethod
    def _read_json(connection, response):
        """Return the parsed body, or None when it is not JSON."""
        try:
            data = response.read(MAX_JSON)
            if response.length and len(data) < MAX_JSON:
                raise IncompleteRead(data, response.length)
        except (OSError, HTTPException) as exc:
            connection.close()
            raise DeviceConnectionError(f"Соединение с ESP32 по HTTP прервано: {exc}") from exc
        finally:
            if not response.isclosed():
                response.close()
                connection.close()  # Unread data would be taken for the next answer.
        try:
            return json.loads(data)
        except ValueError:
            return None

    def _check_status(self, connection, response):
        if 200 <= response.status < 300:
            return
        message, code = f"HTTP Error {response.status}: {response.reason}", "http_error"
        try:
            detail = self._read_json(connection, response)["error"]
            message, code = detail.get("message", message), detail.get("code", code)
        except (KeyError, AttributeError, TypeError):
            pass
        raise DeviceApiError(message, response.status, code)

    def request(self, method, path, body=None):
        with self._lock:
            response = self._open(self._connection, method, path, body)
            self._check_status(self._connection, response)
            content_type = response.headers.get_content_type()
            result = self._read_json(self._connection, response)
        if content_type != "application/json":
            raise DeviceApiError("Устройство вернуло не JSON. Обновите прошивку ESP32.")
        if result is None:
            raise DeviceApiError("Некорректный JSON-ответ ESP32")
        if not isinstance(result, dict):
            raise DeviceApiError("Некорректный формат ответа ESP32")
        return result

    def download(self, path, target, on_progress=None, chunk_size=65536):
        if chunk_size <= 0:
            raise ValueError("Download chunk size must be positive")
        return save_download(target, lambda offset: self._blocks(path, offset, chunk_size), on_progress)

    def _blocks(self, path, offset, chunk_size):
        connection = HTTPConnection(self._connection.host, self._connection.port, timeout=self.timeout)
        response = None
        try:
            response = self._open(
                connection, "GET", f"{path}?offset={offset}" if offset else path, headers={"Connection": "close"}
            )
            self._check_status(connection, response)
            if response.headers.get_content_type() != "application/octet-stream":
                raise DeviceApiError("Ожидался файл с SD-карты")
            try:
                total = int(response.headers["X-File-Size"])
            except (TypeError, ValueError) as exc:
                raise DeviceApiError("Устройство не передало размер файла") from exc
            if total < 0:
                raise DeviceApiError("Некорректный размер файла")
            # Firmware before 1.1.2 ignores the offset and does not send this header.
            position = response.headers.get("X-File-Offset")
            if offset and position != str(offset):
                raise DeviceApiError("Устройство не продолжило скачивание с места обрыва")
            yield total, b""
            while True:
                try:
                    data = response.read1(chunk_size)
                except (OSError, HTTPException) as exc:
                    if position is None and offset < total:
                        raise DeviceApiError(f"Файл скачан не полностью: {offset}/{total} байт") from exc
                    raise DeviceConnectionError(f"Скачивание по HTTP прервано: {exc}") from exc
                if not data:
                    return
                offset += len(data)
                if offset > total:
                    raise DeviceApiError(f"Размер файла не совпадает: {offset}/{total} байт")
                yield total, data
        finally:
            if response is not None:
                response.close()
            connection.close()
