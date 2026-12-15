"""The container healthcheck: is the transcriber's main loop still touching its health file?"""
import os
import time

HEALTH_MAX_AGE = 120   # seconds without a heartbeat before --healthcheck fails (one call takes far less)


def healthcheck(path):
    """Exit status for Docker's HEALTHCHECK: 0 if the main loop touched `path` recently."""
    try:
        age = time.time() - os.stat(path).st_mtime
    except (OSError, TypeError):
        return 1
    return 0 if age < HEALTH_MAX_AGE else 1
