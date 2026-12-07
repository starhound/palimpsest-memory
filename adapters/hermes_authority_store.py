"""Compatibility alias for :mod:`integrations.hermes.authority_store`."""
import sys

from integrations.hermes import authority_store as _implementation

sys.modules[__name__] = _implementation