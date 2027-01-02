#!/usr/bin/env python3
"""Build and smoke-test the Python release from the committed source tree."""

from __future__ import annotations

import argparse
import base64
import configparser
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from email.parser import BytesParser
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Only reviewed top-level modules belong in a release, just like domain modules.
ROOT_MODULES = frozenset(
    f"{package}/{module}.py"
    for package, modules in {
        "palimpsest": (
            "__init__ __main__ audit_cli authority_client autonomous_loop backend_lifecycle "
            "backend_projection cli cognition corpus_snapshot deployment_plan diversity_evaluation "
            "extension_migrations fused_relations fused_structured google_oauth_http google_oauth_http_worker installer layers "
            "legacy_migration legacy_schema_preflight maintenance metric_separation "
            "microsoft_oauth_http microsoft_oauth_http_worker native_tls_inspection "
            "native_tls_probe_worker negative_query_evaluation pal_cog parser_identity parser_worker "
            "recovery_drill redaction relationship_policy retrieval setup_cli source_connect_cli store "
            "support_calibration updater vector_migration "
        ).split(),
        "adapters": (
            "__init__ authority_viewer cognition_http cognition_lifecycle_mcp context_reference "
            "context_schema contract_parity global_http hermes hermes_authority hermes_authority_store "
            "hermes_runtime_hooks http_admission local_ui local_ui_collection local_ui_errors "
            "local_ui_inventory local_ui_oidc local_ui_repository_preview local_ui_source_auth "
            "local_ui_source_cli local_ui_workspace mcp_execution mcp_generated mcp_http_admission "
            "opensearch_authority_mcp opensearch_candidate_mcp opensearch_conflict_mcp "
            "opensearch_credential_integration opensearch_document_checkpoint opensearch_document_mcp "
            "opensearch_document_runtime opensearch_json opensearch_json_client "
            "opensearch_local_git_sync opensearch_proposal_mcp opensearch_provenance_mcp "
            "opensearch_revision_mcp palimpsest_mcp palimpsest_mcp_http protected_review_authority "
            "protected_review_dashboard source_auth_transport "
        ).split(),
        "contracts": (
            "__init__ execution knowledge operations "
        ).split(),
    }.items()
    for module in modules
)
DOMAIN_PACKAGES = {
    "bsc": "atlas_representations bsc_association bsc_association_projection bsc_binding_inspection bsc_binding_reconciliation bsc_projection bsc_role_binding_fixture bsc_sequence bsc_sequence_projection bsc_source_binding holographic native_hms".split(),
    "cognition": "brain_map brain_overview cog_episodes cog_practice cog_router cog_timeline cog_token cognition_bridge cognition_output engine_lifecycle evidence_hierarchy ingestion_topics derived_knowledge orchestration graph_activity materialization remote_maintenance maintenance_operator receipts".split(),
    "evaluation": "coding_evaluation contract_benchmark embedding_experiment evaluation repository_evaluation seere_eval_v2 usefulness_evaluation value_benchmark".split(),
    "knowledge": "collection_stream document_entries google_source_oauth handoff_signatures improvements ingestion knowledge_accounts knowledge_connectors knowledge_git knowledge_service knowledge_sources microsoft_source_oauth research session_export_selection session_handoff source_policy source_refresh source_turns".split(),
    "lifecycle": "correction_diff explicit_corrections lifecycle_activity recovery recovery_current_state recovery_migration retention retired revision_retention_migration".split(),
    "opensearch": "aggregate attribution attribution_recovery audit authority candidates conflict_resolution credentials document_read document_sync drift hms ingestion_topics literal_bsc memory_documents proposal_review protected_review provenance relationship retention_receipt retrieval_controls revision search_envelope service sidecar_inventory sidecar_recovery".split(),
    "operations": "admin_settings audit authority_usage client client_setup client_setup_common hermes_patch hermes_setup install_profile launcher merge migrate_cli observability openclaw_setup operator_diagnostics operator_mode owned_process parsers sensitive_paths service storage tracing typescript_path_aliases unresolved_syntax".split(),
    "repositories": "code_index coding coding_search git_inventory module_cycles project_overview repository_architecture repository_history repository_history_migration repository_observation repository_registration repository_registration_migration".split(),
    "retrieval": "filter_diagnostics freshness freshness_impact lexical_alias_packs multilingual_normalization originals query_expansion read_overload result_diversity retrieval_comparison retrieval_policy_rollback retrieval_reason_trace search_capabilities search_pagination temporal typo_fallback".split(),
    "review": "attribution_key candidate_adjudication candidate_capture candidate_duplicate_schema candidate_duplicates candidate_explanations candidate_review capture_commitment capture_consent".split(),
    "storage": "entity_identity identity reverse_import schema security sqlite_authority_import sqlite_authority_source sqlite_opensearch_migration".split(),
    "vectors": "embedding_provider mongo_vector_backend native_search_backends vector_adapters vector_identity vector_invalidation vector_lifecycle vector_store weaviate_vector_backend".split(),
}
DOMAIN_MODULES = frozenset(
    ["palimpsest/domains/__init__.py"]
    + [f"palimpsest/domains/{domain}/__init__.py" for domain in DOMAIN_PACKAGES]
    + [f"palimpsest/domains/{domain}/{module}.py"
       for domain, modules in DOMAIN_PACKAGES.items() for module in modules]
)
FIXED_SOURCE = frozenset({
    "LICENSE", "README.md", "pyproject.toml",
    "adapters/local_ui.html", "adapters/local_ui.js", "adapters/mcp_presentation.json",
    "adapters/cognition_ui.html", "adapters/local_ui_assets/cognition.js",
    "adapters/protected_review_ui/index.html", "adapters/protected_review_ui/app.js",
    "adapters/protected_review_ui/style.css",
    "adapters/local_ui_assets/app.min.css",
    "adapters/local_ui_assets/app.min.js",
    "adapters/local_ui_assets/app.min.js.LEGAL.txt",
    "adapters/local_ui_assets/fonts/IBM-Plex-Mono-OFL.txt",
    "adapters/local_ui_assets/fonts/Inter-OFL.txt",
    "adapters/local_ui_assets/fonts/inter-latin.woff2",
    "adapters/local_ui_assets/fonts/plex-mono-latin-medium.woff2",
    "adapters/local_ui_assets/fonts/plex-mono-latin-regular.woff2",
    "adapters/local_ui_assets/fonts/plex-mono-latin-semibold.woff2",
    "adapters/local_ui_assets/map/memory-marker.svg",
    "adapters/local_ui_assets/map/repository-marker.svg",
    "adapters/local_ui_assets/providers/github.svg",
    "adapters/local_ui_assets/providers/gitlab.svg",
    "adapters/local_ui_assets/providers/google-drive.png",
    "adapters/local_ui_assets/providers/onedrive.svg",
    "integrations/__init__.py", "integrations/README.md",
    "integrations/hermes/__init__.py", "integrations/hermes/README.md",
    "integrations/hermes/authority.py", "integrations/hermes/authority_store.py",
    "integrations/hermes/setup.py", "integrations/hermes/patch.py", "integrations/hermes/cli.py",
    "integrations/hermes/admission.py",
    "integrations/hermes/data/hermes-memory-provider-store-a428f534.patch",
    "integrations/hermes/data/hermes-private-turn-admission-064c0c9d.patch",
    "integrations/hermes/data/hermes-private-relay-064c0c9d.patch",
    "integrations/hermes/data/hermes-private-turn-admission-4f198968.patch",
    "integrations/hermes/data/hermes-private-relay-4f198968.patch",
    "integrations/hermes/data/hermes-private-dashboard-4f198968.patch",
    "integrations/hermes/ui/dashboard/manifest.json", "integrations/hermes/ui/dashboard/plugin_api.py",
    "integrations/hermes/ui/dashboard/dist/library-v4.js", "integrations/hermes/ui/dashboard/dist/library-v3.css",
    "integrations/hermes/ui/desktop/plugin.js",
    "integrations/opencode/__init__.py", "integrations/opencode/config.py", "integrations/opencode/README.md",
    "integrations/claude_code/__init__.py", "integrations/claude_code/config.py", "integrations/claude_code/README.md",
    "integrations/codex/__init__.py", "integrations/codex/config.py", "integrations/codex/README.md",
    "integrations/openclaw/README.md",
    "integrations/openclaw/__init__.py", "integrations/openclaw/setup.py",
    "integrations/openclaw/index.js",
    "integrations/openclaw/lib/authority.js",
    "integrations/openclaw/lib/config.js",
    "integrations/openclaw/lib/framing.js",
    "integrations/openclaw/lib/mcp-client.js",
    "integrations/openclaw/lib/plugin.js",
    "integrations/openclaw/lib/recall.js",
    "integrations/openclaw/openclaw.plugin.json",
    "integrations/openclaw/package.json",
    "palimpsest/data/coding_corpus.json",
    "palimpsest/data/service-extensions-v1.json",
    "palimpsest/data/store-legacy-predecessors.json",
    "palimpsest/data/store-legacy-v2-reconstruction-v1.json",
})


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args])


