"""Saving of downloaded recordings, common to HTTP and USB."""

import os
import tempfile
import time
from pathlib import Path

from api.exceptions import DeviceApiError, DeviceConnectionError


ATTEMPTS = 5  # Consecutive attempts without a single new byte.
PAUSE = 1.0


def _temporary(error):
    # After a reset the card may not be mounted yet, and a broken transfer keeps its slot for some seconds.
    return isinstance(error, DeviceConnectionError) or error.status in (409, 503)


def save_download(target, blocks, on_progress=None):
    """Save the (file size, data) pairs of `blocks(offset)`, continuing after a lost connection.

    The target is replaced only by a complete file.
    """
    destination = Path(target)
    temporary = None
    downloaded, total, failures = 0, None, 0
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=f".{destination.name}.", suffix=".part", delete=False
        ) as output:
            temporary = output.name
            while downloaded != total:
                try:
                    for size, data in blocks(downloaded):
                        if total is None:
                            total = size
                        if size < total:
                            raise DeviceApiError("Файл на SD-карте изменился во время скачивания")
                        # A file being recorded grows between attempts; save its initial size.
                        data = data[: total - downloaded]
                        if data:
                            output.write(data)
                            downloaded += len(data)
                            failures = 0
                            if callable(on_progress):
                                on_progress(downloaded, total)
                        if downloaded == total < size:
                            break
                    if downloaded != total:
                        raise DeviceApiError(f"Файл скачан не полностью: {downloaded}/{total} байт")
                except (DeviceConnectionError, DeviceApiError) as exc:
                    if downloaded == total and isinstance(exc, DeviceConnectionError):
                        break  # Only the end of the answer was lost.
                    failures += 1
                    if total is None or failures >= ATTEMPTS or not _temporary(exc):
                        raise
                    time.sleep(PAUSE * failures)
                    if callable(on_progress):
                        on_progress(downloaded, total)  # Lets the caller cancel a waiting download.
        os.replace(temporary, destination)
        temporary = None
        return True, f"File {destination.name} downloaded ({downloaded} bytes)"
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)
