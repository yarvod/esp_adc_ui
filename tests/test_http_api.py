import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from api import EspAdc
from api import routes
from api.exceptions import DeviceApiError, DeviceConnectionError, DownloadCancelled


class DeviceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    calls = []
    config = {
        "sample_interval_ms": 10,
        "average_samples": 1,
        "ema_alpha": 0.25,
        "record_every": 1,
        "flush_samples": 860,
        "flush_interval_ms": 1000,
        "rtc_poll_interval_ms": 20,
        "gain": 1,
    }
    download_started = threading.Event()
    download_release = threading.Event()

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.handle_api()

    do_PUT = do_POST = do_DELETE = do_GET

    def handle_api(self):
        size = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(size)) if size else None
        self.calls.append((self.command, self.path, body))
        if self.path.startswith(routes.FILES + "/") and self.command == "GET":
            content = b"1791819045123; 1.0; 2.0; 3.0\n" * 16
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-File-Size", str(len(content) + (10 if "broken" in self.path else 0)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.download_started.set()
            if "slow" in self.path:
                self.download_release.wait(5)
            for offset in range(0, len(content), 31):
                chunk = content[offset : offset + 31]
                self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            self.close_connection = True
            return
        status = 200
        if self.path == routes.STATUS:
            result = {"device": "esp_adc", "api_version": 1, "ip": "192.168.4.1"}
        elif self.path == routes.CONFIG:
            if body is not None:
                type(self).config = body
            result = self.config
        elif self.path == routes.ADC:
            result = {"timestamp_ms": 1791819045123, "sequence": 23, "adc0_mv": 1, "adc1_mv": 2, "adc2_mv": 3}
        elif self.path == routes.RTC:
            result = {"timestamp_ms": 1791819045123, "utc": "2026-10-12T15:30:45Z"}
        elif self.path == routes.GAIN:
            result = {"gain": body["gain"] if body else 1}
        elif self.path == routes.IP:
            result = {"ip": "192.168.4.1"}
        elif self.path == routes.WIFI:
            result = {"mode": "own", "ssid": "esp", "message": "Wi-Fi saved"}
        elif self.path == routes.START:
            status = 409
            result = {"error": {"code": "conflict", "message": "Recording already active"}}
        elif self.path in (routes.STOP, routes.RECORDING):
            result = {"recording": False, "filename": "last.txt", "error": ""}
        elif self.path == routes.FILES:
            result = {"files": [{"name": "last.txt", "size": 123}]}
        elif self.path.startswith(routes.FILES + "/"):
            result = {"message": "File deleted"}
        elif self.path in (routes.MOUNT, routes.UNMOUNT):
            result = {"message": "SD ready"}
        else:
            status = 404
            result = {"error": {"code": "not_found", "message": "Missing"}}
        encoded = json.dumps(result).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(encoded)
        self.close_connection = True


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # Clients of these tests leave in the middle of an answer.


class HttpIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = QuietServer(("127.0.0.1", 0), DeviceHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def device(self):
        return EspAdc(host="127.0.0.1", port=self.server.server_port)

    def test_typed_methods_cover_old_socket_operations(self):
        with self.device() as device:
            self.assertEqual(device.get_status()["api_version"], 1)
            self.assertEqual(device.get_ip(), "192.168.4.1")
            self.assertEqual(device.get_gain(), 1)
            self.assertEqual(device.set_gain(2), 2)
            self.assertEqual(device.get_wifi()["ssid"], "esp")
            self.assertEqual(device.set_wifi("own", "esp", "12345678"), "Wi-Fi saved")
            self.assertEqual(device.set_wifi("both", "router", "12345678"), "Wi-Fi saved")
            self.assertEqual(device.check_recording_status(), "Not recording")
            self.assertIn("last.txt", device.stop_record())
            self.assertEqual(device.get_files()[0]["size"], 123)
            self.assertEqual(device.delete_file("last.txt"), "File deleted")
            self.assertEqual(device.init_sd(), "SD ready")
            self.assertEqual(device.deinit_sd(), "SD ready")
        self.assertIn(("PUT", routes.GAIN, {"gain": 2}), DeviceHandler.calls)
        self.assertIn(
            ("PUT", routes.WIFI, {"mode": "own", "ssid": "esp", "password": "12345678"}), DeviceHandler.calls
        )
        self.assertIn(
            ("PUT", routes.WIFI, {"mode": "both", "ssid": "router", "password": "12345678"}), DeviceHandler.calls
        )

    def test_device_conflict_is_visible_to_caller(self):
        with self.device() as device, self.assertRaises(DeviceApiError) as error:
            device.start_record()
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(error.exception.code, "conflict")

    def test_configuration_round_trip(self):
        with self.device() as device:
            config = device.get_config()
            config.update(sample_interval_ms=20, average_samples=10, record_every=2)
            self.assertEqual(device.set_config(config), config)
            self.assertEqual(device.get_config(), config)
        self.assertIn(("PUT", routes.CONFIG, config), DeviceHandler.calls)

    def test_several_clients_can_poll_while_download_is_waiting(self):
        DeviceHandler.download_started.clear()
        DeviceHandler.download_release.clear()
        try:
            with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=5) as pool:
                target = Path(directory) / "slow.txt"

                def download():
                    with self.device() as device:
                        return device.download_file("slow.txt", dest_path=target)

                transfer = pool.submit(download)
                self.assertTrue(DeviceHandler.download_started.wait(2))

                def monitor():
                    with self.device() as device:
                        return device.read_sample(), device.get_rtc_time(), device.get_status()

                reads = [pool.submit(monitor) for _ in range(4)]
                for read in reads:
                    self.assertEqual(read.result(timeout=2)[0][1], (1, 2, 3))
                self.assertFalse(transfer.done())
                DeviceHandler.download_release.set()
                self.assertTrue(transfer.result(timeout=2)[0])
                self.assertTrue(target.read_bytes().startswith(b"1791819045123;"))
        finally:
            DeviceHandler.download_release.set()

    def test_incomplete_download_does_not_replace_existing_file(self):
        with tempfile.TemporaryDirectory() as directory, self.device() as device:
            target = Path(directory) / "saved.txt"
            target.write_bytes(b"existing recording")
            with self.assertRaises(DeviceApiError):
                device.download_file("broken.txt", dest_path=target)
            self.assertEqual(target.read_bytes(), b"existing recording")
            self.assertEqual(list(Path(directory).glob("*.part")), [])

    def test_invalid_filename_never_reaches_device(self):
        with self.device() as device:
            for name in ("../test.txt", "folder/test.txt", ".hidden", "a" * 33):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    device.delete_file(name)

    def test_cancelled_download_cleans_up_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory, self.device() as device:
            target = Path(directory) / "saved.txt"
            target.write_bytes(b"existing recording")

            def cancel(downloaded, total):
                raise DownloadCancelled

            with self.assertRaises(DownloadCancelled):
                device.download_file("last.txt", dest_path=target, on_progress=cancel, chunk_size=128)
            self.assertEqual(target.read_bytes(), b"existing recording")
            self.assertEqual(list(Path(directory).glob("*.part")), [])


class KeepAliveHandler(BaseHTTPRequestHandler):
    """New firmware: connections stay open, downloads accept an offset."""

    protocol_version = "HTTP/1.1"
    content = bytes(range(256)) * 40

    def log_message(self, *args):
        pass

    def fault(self):
        return self.server.faults.pop(0) if self.server.faults else ""

    def handle_api(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.command, self.path, self.client_address[1]))
        fault = self.fault()
        if fault == "drop":
            self.close_connection = True
            return
        url = urlsplit(self.path)
        if url.path.startswith(routes.FILES + "/"):
            return self.send_file(fault, int(parse_qs(url.query).get("offset", ["0"])[0]))
        result = b"{}" if not body else body
        if fault == "html":
            result = b"<html>" * 20000
        self.send_response(200)
        self.send_header("Content-Type", "text/html" if fault == "html" else "application/json")
        self.send_header("Content-Length", str(len(result) + (10 if fault == "truncate" else 0)))
        self.end_headers()
        self.wfile.write(result)
        # As after a restart or a purge of idle connections: the client is not told.
        self.close_connection = fault in ("close", "truncate")

    do_GET = do_PUT = do_POST = do_DELETE = handle_api

    def send_file(self, fault, offset):
        if fault == "busy":
            error = b'{"error":{"code":"conflict","message":"Too many active downloads"}}'
            self.send_response(409)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(error)))
            self.end_headers()
            self.wfile.write(error)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-File-Size", str(len(self.content)))
        if "old" not in self.path:
            self.send_header("X-File-Offset", str(offset))
        self.end_headers()
        data = self.content[offset:]
        if fault == "break":
            data = data[:1500]
        if fault == "extra":
            data += b"extra"
        for start in range(0, len(data), 1000):
            chunk = data[start : start + 1000]
            self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
        if fault not in ("break", "end"):
            self.wfile.write(b"0\r\n\r\n")
        self.close_connection = True


