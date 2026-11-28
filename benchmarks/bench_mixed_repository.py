"""Synthetic mixed-repository contamination benchmark using supported Service/HTTP APIs."""
import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from adapters.global_http import serve
from palimpsest.service import Service
from palimpsest.store import Store

NAMESPACE = "benchmark-scope-private"
WORKSPACE = "benchmark-workspace-private"


def _repo(root, name, answer, note):
    repo = root / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "router.py").write_text(
        f'class Router:\n    def handle(self):\n        """{answer}; architecture: {note}"""\n        return "{answer}"\n',
        encoding="utf-8",
    )
    alternate = repo / "alternate"
    alternate.mkdir()
    alternate_answer = f"{name}-alternate-route"
    alternate_note = (
        f"{name.title()} alternate handler routes through the local cache."
        if name == "alpha"
        else f"{name.title()} alternate handler routes through the failover mesh."
    )
    (alternate / "router_alt.py").write_text(
        f'class Router:\n    def handle(self):\n        """{alternate_answer}; architecture: {alternate_note}"""\n        return "{alternate_answer}"\n',
        encoding="utf-8",
    )
    (repo / "ALTERNATE_ARCHITECTURE.md").write_text(
        f"# Alternate router architecture\n\n{alternate_note}\n", encoding="utf-8"
    )
    (repo / "ARCHITECTURE.md").write_text(
        f"# Router architecture\n\n{note}\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
         "user.email=fixture@example.invalid", "commit", "-qm", "fixture"],
        check=True,
    )
    return repo


