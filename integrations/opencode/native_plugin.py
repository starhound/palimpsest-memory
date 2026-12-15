"""Install/remove the native OpenCode plugin entry byte-for-byte.

The existing ``integrations.opencode.config`` adapter manages the explicit
``mcp`` server map. This module is the separate, experimental native plugin
config surface: it adds one ``plugins`` array entry (referencing a local
plugin package) and removes exactly the bytes it inserted. It never stores
credentials in configuration; only environment variable names are recorded.
"""
import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path

from palimpsest import client_setup_common as common

PLUGIN_DIR = Path(__file__).resolve().parent / "plugin"
MANAGED_FIELD = "_palimpsest"


def _mask_comments(text):
    """Mask JSONC comments only, preserving commas and character offsets."""
    chars = list(text)
    i = 0
    quoted = False
    while i < len(text):
        if quoted:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == '"':
                quoted = False
        elif text[i] == '"':
            quoted = True
        elif text[i:i + 2] in ("//", "/*"):
            end = text.find("\n", i) if text[i:i + 2] == "//" else text.find("*/", i + 2)
            if end < 0:
                end = len(text) if text[i:i + 2] == "//" else -1
            if end < 0:
                raise ValueError("unterminated config comment")
            if text[i:i + 2] == "/*":
                end += 2
            for j in range(i, end):
                if chars[j] not in "\r\n":
                    chars[j] = " "
            i = end
            continue
        i += 1
    if quoted:
        raise ValueError("unterminated config string")
    return "".join(chars)


def _atomic_bytes(path, data):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("refuse symlink configuration")
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, name = tempfile.mkstemp(prefix=".palimpsest-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _entry_options(*, project_directory, endpoint_env, read_token_env, write_token_env,
                   namespace, workspace, recall_query, recall_limit, opt_in,
                   state_directory, capture_category):
    if not isinstance(project_directory, str) or not os.path.isabs(project_directory):
        raise ValueError("project_directory must be an absolute path")
    for label, value in (("endpoint_env", endpoint_env), ("read_token_env", read_token_env),
                         ("write_token_env", write_token_env)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"{label} must name an environment variable")
        if any(ch in value for ch in " \t\r\n"):
            raise ValueError(f"{label} must be an environment variable name")
    if not isinstance(namespace, str) or not namespace:
        raise ValueError("namespace is required")
    if not isinstance(workspace, str) or not workspace:
        raise ValueError("workspace is required")
    options = {
        "optIn": bool(opt_in),
        "projectDirectory": project_directory,
        "endpointEnv": endpoint_env,
        "readTokenEnv": read_token_env,
        "writeTokenEnv": write_token_env,
        "namespace": namespace,
        "workspace": workspace,
    }
    if recall_query is not None:
        if not isinstance(recall_query, str) or not recall_query:
            raise ValueError("recall_query must be nonempty")
        options["recallQuery"] = recall_query
    if recall_limit is not None:
        if not isinstance(recall_limit, int) or not 1 <= recall_limit <= 20:
            raise ValueError("recall_limit must be between 1 and 20")
        options["recallLimit"] = recall_limit
    if state_directory is not None:
        if not isinstance(state_directory, str) or not os.path.isabs(state_directory):
            raise ValueError("state_directory must be an absolute path")
        options["stateDirectory"] = state_directory
    if capture_category is not None:
        if not isinstance(capture_category, str) or not capture_category:
            raise ValueError("capture_category must be nonempty")
        options["captureCategory"] = capture_category
    return options


