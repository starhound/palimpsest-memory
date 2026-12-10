"""Palimpsest configuration adapter for Claude Code."""

from .config import (
    CLIENT, PARENT, config_path, current, diagnose, install, repair, uninstall,
)

__all__ = [
    'CLIENT', 'PARENT', 'config_path', 'current', 'diagnose', 'install', 'repair',
    'uninstall']