def stage_source(repo: Path, commit: str, stage: Path) -> set[str]:
    """Materialize only allowed committed regular files, never the working tree."""
    selected = set()
    for entry in git(repo, "ls-tree", "-rz", "--name-only", commit).split(b"\0"):
        name = entry.decode("utf-8", errors="surrogateescape")
        if name in FIXED_SOURCE or name in DOMAIN_MODULES or name in ROOT_MODULES:
            selected.add(name)
    required = FIXED_SOURCE | DOMAIN_MODULES | ROOT_MODULES
    if missing := required - selected:
        raise ValueError(f"missing required source files: {sorted(missing)}")
    data = git(repo, "archive", "--format=tar", commit, "--", *sorted(selected))
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        regular = set()
        for item in archive:
            if item.isdir():
                continue
            if not item.isfile() or item.name not in selected or item.name in regular:
                raise ValueError(f"unexpected Git archive member: {item.name}")
            contents = archive.extractfile(item)
            assert contents is not None
            dest = stage / item.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(contents.read())
            regular.add(item.name)
        if missing := selected - regular:
            raise ValueError(f"missing Git archive members: {sorted(missing)}")
    return selected


def check_members(actual: list[str], expected: set[str]) -> None:
    unexpected, missing = set(actual) - expected, expected - set(actual)
    if unexpected or missing or len(actual) != len(set(actual)):
        raise ValueError(f"unexpected or duplicate archive members: {sorted(unexpected)}; missing: {sorted(missing)}")


