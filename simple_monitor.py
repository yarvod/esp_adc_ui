import argparse
import sys
from datetime import datetime, timezone

from cli import ERRORS, add_connection_arguments, connect, read_samples


def main(argv=None):
    parser = argparse.ArgumentParser(description="Monitor ESP32 over Wi-Fi or USB")
    add_connection_arguments(parser)
    parser.add_argument("--rps", type=float, default=5)
    args = parser.parse_args(argv)
    if args.rps <= 0:
        parser.error("--rps must be positive")
    try:
        with connect(args) as device:
            device.get_status()
            for timestamp_ms, values in read_samples(device, args.rps):
                local = datetime.fromtimestamp(timestamp_ms / 1000, timezone.utc).astimezone()
                print(
                    f"{local.isoformat(timespec='milliseconds')}: "
                    + "; ".join(f"ADC{i}: {value:.1f} mV" for i, value in enumerate(values))
                )
        return 0
    except KeyboardInterrupt:
        return 0
    except ERRORS as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
