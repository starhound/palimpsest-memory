"""Compatibility import for the Hermes integration's host installer."""
import sys

from integrations.hermes import setup as _implementation

sys.modules[__name__] = _implementation