_EXTRA_CLAUSE = re.compile(r'''(?:^|\s+and\s+|\(\s*)?extra\s*==\s*["']([^"']+)["']\s*\)?(?:\s+and\s+|$)?''')


def extra_requirements(metadata) -> dict[str, set[str]]:
    """Map each ``Provides-Extra`` to its requirements, read from built package metadata."""
    from packaging.requirements import Requirement

    found: dict[str, set[str]] = {name: set() for name in metadata.get_all("Provides-Extra", [])}
    for raw in metadata.get_all("Requires-Dist", []):
        requirement = Requirement(raw)
        marker = str(requirement.marker) if requirement.marker else ""
        match = _EXTRA_CLAUSE.search(marker)
        if not match:
            continue
        remainder = (marker[:match.start()] + " " + marker[match.end():]).strip(" ()")
        key = f"{requirement.name}{sorted(requirement.extras) or ''}{requirement.specifier}"
        found.setdefault(match.group(1), set()).add(f"{key};{remainder}" if remainder else key)
    return found


def verify_extras_union(raw: bytes) -> None:
    """Fail when an extra is not covered by ``all`` or ``minimal`` is not an empty extra.

    Runs on the METADATA/PKG-INFO of the built wheel and sdist, so drift between
    pyproject.toml and what pip would actually resolve cannot ship.
    """
    extras = extra_requirements(BytesParser().parsebytes(raw))
    if "all" not in extras or "minimal" not in extras or extras["minimal"]:
        raise ValueError("package metadata must declare an empty 'minimal' extra and an 'all' extra")
    for name, requirements in extras.items():
        if name == "all":
            continue
        uncovered = sorted(requirements - extras["all"])
        if uncovered:
            raise ValueError(f"extra {name!r} is not covered by 'all': {uncovered}")


def verify_metadata(raw: bytes, project: dict) -> None:
    from packaging.requirements import Requirement

    metadata = BytesParser().parsebytes(raw)
    for header, key in (("Name", "name"), ("Version", "version"), ("Requires-Python", "requires-python")):
        if metadata.get_all(header) != [project[key]]:
            raise ValueError(f"unexpected package metadata {header}: {metadata.get_all(header)}")
    extras = project.get("optional-dependencies", {})
    if sorted(metadata.get_all("Provides-Extra", [])) != sorted(extras):
        raise ValueError("package metadata extras differ from pyproject.toml")
    expected = [Requirement(req) for req in project.get("dependencies", [])]
    for extra, requirements in extras.items():
        for requirement in requirements:
            base, separator, marker = requirement.partition(";")
            condition = f"({marker.strip()}) and " if separator else ""
            expected.append(Requirement(f'{base.strip()}; {condition}extra == "{extra}"'))
    actual = [Requirement(req) for req in metadata.get_all("Requires-Dist", [])]
    if sorted(map(str, actual)) != sorted(map(str, expected)):
        raise ValueError("package metadata dependencies differ from pyproject.toml")
    verify_extras_union(raw)


