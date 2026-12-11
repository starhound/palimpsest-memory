"""Palimpsest configuration adapter for OpenCode."""

from .config import (
    CLIENT, PARENT, config_path, current, diagnose, install, repair, uninstall,
)

__all__ = [
    'CLIENT', 'PARENT', 'config_path', 'current', 'diagnose', 'install', 'repair',
    'uninstall']