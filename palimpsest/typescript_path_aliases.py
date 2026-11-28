"""Confined, versioned TypeScript path-alias evidence; never executes project code."""

import hashlib
import json
from pathlib import PurePosixPath

RESOLVER_VERSION = "typescript-path-aliases-v1"
MAX_CONFIGS = 16
MAX_CONFIG_BYTES = 256_000
MAX_TOTAL_CONFIG_BYTES = 1_048_576
MAX_EXTENDS_DEPTH = 8
MAX_PATH_KEYS = 128
MAX_TARGETS_PER_KEY = 16
MAX_RULE_TEXT = 512
_SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")
_CONFIG_STATUSES = {
    "read", "unavailable", "size_limited", "unsupported_json", "unsupported_shape",
    "unsupported_extends", "extends_escape", "extends_unavailable", "base_url_unsupported",
}


def valid_receipt(value):
    if (not isinstance(value, dict) or value.get("version") != RESOLVER_VERSION
            or value.get("resolver_version") != RESOLVER_VERSION
            or value.get("status") not in {"complete", "partial", "not_configured"}):
        return False
    fingerprint = value.get("fingerprint")
    if (not isinstance(fingerprint, str) or len(fingerprint) != 64
            or any(char not in "0123456789abcdef" for char in fingerprint)):
        return False
    configs = value.get("configs")
    if not isinstance(configs, list) or len(configs) > MAX_CONFIGS:
        return False
    for item in configs:
        if (not isinstance(item, dict) or not isinstance(item.get("path"), str)
                or not item["path"] or PurePosixPath(item["path"]).is_absolute()
                or ".." in PurePosixPath(item["path"]).parts
                or not isinstance(item.get("content_hash"), str)
                or len(item["content_hash"]) != 64
                or any(char not in "0123456789abcdef" for char in item["content_hash"])
                or item.get("status") not in _CONFIG_STATUSES):
            return False
    errors = value.get("errors")
    return isinstance(errors, list) and len(errors) <= 16 and all(
        isinstance(error, str) and len(error) <= 64 for error in errors
    )


def _normalize_relative(base, value):
    if (not isinstance(value, str) or not value or len(value) > MAX_RULE_TEXT
            or value.startswith("/") or "\\" in value or "\x00" in value
            or ":" in value):
        return None
    parts = []
    for part in (*PurePosixPath(base).parts, *PurePosixPath(value).parts):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


def _config_path(source_path, extends):
    if not isinstance(extends, str) or not extends.startswith(("./", "../")):
        return None, "unsupported_extends"
    candidate = _normalize_relative(str(PurePosixPath(source_path).parent), extends)
    if candidate is None:
        return None, "extends_escape"
    if not PurePosixPath(candidate).suffix:
        candidate += ".json"
    return candidate, None


