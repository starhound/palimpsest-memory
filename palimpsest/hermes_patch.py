"""Compatibility import for the Hermes integration's source preparer."""
import sys

from integrations.hermes import patch as _implementation

sys.modules[__name__] = _implementation