def install_native_plugin(path=None, *, project_directory, endpoint_env="PALIMPSEST_ENDPOINT",
                         read_token_env="PALIMPSEST_READ_TOKEN",
                         write_token_env="PALIMPSEST_WRITE_TOKEN",
                         namespace, workspace, recall_query=None, recall_limit=5,
                         opt_in=True, state_directory=None, capture_category="general",
                         plugin_dir=None):
    """Insert one owned plugin entry and return an exact-byte removal receipt."""
    from .config import config_path as default_config_path

    path = Path(path or default_config_path())
    if not path.exists():
        raise ValueError("configuration file does not exist")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("configuration is not UTF-8") from exc
    data, masked = common.objects(text)
    install_id = uuid.uuid4().hex
    package = str((Path(plugin_dir) if plugin_dir else PLUGIN_DIR).resolve())
    if not os.path.isdir(package):
        raise ValueError("plugin package directory does not exist")
    options = _entry_options(
        project_directory=project_directory, endpoint_env=endpoint_env,
        read_token_env=read_token_env, write_token_env=write_token_env,
        namespace=namespace, workspace=workspace, recall_query=recall_query,
        recall_limit=recall_limit, opt_in=opt_in, state_directory=state_directory,
        capture_category=capture_category,
    )
    options[MANAGED_FIELD] = {"managedBy": "palimpsest", "schema": 1, "installId": install_id}
    entry = {"package": package, "options": options}
    entry_text = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))

    if "plugins" in data:
        existing = data["plugins"]
        if not isinstance(existing, list):
            raise ValueError("plugins must be an array")
        for item in existing:
            if isinstance(item, dict) and (item.get("package") == package
                                           or (isinstance(item.get("options"), dict)
                                               and MANAGED_FIELD in item["options"])):
                raise ValueError("refuse duplicate or unowned plugin entry")
        outer, _ = common.spans(masked)
        if "plugins" not in outer:
            raise ValueError("could not locate plugins array")
        begin, end = outer["plugins"]
        close_pos = end - 1
        if masked[close_pos] != "]":
            raise ValueError("invalid plugins array")
        inner_masked = _mask_comments(text[begin + 1:close_pos])
        if existing:
            # Detect a JSONC trailing comma already present before the closing
            # bracket; never introduce a doubled comma.
            trailing_comma = inner_masked.rstrip().endswith(",")
            owned_block = ("\n" + entry_text + "\n") if trailing_comma else (",\n" + entry_text + "\n")
        else:
            if inner_masked.strip():
                raise ValueError("ambiguous non-empty plugins array shape")
            if "," in inner_masked:
                raise ValueError("refuse ambiguous trailing comma in empty plugins array")
            owned_block = "\n" + entry_text + "\n"
        updated = text[:close_pos] + owned_block + text[close_pos:]
    else:
        _, closing = common.spans(masked)
        if data:
            stripped_before = _mask_comments(text[:closing]).rstrip()
            separator = "\n" if stripped_before.endswith(",") else ",\n"
            owned_block = separator + '"plugins": [\n' + entry_text + "\n]\n"
        else:
            owned_block = '\n"plugins": [\n' + entry_text + "\n]\n"
        updated = text[:closing] + owned_block + text[closing:]

    # Validate the edited document before touching the file. The parser must
    # still see exactly one new managed entry and no duplicate keys.
    common.objects(updated)
    updated_bytes = updated.encode("utf-8")
    _atomic_bytes(path, updated_bytes)
    receipt = {
        "version": 1,
        "client": "opencode",
        "surface": "native-plugin",
        "installId": install_id,
        "package": package,
        "ownedBlock": owned_block,
        "ownedBlockSha256": hashlib.sha256(owned_block.encode("utf-8")).hexdigest(),
    }
    return receipt


def uninstall_native_plugin(path, receipt):
    """Remove exactly the owned bytes, preserving unrelated later edits.

    Refuses (returns False without mutating) if the exact owned block is absent,
    duplicated, or altered. Never restores an old copy of the whole file.
    """
    if not isinstance(receipt, dict) or receipt.get("surface") != "native-plugin":
        return False
    block = receipt.get("ownedBlock")
    if not isinstance(block, str) or not block:
        return False
    path = Path(path)
    if not path.exists():
        return False
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if text.count(block) != 1:
        return False
    position = text.find(block)
    before = text[:position]
    after = text[position + len(block):]
    # Repair a leading separator if a later unrelated edit appended another
    # element after ours in an originally-empty array.
    stripped_after = after.lstrip()
    if stripped_after.startswith(",") and before.rstrip()[-1:] in "[{":
        comma_index = after.index(",", len(after) - len(stripped_after))
        after = after[:comma_index] + after[comma_index + 1:]
    updated = before + after
    try:
        common.objects(updated)
    except Exception:
        return False
    _atomic_bytes(path, updated.encode("utf-8"))
    return True