class Resolver:
    def __init__(self, *, root, configs, read_source, check=None):
        self.root = root
        self.config_files = {row["path"]: row for row in configs}
        self.read_source = read_source
        self.check = check or (lambda: None)
        self.bytes_read = 0
        self.active = set()
        self.loaded = {}
        self.extended_config_paths = set()
        self.receipt_configs = []
        self.errors = set()
        self.effective = {}
        self._initialize()

    def _load(self, path, depth=0):
        if path in self.loaded:
            return self.loaded[path]
        if depth >= MAX_EXTENDS_DEPTH or path in self.active:
            self.errors.add("extends_cycle_or_depth")
            self.loaded[path] = None
            return None
        row = self.config_files.get(path)
        if row is None:
            self.errors.add("extends_not_indexed")
            self.loaded[path] = None
            return None
        self.check()
        data = self.read_source(path, max_bytes=MAX_CONFIG_BYTES)
        self.check()
        if data is None or hashlib.sha256(data).hexdigest() != row["hash"]:
            self.errors.add("config_unavailable_or_changed")
            self.receipt_configs.append({"path": path, "content_hash": row["hash"], "status": "unavailable"})
            self.loaded[path] = None
            return None
        self.bytes_read += len(data)
        if len(data) > MAX_CONFIG_BYTES or self.bytes_read > MAX_TOTAL_CONFIG_BYTES:
            self.errors.add("config_byte_limit")
            self.receipt_configs.append({"path": path, "content_hash": row["hash"], "status": "size_limited"})
            self.loaded[path] = None
            return None
        try:
            config = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            self.errors.add("config_json_unsupported")
            self.receipt_configs.append({"path": path, "content_hash": row["hash"], "status": "unsupported_json"})
            self.loaded[path] = None
            return None
        if not isinstance(config, dict):
            self.errors.add("config_shape_unsupported")
            self.receipt_configs.append({"path": path, "content_hash": row["hash"], "status": "unsupported_shape"})
            self.loaded[path] = None
            return None
        self.active.add(path)
        inherited = {}
        extends = config.get("extends")
        if extends is not None:
            parent, error = _config_path(path, extends)
            if error:
                self.errors.add(error)
                self.active.remove(path)
                self.receipt_configs.append({"path": path, "content_hash": row["hash"], "status": error})
                self.loaded[path] = None
                return None
            parent_rules = self._load(parent, depth + 1)
            if parent_rules is None:
                self.active.remove(path)
                self.receipt_configs.append({"path": path, "content_hash": row["hash"], "status": "extends_unavailable"})
                self.loaded[path] = None
                return None
            self.extended_config_paths.add(parent)
            inherited.update(parent_rules)

        options = config.get("compilerOptions", {})
        if not isinstance(options, dict):
            self.errors.add("compiler_options_unsupported")
            options = {}
        base_url = options.get("baseUrl", ".")
        config_dir = str(PurePosixPath(path).parent)
        base_dir = _normalize_relative(config_dir, base_url)
        if base_dir is None:
            self.errors.add("base_url_escape_or_unsupported")
            self.active.remove(path)
            self.receipt_configs.append({"path": path, "content_hash": row["hash"], "status": "base_url_unsupported"})
            self.loaded[path] = None
            return None
        paths = options.get("paths", {})
        if paths is not None and not isinstance(paths, dict):
            self.errors.add("paths_unsupported")
            paths = {}
        if isinstance(paths, dict) and len(paths) > MAX_PATH_KEYS:
            self.errors.add("path_rule_limit")
            paths = {}
        for pattern, targets in paths.items() if isinstance(paths, dict) else ():
            if (not isinstance(pattern, str) or len(pattern) > MAX_RULE_TEXT
                    or pattern.count("*") > 1 or not isinstance(targets, list)
                    or not 1 <= len(targets) <= MAX_TARGETS_PER_KEY
                    or any(not isinstance(target, str) or len(target) > MAX_RULE_TEXT
                           for target in targets)):
                self.errors.add("path_rule_unsupported")
                continue
            inherited[pattern] = {
                "base_dir": base_dir,
                "targets": list(targets),
                "config_path": path,
                "config_hash": row["hash"],
            }
        self.active.remove(path)
        self.receipt_configs.append({"path": path, "content_hash": row["hash"], "status": "read"})
        self.loaded[path] = inherited
        return inherited

    def _initialize(self):
        configs = sorted(self.config_files)
        if len(configs) > MAX_CONFIGS:
            self.errors.add("config_count_limit")
            configs = configs[:MAX_CONFIGS]
        for path in configs:
            rules = self._load(path)
            if rules is not None:
                self.effective[path] = rules
        self.receipt_configs.sort(key=lambda item: item["path"])
        body = {
            "resolver_version": RESOLVER_VERSION,
            "configs": self.receipt_configs,
            "errors": sorted(self.errors),
        }
        self.receipt = {
            "version": RESOLVER_VERSION,
            "status": "partial" if self.errors else "complete" if configs else "not_configured",
            "resolver_version": RESOLVER_VERSION,
            "configs": self.receipt_configs,
            "errors": sorted(self.errors),
            "fingerprint": hashlib.sha256(
                json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
        }

    @staticmethod
    def _matches(pattern, specifier):
        if "*" not in pattern:
            return "" if pattern == specifier else None
        prefix, suffix = pattern.split("*", 1)
        if (not specifier.startswith(prefix) or not specifier.endswith(suffix)
                or len(specifier) < len(prefix) + len(suffix)):
            return None
        return specifier[len(prefix):len(specifier) - len(suffix) if suffix else None]

    def resolve(self, source_path, specifier, module_paths):
        parent = str(PurePosixPath(source_path).parent)
        candidates = [path for path in self.effective
                      if path not in self.extended_config_paths
                      if parent == str(PurePosixPath(path).parent)
                      or parent.startswith(str(PurePosixPath(path).parent).rstrip(".") + "/")
                      or str(PurePosixPath(path).parent) == "."]
        if not candidates:
            return {"status": "config_unavailable" if self.config_files else "no_config"}
        max_depth = max(len(PurePosixPath(path).parent.parts) for path in candidates)
        nearest = [path for path in candidates
                   if len(PurePosixPath(path).parent.parts) == max_depth]
        if len(nearest) != 1:
            return {"status": "ambiguous_config"}
        config_path = nearest[0]
        rules = self.effective[config_path]
        matched = [(pattern, self._matches(pattern, specifier), rule)
                   for pattern, rule in rules.items()]
        matched = [(pattern, suffix, rule) for pattern, suffix, rule in matched if suffix is not None]
        exact = [item for item in matched if "*" not in item[0]]
        if exact:
            matched = exact
        if len(matched) != 1:
            return {"status": "no_match" if not matched else "ambiguous_mapping"}
        _, suffix, rule = matched[0]
        targets = set()
        for target in rule["targets"]:
            expanded = target.replace("*", suffix)
            candidate = _normalize_relative(rule["base_dir"], expanded)
            if candidate is None:
                return {"status": "target_escape", "config_path": rule["config_path"],
                        "config_hash": rule["config_hash"]}
            target_path = PurePosixPath(candidate)
            if target_path.suffix:
                targets.add(candidate)
            else:
                targets.update(candidate + suffix for suffix in _SOURCE_SUFFIXES)
                targets.update(candidate + "/index" + suffix for suffix in _SOURCE_SUFFIXES)
        resolved = sorted(targets & module_paths)
        status = "resolved" if len(resolved) == 1 else "ambiguous_target" if len(resolved) > 1 else "not_indexed"
        return {"status": status, "path": resolved[0] if len(resolved) == 1 else None,
                "config_path": rule["config_path"], "config_hash": rule["config_hash"]}
