"""ESP ADC CLI over Wi-Fi or USB: live readings and text-file recording on the device SD card."""

import argparse
import math
import sys
import time

from api import EspAdc
from api.constants import HTTP, SERIAL
from api.exceptions import DeviceApiError, DeviceConnectionError


RECONNECT_DELAYS = (0.5, 5)
ERRORS = (DeviceApiError, DeviceConnectionError, OSError, ValueError)


def add_connection_arguments(parser):
    address = parser.add_mutually_exclusive_group()
    address.add_argument("--host", default="192.168.4.1")
    address.add_argument("--serial", metavar="PORT", default="", help="USB serial port instead of --host, e.g. COM3")
    parser.add_argument("--port", type=int, default=80, help="HTTP port")


def connect(args):
    return EspAdc(host=args.host, port=args.port, adapter=SERIAL if args.serial else HTTP, serial_port=args.serial)


def read_samples(device, rps, duration=math.inf):
    """Yield readings; after a lost connection keep trying with growing pauses."""
    deadline = time.monotonic() + duration
    first_delay, last_delay = RECONNECT_DELAYS
    delay, connected = first_delay, True
    while time.monotonic() < deadline:
        sample = None
        try:
            sample = device.read_sample()
        except DeviceConnectionError as error:
            if connected:
                print(f"Связь потеряна, переподключение: {error}", file=sys.stderr, flush=True)
            connected = False
            time.sleep(max(0, min(delay, deadline - time.monotonic())))
            delay = min(delay * 2, last_delay)
            continue
        except DeviceApiError as error:
            if error.status != 503:  # The sensor, the clock or the server is not ready yet.
                raise
        if not connected:
            print("Связь восстановлена", file=sys.stderr, flush=True)
            delay, connected = first_delay, True
        if sample is not None:
            yield sample
        time.sleep(1 / rps)


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    add_connection_arguments(parser)
    commands = parser.add_subparsers(dest="command", required=True)
    monitor = commands.add_parser("monitor", help="Print live readings without saving locally")
    monitor.add_argument("--duration", type=float, default=60)
    monitor.add_argument("--rps", type=float, default=5)
    start = commands.add_parser("start", help="Start recording a text file on the ESP SD card")
    start.add_argument("--filename", default="", help="Optional SD filename; empty means automatic naming")
    commands.add_parser("stop", help="Stop recording on the ESP SD card")
    commands.add_parser("status", help="Show SD recording status")
    commands.add_parser("files", help="List files on the ESP SD card")
    return parser


def main(argv=None):
    parser = make_parser()
    args = parser.parse_args(argv)
    if args.command == "monitor" and not (args.duration > 0 and 0 < args.rps <= 100):
        parser.error("duration must be positive and rps must be in (0, 100]")
    try:
        with connect(args) as device:
            if args.command == "start":
                print(device.start_record(args.filename))
            elif args.command == "stop":
                print(device.stop_record())
            elif args.command == "status":
                print(device.check_recording_status())
            elif args.command == "files":
                for item in device.get_files():
                    print(f"{item['name']}  {item['size']} bytes")
            else:
                device.get_status()  # A wrong address is an error, not a lost connection.
                print("timestamp_ms  AI1_mV  AI2_mV  AI3_mV")
                for timestamp, values in read_samples(device, args.rps, args.duration):
                    print(f"{timestamp}  " + "  ".join(f"{value:.6f}" for value in values))
        return 0
    except KeyboardInterrupt:
        return 0
    except ERRORS as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
