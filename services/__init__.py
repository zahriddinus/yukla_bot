"""
services/__init__.py — service layer package.

Re-exports the main service classes so handlers can do:

    from services import Downloader, Recognizer
"""

from services.downloader import Downloader, detect_platform
from services.recognizer import Recognizer

__all__ = ["Downloader", "Recognizer", "detect_platform"]
