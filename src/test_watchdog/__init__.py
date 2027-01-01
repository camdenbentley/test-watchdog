"""Offline detection of weakened tests and disabled test automation."""

from .analyze import Options, analyze
from .model import FileChange, Finding, Report, WatchdogError, numbered
from .parse import parse_diff

__version__ = "0.2.0"
__all__ = [
    "Options", "analyze", "FileChange", "Finding", "Report",
    "WatchdogError", "numbered", "parse_diff",
]
