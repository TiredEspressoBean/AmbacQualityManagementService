"""Logging filters for settings.LOGGING."""
import logging


class MaxLevelFilter(logging.Filter):
    """Pass records at or below `level` (a level name), so a stdout handler can carry
    INFO/WARNING while a separate stderr handler carries ERROR and above."""

    def __init__(self, level: str = "WARNING"):
        super().__init__()
        self.max_level = logging.getLevelName(level)

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno <= self.max_level