def verify_sdist(path: Path, source: dict[str, bytes], project: dict) -> None:
    stem = f"{project['name'].replace('-', '_')}-{project['version']}"
    if path.name != f"{stem}.tar.gz":
        raise ValueError(f"unexpected sdist filename: {path.name}")
    egg_info = {f"{stem.split('-', 1)[0]}.egg-info/{name}" for name in (
        "PKG-INFO", "SOURCES.txt", "dependency_links.txt", "entry_points.txt", "requires.txt", "top_level.txt",
    )}
    expected = set(source) | egg_info | {"PKG-INFO", "setup.cfg"}
    directories = {parent.as_posix() for name in expected for parent in Path(stem, name).parents} - {"."}
    with tarfile.open(path, "r:gz") as archive:
        members = archive.getmembers()
        for member in members:
            if not (member.isfile() or (member.isdir() and member.name in directories)):
                raise ValueError(f"unexpected sdist member: {member.name}")
        files = [member.name for member in members if member.isfile()]
        check_members(files, {f"{stem}/{name}" for name in expected})

        def read(name: str) -> bytes:
            file = archive.extractfile(f"{stem}/{name}")
            assert file is not None
            return file.read()

        for name, contents in source.items():
            if read(name) != contents:
                raise ValueError(f"sdist member differs from Git source: {name}")
        verify_metadata(read("PKG-INFO"), project)


def verify_wheel(path: Path, source: dict[str, bytes], project: dict) -> None:
    stem = f"{project['name'].replace('-', '_')}-{project['version']}"
    if path.name != f"{stem}-py3-none-any.whl":
        raise ValueError(f"unexpected wheel filename: {path.name}")
    info = f"{stem}.dist-info"
    tree = {name: data for name, data in source.items() if "/" in name}
    tree[f"{info}/licenses/LICENSE"] = source["LICENSE"]
    expected = set(tree) | {f"{info}/{name}" for name in ("METADATA", "WHEEL", "entry_points.txt", "top_level.txt", "RECORD")}
    with zipfile.ZipFile(path) as archive:
        check_members(archive.namelist(), expected)
        verify_record(archive, f"{info}/RECORD")
        for name, contents in tree.items():
            if archive.read(name) != contents:
                raise ValueError(f"wheel member differs from Git source: {name}")
        verify_metadata(archive.read(f"{info}/METADATA"), project)
        entry_points = configparser.ConfigParser(interpolation=None)
        entry_points.read_string(archive.read(f"{info}/entry_points.txt").decode())
        if entry_points.sections() != ["console_scripts"] or dict(entry_points["console_scripts"]) != project["scripts"]:
            raise ValueError("wheel entry points differ from pyproject.toml")


def verify_record(archive: zipfile.ZipFile, record: str) -> None:
    rows = list(csv.reader(io.StringIO(archive.read(record).decode())))
    if any(len(row) != 3 for row in rows):
        raise ValueError("invalid wheel RECORD row")
    check_members([name for name, _, _ in rows], set(archive.namelist()))
    for name, digest, size in rows:
        contents = archive.read(name)
        encoded = base64.urlsafe_b64encode(hashlib.sha256(contents).digest()).decode().rstrip("=")
        expected = ("", "") if name == record else (f"sha256={encoded}", str(len(contents)))
        if (digest, size) != expected:
            raise ValueError(f"wheel RECORD mismatch for {name}")


