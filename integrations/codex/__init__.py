"""Palimpsest configuration adapter for Codex."""

from .config import (
    CLIENT, PARENT, config_path, current, diagnose, install, repair, uninstall,
)

__all__ = [
    'CLIENT', 'PARENT', 'config_path', 'current', 'diagnose', 'install', 'repair',
    'uninstall']