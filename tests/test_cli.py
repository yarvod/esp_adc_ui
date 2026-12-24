import contextlib
import io
import unittest
from unittest.mock import MagicMock, patch

import cli
import download
import simple_monitor
from api.exceptions import DeviceApiError, DeviceConnectionError


SAMPLE = (1700000000000, (1, 2, 3))


class CliTests(unittest.TestCase):
    def run_main(self, arguments, device, main=cli.main):
        """Return the exit code, stdout, stderr and the options of EspAdc."""
        with patch("cli.EspAdc") as factory, patch("cli.RECONNECT_DELAYS", (0.001, 0.004)), contextlib.redirect_stdout(
            io.StringIO()
        ) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
            factory.return_value.__enter__.return_value = device
            factory.return_value.__exit__.return_value = False
            code = main(arguments)
        return code, output.getvalue(), errors.getvalue(), factory.call_args.kwargs

    def test_start_records_on_device_without_local_output(self):
        device = MagicMock()
        device.start_record.return_value = "Recording started in measurements.txt"
        code, output, _, options = self.run_main(["start", "--filename", "measurements.txt"], device)
        self.assertEqual(code, 0)
        device.start_record.assert_called_once_with("measurements.txt")
        self.assertIn("measurements.txt", output)
        self.assertEqual((options["adapter"], options["host"], options["port"]), ("HTTP", "192.168.4.1", 80))

    def test_serial_port_replaces_the_address(self):
        _, _, _, options = self.run_main(["--serial", "COM7", "status"], MagicMock())
        self.assertEqual((options["adapter"], options["serial_port"]), ("USB", "COM7"))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["--serial", "COM7", "--host", "10.0.0.1", "status"])

    def test_monitor_prints_readings_without_writing_files(self):
        device = MagicMock()
        device.read_sample.return_value = SAMPLE
        with patch("builtins.open", side_effect=AssertionError("local storage used")):
            code, output, errors, _ = self.run_main(["monitor", "--duration", "0.05", "--rps", "100"], device)
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("1700000000000", output)

    def test_monitors_survive_lost_connections_and_report_each_change_once(self):
        lost = DeviceConnectionError("cable")
        busy = DeviceApiError("not ready", 503, "not_ready")
        for main, arguments in (
            (cli.main, ["monitor", "--rps", "100"]),
            (simple_monitor.main, ["--serial", "COM7", "--rps", "100"]),
        ):
            with self.subTest(main=main.__module__):
                device = MagicMock()
                answers = [SAMPLE, lost, lost, lost, SAMPLE, busy, SAMPLE, lost, busy, KeyboardInterrupt]
                device.read_sample.side_effect = answers
                code, output, errors, _ = self.run_main(arguments, device, main)
                self.assertEqual(code, 0)
                self.assertEqual(
                    errors.splitlines(), ["Связь потеряна, переподключение: cable", "Связь восстановлена"] * 2
                )
                self.assertEqual(sum("1" in line and "timestamp" not in line for line in output.splitlines()), 3)

    def test_errors_are_short_and_give_an_exit_code(self):
        for error in (DeviceConnectionError("нет связи"), DeviceApiError("нет карты", 503, "not_ready")):
            device = MagicMock()
            for method in (device.get_status, device.stop_record, device.download_file):
                method.side_effect = error
            for main, arguments in (
                (cli.main, ["stop"]),
                (cli.main, ["monitor"]),
                (simple_monitor.main, []),
                (download.main, ["a.txt"]),
            ):
                with self.subTest(main=main.__module__, arguments=arguments, error=error):
                    code, _, errors, _ = self.run_main(arguments, device, main)
                    self.assertEqual((code, errors), (1, f"{error}\n"))


if __name__ == "__main__":
    unittest.main()