SMOKE = r"""
import asyncio
import http.client
import importlib
import json
import runpy
import sys
import threading
from importlib.metadata import distribution
from pathlib import Path

target, version, scripts, domain_modules = Path(sys.argv[1]), sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.path.insert(0, str(target))
import adapters.local_ui as ui
import adapters.palimpsest_mcp as mcp
import adapters.palimpsest_mcp_http as mcp_http
import contracts
import palimpsest.cli as cli
for source_name in domain_modules:
    module_name = source_name[:-3].replace("/", ".")
    imported = importlib.import_module(module_name)
    assert Path(imported.__file__).resolve().is_relative_to(target), imported.__file__
import palimpsest.service as engine
from integrations.hermes.patch import PATCH
from integrations.hermes import setup as hermes_setup
from integrations.openclaw import setup as openclaw_setup
import palimpsest.hermes_setup as legacy_hermes_setup
import palimpsest.openclaw_setup as legacy_openclaw_setup
from palimpsest.client_setup import config_path

assert hermes_setup is legacy_hermes_setup
assert openclaw_setup is legacy_openclaw_setup
assert PATCH.is_file() and PATCH.is_relative_to(target / 'integrations' / 'hermes')
for host in ('claude', 'codex', 'opencode'):
    assert config_path(host)
ui_root = target / 'integrations' / 'hermes' / 'ui'
assert tuple(sorted(hermes_setup._UI_FILES)) == tuple(sorted(
    path.relative_to(ui_root).as_posix() for path in ui_root.rglob('*') if path.is_file() and '__pycache__' not in path.parts
)), 'installed Hermes UI assets differ from the installer payload'
ui_payload = hermes_setup._ui_payload('9.9.9')
assert set(ui_payload) == set(hermes_setup._UI_FILES)
assert json.loads(ui_payload['dashboard/manifest.json'])['version'] == '9.9.9'
for ui_name in hermes_setup._UI_FILES:
    if ui_name != 'dashboard/manifest.json':
        assert ui_payload[ui_name] == (ui_root / ui_name).read_bytes(), ui_name

for module in (ui, mcp, mcp_http, contracts, cli, engine, hermes_setup, openclaw_setup):
    if not Path(module.__file__).resolve().is_relative_to(target):
        raise RuntimeError(f'not imported from the artifact: {module.__file__}')
dist = distribution('palimpsest-memory')
assert dist.version == version
assert engine._engine_version() == version, engine._engine_version()
expected_scripts = set(scripts.split(','))
installed_scripts = {point.name for point in dist.entry_points if point.group == 'console_scripts'}
assert installed_scripts == expected_scripts, (installed_scripts, expected_scripts)
for name in sorted(expected_scripts):
    launcher = target / 'bin' / name
    assert launcher.is_file() and not launcher.is_symlink(), launcher
plugin = target / 'integrations' / 'openclaw'
assert json.loads((plugin / 'openclaw.plugin.json').read_text())['id'] == 'palimpsest-memory'
assert (plugin / 'index.js').is_file() and (plugin / 'lib' / 'plugin.js').is_file()
plugin_package = json.loads((plugin / 'package.json').read_text())
assert plugin_package['private'] is True and plugin_package['license'] == 'MIT'
assert plugin_package['engines']['node'] == '>=24.16.0 <25 || >=26.1.0'
assert 'tests' not in {entry.rstrip('/') for entry in plugin_package['files']}
assert not (plugin / 'tests').exists() and not (plugin / 'node_modules').exists()
assert 'memory_search' in {tool.name for tool in asyncio.run(mcp.mcp.list_tools())}
with ui.Viewer(0, 'http://127.0.0.1:1', Path('not-used')) as viewer:
    thread = threading.Thread(target=viewer.serve_forever, daemon=True)
    thread.start()
    try:
        for url, filename in {
            '/': 'local_ui.html', '/app.js': 'local_ui.js',
            '/local_ui_assets/app.min.js': 'local_ui_assets/app.min.js',
            '/local_ui_assets/app.min.css': 'local_ui_assets/app.min.css',
            '/local_ui_assets/fonts/inter-latin.woff2': 'local_ui_assets/fonts/inter-latin.woff2',
            '/local_ui_assets/map/memory-marker.svg': 'local_ui_assets/map/memory-marker.svg',
            '/local_ui_assets/providers/google-drive.png': 'local_ui_assets/providers/google-drive.png',
        }.items():
            conn = http.client.HTTPConnection('127.0.0.1', viewer.server_port, timeout=5)
            try:
                conn.request('GET', url)
                result = conn.getresponse()
                assert result.status == 200, (url, result.status)
                assert result.read() == (Path(ui.__file__).parent / filename).read_bytes(), url
            finally:
                conn.close()
    finally:
        viewer.shutdown()
        thread.join(timeout=5)

script = target / 'bin' / 'palimpsest-cli'
sys.argv = [str(script), '--db', 'smoke.sqlite3', 'remember', 'Python release smoke', '--source', 'release-smoke']
runpy.run_path(str(script), run_name='__main__')
"""


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def isolated_environment(home: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("PALIMPSEST_", "SETUPTOOLS_", "DISTUTILS_", "XDG_"))}
    return {**env, "HOME": str(home), "PIP_CONFIG_FILE": os.devnull}


