"""shared.log — structured logging for every agent/service.

Writes to logs/<name>.log AND a combined logs/platform.log, plus console.
Daily-rotating via size cap is handled by the platform's backup/rotate step.
"""
import logging
import os

from . import config

LOG_DIR = config.path("logs")


def get_logger(name):
    os.makedirs(LOG_DIR, exist_ok=True)
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    svc = logging.FileHandler(os.path.join(LOG_DIR, f"{name}.log"), encoding="utf-8")
    svc.setFormatter(fmt)
    combined = logging.FileHandler(os.path.join(LOG_DIR, "platform.log"), encoding="utf-8")
    combined.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(fmt)

    for h in (svc, combined, console):
        logger.addHandler(h)
    return logger
