"""Portable, read-only cognition diagnostics for an explicitly selected Hermes profile.

This command never registers tools with Hermes and never downloads model weights.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path


def profile_home(value: str | None) -> Path:
    configured = value or os.environ.get("HERMES_HOME")
    if not configured:
        raise ValueError("select a Hermes profile with --hermes-home or HERMES_HOME")
    path = Path(configured).expanduser()
    if not path.is_absolute():
        raise ValueError("Hermes profile path must be absolute")
    if path.is_symlink() or not path.is_dir():
        raise ValueError("selected Hermes profile must be an existing non-symlink directory")
    return path.resolve(strict=True)


def diagnose(home: Path) -> dict[str, object]:
    """Report selected profile and offline verified encoder readiness."""
    settings = home / "config.yaml"
    plugin = home / "plugins" / "palimpsest"
    result: dict[str, object] = {
        "profile": str(home),
        "config_present": settings.is_file() and not settings.is_symlink(),
        "plugin_present": plugin.is_dir() and not plugin.is_symlink(),
        "weights_downloaded": False,
        "encoder_runtime_installed": False,
        "encoder_implementation": None,
        "encoder_model_state": "not_checked",
        "encoder_ready": False,
    }
    if os.environ.get("PALIMPSEST_COGNITION", "1").strip().lower() in {"0", "false", "no", "off"}:
        result["cognition_enabled"] = False
        result["ok"] = False
        return result
    result["cognition_enabled"] = True
    try:
        from palimpsest.domains.cognition import cog_token
        result["encoder_implementation"] = cog_token.OnnxMiniLMEncoder.name
        runtime = cog_token.runtime_state()
        model = cog_token.model_state()
        result["encoder_runtime_installed"] = runtime.get("state") == "ready"
        result["encoder_model_state"] = model.get("state")
        result["encoder_ready"] = result["encoder_runtime_installed"] and model.get("state") == "verified" and result["config_present"]
    except (ImportError, AttributeError, OSError, ValueError, RuntimeError):
        result["encoder_ready"] = False
    result['authority_bound'] = False
    try:
        from palimpsest.authority_client import AuthorityClient
        path = plugin / 'authority.json'
        if (path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 16384
                or path.stat().st_mode & 0o022):
            raise PermissionError
        saved = json.loads(path.read_bytes())
        if isinstance(saved, dict) and saved.get('hermes_home') == str(home):
            reader = home / saved['read_token_file']
            if (reader.parent == home and reader.resolve(strict=True) == reader and reader.is_file()
                    and reader.stat().st_uid == os.getuid() and not reader.stat().st_mode & 0o077
                    and 0 < reader.stat().st_size <= 4096):
                AuthorityClient(saved['endpoint'], saved['namespace'], saved['workspace'], 'x' * 32)
                result['authority_bound'] = True
    except (ImportError, OSError, ValueError, RuntimeError, TypeError, KeyError):
        pass
    result['ok'] = bool(result['plugin_present'] and result['authority_bound'] and result['encoder_ready'])
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pal-cog", description=__doc__)
    parser.add_argument("doctor", nargs="?", choices=("doctor",), default="doctor")
    parser.add_argument("--hermes-home", help="explicit active Hermes profile directory")
    args = parser.parse_args(argv)
    try:
        report = diagnose(profile_home(args.hermes_home))
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
