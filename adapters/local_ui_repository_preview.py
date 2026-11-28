"""Compatibility import for the shared bounded repository observation helpers."""

# subprocess remains visible for existing fault-injection callers.
import subprocess as subprocess

from palimpsest.repository_observation import (
    directory_identity as directory_identity,
)
from palimpsest.repository_observation import (
    repository_head as repository_head,
)
