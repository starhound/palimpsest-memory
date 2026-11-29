"""Compatibility import for the OpenClaw integration's host installer."""
import sys

from integrations.openclaw import setup as _implementation

sys.modules[__name__] = _implementation
