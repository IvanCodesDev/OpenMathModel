"""Retry short Windows file-sharing conflicts during atomic publication."""

import errno
import os
import time


def retry_shared_file(operation):
    for delay in (0.01, 0.03, 0.09, 0.27, 0.6):
        try:
            return operation()
        except PermissionError as exc:
            # CPython's CRT can return EACCES without preserving winerror.
            if os.name != "nt" or (
                getattr(exc, "winerror", None) not in (5, 32, 33) and exc.errno != errno.EACCES
            ):
                raise
            time.sleep(delay)
    return operation()
