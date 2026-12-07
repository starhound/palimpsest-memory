"""Palimpsest's Hermes host integration.

:mod:`authority` is the memory provider Hermes loads as
``$HERMES_HOME/plugins/palimpsest/__init__.py`` and :mod:`authority_store` is its
built-in ``memory`` tool store (deployed beside it as ``hermes_authority_store.py``).
:mod:`setup` installs that plugin into a selected profile and :mod:`patch` prepares a
pinned Hermes source checkout; :mod:`data` carries the bundled compatibility patch.

Nothing here imports the Hermes host or this package's modules eagerly, so installing
the Palimpsest package works without Hermes present. The historical top-level names
(``adapters.hermes_authority``, ``adapters.hermes_authority_store``,
``palimpsest.hermes_setup`` and ``palimpsest.hermes_patch``) remain true aliases.
"""
from __future__ import annotations

__all__: list[str] = []