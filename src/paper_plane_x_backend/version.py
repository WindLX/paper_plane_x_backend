"""Shared application version helpers."""

from __future__ import annotations

from functools import lru_cache
from importlib.metadata import version


@lru_cache(maxsize=1)
def get_app_version() -> str:
    """Read the installed version, synchronized from the workspace VERSION at release."""
    return version("paper-plane-x-backend")