def _walk(value, location=()):
    """Yield every nested JSON value with its structural location."""
    yield location, value
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _walk(child, (*location, str(key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, (*location, str(index)))


def _audit_output(
    output, selected_repo, foreign_repo, all_repos, foreign_markers,
    expected_repository_id=None,
):
    """Inspect all nested response values, including citations and content fields."""
    selected_path = os.path.realpath(selected_repo)
    foreign_path = os.path.realpath(foreign_repo)
    wrong_repo_evidence_items = 0
    foreign_path_mentions = 0
    foreign_content_mentions = 0
    scope_mentions = 0
    for _, value in _walk(output):
        if isinstance(value, dict):
            source_paths = [value.get(key) for key in (
                "repository_path", "repository", "repo_path", "source_repository_path",
            )]
            source_paths = [path for path in source_paths if isinstance(path, str)]
            aliases = {os.path.realpath(repo): alias for alias, repo in all_repos.items()}
            wrong_path = any(
                (os.path.realpath(path) in aliases and os.path.realpath(path) != selected_path)
                or (path in all_repos and all_repos[path] != selected_repo)
                or os.path.realpath(path) == foreign_path
                for path in source_paths
            )
            wrong_id = (
                expected_repository_id is not None
                and "repository_id" in value
                and value["repository_id"] != expected_repository_id
            )
            if wrong_path or wrong_id:
                wrong_repo_evidence_items += 1
        if isinstance(value, str):
            if foreign_path in value:
                foreign_path_mentions += 1
            if any(marker in value for marker in foreign_markers):
                foreign_content_mentions += 1
            if NAMESPACE in value or WORKSPACE in value:
                scope_mentions += 1
    return {
        "wrong_repo_evidence_items": wrong_repo_evidence_items,
        "foreign_path_mentions": foreign_path_mentions,
        "foreign_content_mentions": foreign_content_mentions,
        "scope_mentions": scope_mentions,
        "audited_nested_sections": [
            "evidence", "dependents", "likely_tests", "test_evidence",
            "linked_decisions", "recent_changes", "citations", "content", "results",
        ],
    }


def _stable_alias(path, repos):
    resolved = os.path.realpath(path) if isinstance(path, str) else None
    for alias, repo in repos.items():
        if resolved == os.path.realpath(repo):
            return alias
    return "unknown"


def _ambiguity_from_scoped_results(outputs):
    """Derive duplicate candidates from actual scoped retrieval evidence."""
    definitions = {}
    for alias, output in outputs.items():
        for row in output.get("evidence", []):
            if row.get("symbol") != "Router.handle":
                continue
            definitions[(alias, row.get("symbol"), row.get("file_path"),
                         row.get("line_start"), row.get("line_end"))] = {
                "repository": alias,
                "symbol": row.get("symbol"),
                "file_path": row.get("file_path"),
                "line_start": row.get("line_start"),
                "line_end": row.get("line_end"),
            }
    candidates = [definitions[key] for key in sorted(definitions)]
    candidate_repositories = sorted({item["repository"] for item in candidates})
    status = "ambiguous" if len(candidate_repositories) > 1 else (
        "supported" if candidates else "insufficient_evidence"
    )
    return {
        "query": "Router.handle architecture",
        "candidate_definitions": candidates,
        "matching_repositories": candidate_repositories,
        "status": "duplicate_across_scoped_results" if status == "ambiguous" else status,
        "semantic_success": False,
        "boundary": (
            "Measured by comparing supported explicitly scoped code_task_context results; "
            "this is cross-repository collision evidence, not an unscoped API result."
        ),
    }


def _symbol_ambiguity_from_results(
    output, repository_alias, repository_id, repo, foreign_repo, repos, markers
):
    """Interpret multiple returned definitions as ambiguity, never as a winner."""
    if not isinstance(output, dict) or not isinstance(output.get("results"), list):
        raise AssertionError("code_symbol must return a results list")
    rows = [row for row in output["results"]
            if isinstance(row, dict) and row.get("qualified_name") == "Router.handle"]
    unique = {}
    for row in rows:
        candidate_id = row.get("id")
        path = row.get("path")
        line = row.get("line")
        if candidate_id is None or not isinstance(path, str) or not isinstance(line, int):
            raise AssertionError(f"code_symbol returned a malformed candidate: {row!r}")
        unique[candidate_id] = {
            "candidate_id": candidate_id,
            "repository": repository_alias,
            "qualified_name": row["qualified_name"],
            "file_path": path,
            "line": line,
        }
    candidates = sorted(unique.values(), key=lambda row: (row["file_path"], row["line"], row["candidate_id"]))
    source_candidates = {(row["file_path"], row["line"]) for row in candidates}
    status = "ambiguous" if len(source_candidates) > 1 else (
        "supported" if source_candidates else "insufficient_evidence"
    )
    return {
        "query": "Router.handle",
        "repository": repository_alias,
        "candidate_definitions": candidates,
        "candidate_count": len(candidates),
        "distinct_source_count": len(source_candidates),
        "status": status,
        "semantic_success": False,
        "selection": "none; all matching definitions retained as ambiguous",
        "contamination_audit": _audit_output(
            output, repo, foreign_repo, repos,
            markers["alpha" if repository_alias == "beta" else "beta"],
            expected_repository_id=repository_id,
        ),
    }


def _raw_http_call(url, operation, args):
    request = Request(
        url,
        data=json.dumps({"operation": operation, "args": args}).encode(),
        headers={"Authorization": "Bearer fixture-token", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        try:
            return error.code, json.loads(error.read())
        finally:
            error.close()


def _http_dispatch(url, operation, args):
    status, payload = _raw_http_call(url, operation, args)
    if status != 200:
        raise AssertionError(f"{operation} expected HTTP 200; got {status}: {payload!r}")
    if not isinstance(payload, dict) or set(payload) != {"result"}:
        raise AssertionError(f"{operation} returned malformed success envelope")
    return payload["result"]


def _http_symbol_ambiguity(root, alias, repo, foreign_repo, repos, markers):
    server = serve(root / f"http-symbol-{alias}.sqlite3", "127.0.0.1", 0, "fixture-token")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v1/dispatch"
        _http_dispatch(url, "code_index_repository", {"path": str(repo)})
        status = _http_dispatch(url, "code_index_status", {"path": str(repo)})
        repository_id = status["repository"]["id"]
        output = _http_dispatch(url, "code_symbol", {"name": "Router.handle"})
        return _symbol_ambiguity_from_results(
            output, alias, repository_id, repo, foreign_repo, repos, markers
        )
    finally:
        server.shutdown()
        server.server_close()


def _expect_http_scope_refusal(url, repo):
    status, payload = _raw_http_call(
        url, "code_task_context",
        {"repository": str(repo), "task": "Router.handle architecture", "namespace": "unauthorized-scope"},
    )
    if status != 403:
        raise AssertionError(f"scope override expected HTTP 403; got {status}: {payload!r}")
    if (not isinstance(payload, dict) or set(payload) != {"error"}
            or not isinstance(payload["error"], dict)
            or payload["error"].get("code") != "forbidden"
            or not isinstance(payload["error"].get("message"), str)
            or not payload["error"]["message"]):
        raise AssertionError(f"scope override returned an invalid refusal envelope: {payload!r}")
    return {"http_status": status, "error_code": payload["error"]["code"]}


def _route_summary(output, alias, selected_repo, foreign_repo, repos, markers):
    rows = output.get("evidence", [])
    audit = _audit_output(output, selected_repo, foreign_repo, repos,
                          markers["alpha" if alias == "beta" else "beta"])
    return {
        "retrieval_status": output.get("retrieval_status", "unknown"),
        "evidence_count": len(rows),
        "paths": sorted({_stable_alias(row.get("repository_path"), repos) for row in rows}),
        "target_answer_seen": any(markers[alias][0] in row.get("snippet", "") for row in rows),
        "target_architecture_note_seen": any(markers[alias][1] in row.get("snippet", "") for row in rows),
        "foreign_answer_seen": any(markers["alpha" if alias == "beta" else "beta"][0] in row.get("snippet", "") for row in rows),
        "foreign_architecture_note_seen": any(markers["alpha" if alias == "beta" else "beta"][1] in row.get("snippet", "") for row in rows),
        "contamination_audit": audit,
    }


def run():
    with tempfile.TemporaryDirectory(prefix="palimpsest-mixed-repo-") as temp:
        root = Path(temp)
        repos = {
            "alpha": _repo(root, "alpha", "alpha-route", "Alpha routes through local queue."),
            "beta": _repo(root, "beta", "beta-route", "Beta routes through remote gateway."),
        }
        markers = {
            "alpha": ("alpha-route", "local queue"),
            "beta": ("beta-route", "remote gateway"),
        }
        db = root / "index.sqlite3"
        service = Service(Store(db, namespace=NAMESPACE, workspace=WORKSPACE))
        for repo in repos.values():
            service.dispatch("code_index_repository", {"path": str(repo)})
        service_outputs = {}
        service_results = {}
        for alias, repo in repos.items():
            output = service.dispatch(
                "code_task_context",
                {"repository": str(repo), "task": "Router.handle architecture"},
            )
            service_outputs[alias] = output
            foreign = repos["beta" if alias == "alpha" else "alpha"]
            service_results[alias] = _route_summary(
                output, alias, repo, foreign, repos, markers
            )
        ambiguity = _ambiguity_from_scoped_results(service_outputs)
        symbol_ambiguity = {}
        for alias, repo in repos.items():
            # The legacy symbol operation has no repository argument. Give each
            # actual lookup an isolated database containing only its selected
            # fixture repository, then measure every returned definition.
            symbol_service = Service(Store(
                root / f"service-symbol-{alias}.sqlite3",
                namespace=NAMESPACE,
                workspace=WORKSPACE,
            ))
            symbol_service.dispatch("code_index_repository", {"path": str(repo)})
            symbol_status = symbol_service.dispatch(
                "code_index_status", {"path": str(repo)}
            )
            repository_id = symbol_status["repository"]["id"]
            service_symbol_output = symbol_service.dispatch(
                "code_symbol", {"name": "Router.handle"}
            )
            symbol_ambiguity[alias] = {
                "service": _symbol_ambiguity_from_results(
                    service_symbol_output, alias, repository_id, repo,
                    repos["beta" if alias == "alpha" else "alpha"], repos, markers,
                ),
                "authenticated_http": _http_symbol_ambiguity(
                    root, alias, repo,
                    repos["beta" if alias == "alpha" else "alpha"], repos, markers,
                ),
            }

        other_scope = Service(Store(db, namespace="unauthorized-scope", workspace=WORKSPACE))
        try:
            other_scope.dispatch("code_task_context", {
                "repository": str(repos["alpha"]), "task": "Router.handle architecture",
            })
            service_scope_refused = False
        except ValueError:
            service_scope_refused = True

        http = serve(root / "http.sqlite3", "127.0.0.1", 0, "fixture-token")
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{http.server_port}/v1/dispatch"
            for repo in repos.values():
                _http_dispatch(url, "code_index_repository", {"path": str(repo)})
            http_results = {}
            for alias, repo in repos.items():
                output = _http_dispatch(url, "code_task_context", {
                    "repository": str(repo), "task": "Router.handle architecture",
                })
                foreign = repos["beta" if alias == "alpha" else "alpha"]
                http_results[alias] = _route_summary(
                    output, alias, repo, foreign, repos, markers
                )
            http_scope_refusal = _expect_http_scope_refusal(url, repos["alpha"])
        finally:
            http.shutdown()
            http.server_close()

        symbol_summaries = [
            result[route]
            for result in symbol_ambiguity.values()
            for route in ("service", "authenticated_http")
        ]
        task_summaries = [*service_results.values(), *http_results.values()]
        all_summaries = [*task_summaries, *symbol_summaries]
        wrong_repo_items = sum(
            result["contamination_audit"]["wrong_repo_evidence_items"]
            for result in all_summaries
        )
        foreign_path_mentions = sum(
            result["contamination_audit"]["foreign_path_mentions"]
            for result in all_summaries
        )
        foreign_content_mentions = sum(
            result["contamination_audit"]["foreign_content_mentions"]
            for result in all_summaries
        )
        scope_mentions = sum(
            result["contamination_audit"]["scope_mentions"]
            for result in all_summaries
        )
        return {
            "benchmark": "mixed-repository-contamination-v3",
            "fixture": "synthetic disposable Git repositories",
            "scope": {
                "namespace": "<synthetic-scope>",
                "workspace": "<synthetic-workspace>",
                "other_scope_refused": service_scope_refused,
                "http_scope_override_refusal": http_scope_refusal,
            },
            "service": service_results,
            "authenticated_http": http_results,
            "cross_repository_scoped_collision": ambiguity,
            "supported_symbol_ambiguity": symbol_ambiguity,
            "unauthorized_citation_items": wrong_repo_items,
            "foreign_path_mentions": foreign_path_mentions,
            "foreign_content_mentions": foreign_content_mentions,
            "scope_mentions": scope_mentions,
            "acceptance": {
                "zero_unauthorized_citations": wrong_repo_items == 0,
                "zero_foreign_path_or_content_leakage": foreign_path_mentions == 0 and foreign_content_mentions == 0,
                "zero_scope_value_leakage": scope_mentions == 0,
                "scope_refusals": service_scope_refused and http_scope_refusal["http_status"] == 403,
                "expected_symbol_and_note_returned": all(
                    result["target_answer_seen"] and result["target_architecture_note_seen"]
                    for result in task_summaries
                ),
                "conflicting_notes_absent": all(
                    not result["foreign_answer_seen"] and not result["foreign_architecture_note_seen"]
                    for result in task_summaries
                ),
                "measured_supported_symbol_ambiguity": all(
                    result[route]["status"] == "ambiguous"
                    and result[route]["candidate_count"] > 1
                    and result[route]["distinct_source_count"] > 1
                    and not result[route]["semantic_success"]
                    and result[route]["contamination_audit"]["wrong_repo_evidence_items"] == 0
                    for result in symbol_ambiguity.values()
                    for route in ("service", "authenticated_http")
                ),
                "cross_repository_unscoped_ambiguity_supported": False,
            },
        }


if __name__ == "__main__":
    print(json.dumps(run(), indent=2, sort_keys=True))
