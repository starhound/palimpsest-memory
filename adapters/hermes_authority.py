"""Compatibility alias for :mod:`integrations.hermes.authority`.

The deployed plugin still installs this module as ``__init__.py`` beside
``hermes_authority_store.py`` and ``authority_client.py``; source imports of this
historical name resolve to the single implementation module so monkeypatching it
reaches the provider Hermes runs.
"""
import sys

from integrations.hermes import authority as _implementation

sys.modules[__name__] = _implementation