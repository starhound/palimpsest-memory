"""Local key generation and checkpoint export; keys never enter the database."""

import argparse
import json
import os
from pathlib import Path

from .audit import _crypto, checkpoint
from .operator_mode import DEGRADED_READ_ONLY, default_path
from .operator_mode import read as read_mode
from .store import Store


def write_exclusive(path, content, mode):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def generate_keys(private_path, public_path):
    if Path(private_path).exists() or Path(public_path).exists():
        raise FileExistsError("refusing to replace an existing audit key")
    serialization, private_type, _ = _crypto()
    private = private_type.generate()
    write_exclusive(
        private_path,
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        0o600,
    )
    write_exclusive(
        public_path,
        private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ),
        0o644,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Manage externally retained audit checkpoints"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    keys = sub.add_parser("keygen")
    keys.add_argument("--private-key", type=Path, required=True)
    keys.add_argument("--public-key", type=Path, required=True)
    for name in ("checkpoint", "verify"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--db", type=Path, required=True)
        cmd.add_argument("--namespace", required=True)
        cmd.add_argument("--workspace", required=True)
        if name == "checkpoint":
            cmd.add_argument("--private-key", type=Path, required=True)
            cmd.add_argument("--output", type=Path, required=True)
        else:
            cmd.add_argument("--checkpoint", type=Path)
            cmd.add_argument("--public-key", type=Path)
    args = parser.parse_args(argv)
    if args.command == "keygen":
        generate_keys(args.private_key, args.public_key)
        print(
            "Audit keys created; keep the private key outside the database and repository."
        )
        return 0
    if not args.db.is_file():
        parser.error("database must already exist")
    configured_path = os.environ.get("PALIMPSEST_SERVICE_MODE_FILE")
    config = read_mode(configured_path or default_path(args.db))
    degraded = config["desired_mode"] == DEGRADED_READ_ONLY
    if args.command == "checkpoint":
        if degraded:
            parser.error(
                "checkpoint creation is unavailable in degraded read-only mode"
            )
    store = Store(
        args.db,
        namespace=args.namespace,
        workspace=args.workspace,
        read_only=degraded,
        initialize=False,
    )
    if args.command == "checkpoint":
        signed = checkpoint(store, args.private_key.read_bytes())
        write_exclusive(
            args.output, (json.dumps(signed, indent=2) + "\n").encode(), 0o600
        )
        print("Signed checkpoint written.")
        return 0
    if bool(args.checkpoint) != bool(args.public_key):
        parser.error("--checkpoint and --public-key must be supplied together")
    signed = json.loads(args.checkpoint.read_text()) if args.checkpoint else None
    public = args.public_key.read_bytes() if args.public_key else None
    result = store.audit_verify(checkpoint=signed, public_key=public)
    print(json.dumps(result, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