class KeepAliveTests(unittest.TestCase):
    def setUp(self):
        self.server = QuietServer(("127.0.0.1", 0), KeepAliveHandler)
        self.server.calls, self.server.faults = [], []
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.device = EspAdc(host="127.0.0.1", port=self.server.server_port, timeout=2)
        self.addCleanup(self.device.close)
        self.device._set_adapter()
        self.request = self.device.adapter.request
        pause = patch("api.files.PAUSE", 0.01)
        pause.start()
        self.addCleanup(pause.stop)

    def methods(self):
        return [call[0] for call in self.server.calls]

    def connections(self):
        return [call[2] for call in self.server.calls]

    def test_requests_use_one_connection_also_from_several_threads(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda i: self.request("PUT", routes.CONFIG, {"i": i}), range(40)))
        self.assertEqual(results, [{"i": i} for i in range(40)])
        self.assertEqual(len(set(self.connections())), 1)

    def test_stale_connection_is_replaced_once(self):
        for method in ("GET", "PUT", "DELETE"):
            with self.subTest(method=method):
                self.server.calls.clear()
                self.server.faults = ["close"]
                self.request("GET", routes.STATUS)
                self.request(method, routes.CONFIG)
                self.assertEqual(len(set(self.connections())), 2)

    def test_dropped_request_is_repeated_only_on_a_reused_connection(self):
        self.server.faults = ["", "drop", "drop"]
        self.request("GET", routes.STATUS)
        with self.assertRaises(DeviceConnectionError):
            self.request("GET", routes.STATUS)
        self.assertEqual(len(self.server.calls), 3)
        self.server.faults = ["drop"]
        with self.assertRaises(DeviceConnectionError):
            self.request("GET", routes.STATUS)
        self.assertEqual(len(self.server.calls), 4)
        self.assertEqual(self.request("GET", routes.STATUS), {})

    def test_post_uses_a_new_connection_and_is_never_repeated(self):
        self.request("GET", routes.STATUS)
        self.server.faults = ["drop"]
        with self.assertRaises(DeviceConnectionError):
            self.request("POST", routes.START, {"filename": ""})
        self.assertEqual(self.methods(), ["GET", "POST"])
        self.assertEqual(len(set(self.connections())), 2)

    def test_unread_or_incomplete_answers_do_not_affect_the_next_request(self):
        self.server.faults = ["html", "", "truncate", ""]
        with self.assertRaises(DeviceApiError):
            self.request("GET", routes.STATUS)
        self.assertEqual(self.request("PUT", routes.CONFIG, {"a": 1}), {"a": 1})
        with self.assertRaises(DeviceConnectionError):
            self.request("PUT", routes.CONFIG, {"a": 2})
        self.assertEqual(self.request("PUT", routes.CONFIG, {"a": 3}), {"a": 3})

    def test_unreachable_device(self):
        with EspAdc(host="127.0.0.1", port=1, timeout=1) as device, self.assertRaisesRegex(
            DeviceConnectionError, "Не удалось обратиться к ESP32"
        ):
            device.get_status()
        for host in ("ftp://1.2.3.4", "http://1.2.3.4/api", "http://user:pass@1.2.3.4", "1.2.3.4:99999", "a b"):
            with self.subTest(host=host), self.assertRaises((DeviceConnectionError, ValueError)):
                EspAdc(host=host).get_status()

    def download(self, name):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "saved"
            progress = []
            try:
                self.device.download_file(name, lambda *args: progress.append(args), dest_path=target)
            finally:
                self.assertEqual([path.name for path in Path(directory).iterdir() if path != target], [])
            self.assertEqual(progress, sorted(progress))
            self.assertEqual(progress[-1], (len(KeepAliveHandler.content),) * 2)
            return target.read_bytes()

    def test_download_continues_from_the_break(self):
        self.server.faults = ["break", "drop", "busy", "break", ""]
        self.assertEqual(self.download("a.txt"), KeepAliveHandler.content)
        paths = [call[1].rpartition("/")[2] for call in self.server.calls]
        self.assertEqual(paths[0], "a.txt")
        self.assertRegex(paths[1], r"^a\.txt\?offset=\d+$")
        self.assertEqual(paths[1], paths[2])
        self.assertEqual(paths[2], paths[3])
        self.assertNotEqual(paths[3], paths[4])

    def test_download_gives_up_after_several_attempts(self):
        self.server.faults = ["break"] + ["drop"] * 10
        with self.assertRaises(DeviceConnectionError):
            self.download("a.txt")
        self.assertEqual(len(self.server.calls), 5)

    def test_download_from_old_firmware_is_not_continued(self):
        self.server.faults = ["break"]
        with self.assertRaisesRegex(DeviceApiError, "не полностью"):
            self.download("old.txt")
        self.assertEqual(len(self.server.calls), 1)

    def test_lost_end_of_a_complete_download_is_harmless(self):
        for name in ("a.txt", "old.txt"):
            with self.subTest(name=name):
                self.server.calls.clear()
                self.server.faults = ["end"]
                self.assertEqual(self.download(name), KeepAliveHandler.content)
                self.assertEqual(len(self.server.calls), 1)

    def test_download_longer_than_announced_is_rejected(self):
        self.server.faults = ["extra"]
        with self.assertRaisesRegex(DeviceApiError, "не совпадает"):
            self.download("a.txt")

    def test_download_does_not_occupy_the_connection_for_requests(self):
        def poll(downloaded, total):
            self.request("GET", routes.ADC)

        with tempfile.TemporaryDirectory() as directory:
            self.device.download_file("a.txt", poll, dest_path=Path(directory) / "saved")
        polls = {connection for method, path, connection in self.server.calls if path == routes.ADC}
        self.assertEqual(len(polls), 1)


if __name__ == "__main__":
    unittest.main()
