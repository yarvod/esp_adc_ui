import argparse
import sys

from cli import ERRORS, add_connection_arguments, connect


def main(argv=None):
    parser = argparse.ArgumentParser(description="Download a recording from the ESP SD card")
    add_connection_arguments(parser)
    parser.add_argument("filename")
    parser.add_argument("output", nargs="?", help="Local file; the same name by default")
    args = parser.parse_args(argv)
    try:
        with connect(args) as device:
            print(device.download_file(args.filename, dest_path=args.output)[1])
        return 0
    except KeyboardInterrupt:
        return 130
    except ERRORS as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