def smoke_install(path: Path, digest: str, scratch: Path, project_version: str,
                  scripts: dict[str, str]) -> None:
    if sha256(path) != digest:
        raise ValueError(f"SHA-256 mismatch for {path.name}")
    target = scratch / "installed"
    scratch.mkdir()
    requirements = scratch / "artifact.requirements"
    requirements.write_text(f"palimpsest-memory @ {path.as_uri()} --hash=sha256:{digest}\n", encoding="utf-8")
    env = isolated_environment(scratch)
    python = [sys.executable, "-I"]
    subprocess.run([*python, "-m", "pip", "--isolated", "install", "--no-index", "--no-cache-dir",
                    "--no-deps", "--no-build-isolation", "--require-hashes", "--target", str(target),
                    "-r", str(requirements)], check=True, cwd=scratch, env=env, timeout=90)
    names = ",".join(sorted(scripts))
    domain_modules = json.dumps(sorted(DOMAIN_MODULES))
    subprocess.run([*python, "-c", SMOKE, str(target), project_version, names, domain_modules],
                   check=True, cwd=scratch, env=env, timeout=45)
    if not (scratch / "smoke.sqlite3").is_file():
        raise ValueError("installed CLI did not create its smoke database")


def build(output: Path) -> None:
    import tomllib

    commit = git(ROOT, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    lock = git(ROOT, "show", f"{commit}:requirements-ci.lock").decode()
    for package in ("setuptools", "packaging", "mcp"):
        pin = re.search(rf"(?m)^{package}==([^\s]+)\s+\\\n\s+--hash=sha256:[0-9a-f]{{64}}", lock)
        try:
            installed = version(package)
        except PackageNotFoundError:
            installed = "missing"
        if not pin or pin[1] != installed:
            raise ValueError(f"{package} ({installed}) must match the hashed CI lock; install CI dependencies first")
    with tempfile.TemporaryDirectory(prefix="palimpsest-python-release-") as temporary:
        scratch = Path(temporary)
        stage, dist = scratch / "source", scratch / "dist"
        stage.mkdir()
        dist.mkdir()
        source = {name: (stage / name).read_bytes() for name in stage_source(ROOT, commit, stage)}
        project = tomllib.loads(source["pyproject.toml"].decode())["project"]
        if project["name"] != "palimpsest-memory":
            raise ValueError("unexpected project name")
        stem = f"palimpsest_memory-{project['version']}"
        sdist, wheel = dist / f"{stem}.tar.gz", dist / f"{stem}-py3-none-any.whl"
        for hook in ("build_sdist", "build_wheel"):
            subprocess.run([sys.executable, "-I", "-c",
                            f"from setuptools.build_meta import {hook}; {hook}({str(dist)!r})"],
                           cwd=stage, env=isolated_environment(scratch), check=True, timeout=90)
        check_members([path.name for path in dist.iterdir()], {sdist.name, wheel.name})
        verify_sdist(sdist, source, project)
        verify_wheel(wheel, source, project)
        artifacts = {path: sha256(path) for path in (sdist, wheel)}
        for path, digest in artifacts.items():
            smoke_install(path, digest, scratch / f"smoke-{path.suffix[1:]}", project["version"], project["scripts"])
            print(f"Install smoke passed: {path.name}")
        output.mkdir(parents=True, exist_ok=True)
        for path, digest in artifacts.items():
            with tempfile.NamedTemporaryFile(dir=output, prefix=".python-release-", delete=False) as stream:
                destination = Path(stream.name)
                try:
                    stream.write(path.read_bytes())
                    stream.close()
                    if sha256(destination) != digest:
                        raise ValueError(f"SHA-256 mismatch while copying {path.name}")
                    destination.chmod(0o644)
                    destination.replace(output / path.name)
                finally:
                    destination.unlink(missing_ok=True)
            print(f"{digest}  {path.name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()
    try:
        build(args.output_dir.resolve())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Python release build failed: {exc}\n")


if __name__ == "__main__":
    main()
