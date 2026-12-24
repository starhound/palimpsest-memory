"""One sensitive-path policy for connectors, local Git sources, and code indexing.

The canonical rules live here so the parts of the engine that decide whether a
repository path may be read cannot drift apart. A path refused for code
indexing must also be refused by connector refreshes and local Git knowledge
readers; callers must never echo the excluded path itself, only a fixed reason.
"""

import re
from pathlib import PurePosixPath

# Canonical filename rule: any path component carrying a credential-like word.
SECRET_NAME = re.compile(
    r"(^|/)([^/]*(?:secret|credential|token|password|passwd|private[_-]?key)[^/]*)$",
    re.I,
)
# Key and certificate containers that are sensitive by extension alone.
SECRET_SUFFIXES = frozenset({".key", ".pem", ".p12", ".pfx"})
SECRET_BASENAMES = frozenset({
    ".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass", "kubeconfig", "id_rsa", "id_ed25519",
})
SECRET_PATH_ENDINGS = (".kube/config",)
# Credential-like words shared by the canonical rule and legacy fragment checks.
SECRET_WORDS = (
    "credential",
    "passwd",
    "password",
    "private_key",
    "secret",
    "token",
)
# Substring fragments historically refused by connectors and local Git readers.
# Kept as a superset of SECRET_WORDS so tightening policy never silently admits
# a path an older rule rejected.
SECRET_FRAGMENTS = (
    ".env",
    "id_ed25519",
    "id_rsa",
    *SECRET_WORDS,
)
ENVIRONMENT_FILE_PREFIX = ".env"


def _name(path):
    return path.rsplit("/", 1)[-1]


def has_sensitive_name(path):
    """True when a path component holds a credential-like word."""
    if not isinstance(path, str):
        return False
    lowered = path.casefold()
    return (bool(SECRET_NAME.search(path)) or _name(lowered) in SECRET_BASENAMES
            or any(('/' + lowered).endswith('/' + ending) for ending in SECRET_PATH_ENDINGS))


def has_sensitive_fragment(path):
    """True when a legacy substring fragment appears anywhere in the path."""
    if not isinstance(path, str):
        return False
    lowered = path.lower()
    return any(fragment in lowered for fragment in SECRET_FRAGMENTS)


def is_environment_file(path):
    """True when the basename is a dotenv-style file (``.env``, ``.env.local``)."""
    return isinstance(path, str) and _name(path).startswith(ENVIRONMENT_FILE_PREFIX)


def has_sensitive_extension(path):
    """True when the basename uses a key or certificate container suffix."""
    if not isinstance(path, str) or not path:
        return False
    return PurePosixPath(path).suffix.lower() in SECRET_SUFFIXES


def exclusion_reason(path):
    """Return the canonical sensitive-path category, or ``None`` when admitted.

    Order matches the code-index receipt: name pattern, environment file, then
    extension category.
    """
    if has_sensitive_name(path):
        return "secret_path"
    if is_environment_file(path):
        return "environment_file"
    if has_sensitive_extension(path):
        return "sensitive_extension"
    return None


def is_sensitive_path(path):
    """Union policy: canonical rules plus legacy fragments.

    Used by connectors and the local Git reader, which must refuse at least
    everything the code index refuses.
    """
    return (
        exclusion_reason(path) is not None
        or has_sensitive_fragment(path)
    )