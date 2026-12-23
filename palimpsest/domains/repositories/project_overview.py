"""Read-only structural project inventory; source is untrusted, not intent."""
import hashlib
import json
import sqlite3
import subprocess
import time

from palimpsest.unresolved_syntax import (
    MAX_SYNTAX_BYTES,
    declared_packages,
    exact_import_missing,
    package_name,
    syntax_details,
)

MAX_SQL_STEPS = 200_000
OVERVIEW_TIMEOUT_SECONDS = 0.5
MAX_GRAPH_COVERAGE_ROWS = 64
MAX_UNRESOLVED_DIAGNOSTIC_EDGES = 32
MAX_UNRESOLVED_DIAGNOSTIC_SAMPLES = 8
MAX_PARSE_OUTCOME_METADATA_BYTES = 1_048_576


def _build_unresolved_diagnostics(rows, status, verified_modules, computed=None, missing=None, external=None):
    """Describe indexed ambiguity and fresh syntax/path observations, not runtime causes."""
    computed = computed or set()
    missing = missing or {}
    external = external or {}
    if rows is None:
        return {'version': 'unresolved-diagnostics-v1', 'status': 'incomplete',
                'reason': status.get('reason'), 'categories': [], 'diagnosed_count': None,
                'row_limit': MAX_UNRESOLVED_DIAGNOSTIC_EDGES, 'truncated': True,
                'samples_truncated_for_output': False, 'category_counts_exact': False,
                'full_resolution_claim': False,
                'classification_scope': 'Ambiguous means multiple indexed same-name symbols; dynamic_dispatch means fresh ECMAScript computed-call syntax, not a runtime resolution cause; missing_file means an exact explicit relative import path was observed absent without symlink traversal, not runtime resolution proof; external_package means fresh root-level static import syntax joined to a fresh indexed root package.json declaration, not installation or runtime resolution proof; other causes are unclassified.'}
    classified = []
    verified = {item['file_path']: item for item in verified_modules}
    for row in rows[:MAX_UNRESOLVED_DIAGNOSTIC_EDGES]:
        category = 'ambiguous' if row['same_name_candidates'] > 1 else 'unclassified'
        indexed_file = verified.get(row['path'])
        citation = None
        if indexed_file is not None and indexed_file['content_hash'] == row['hash']:
            citation = {'file_path': row['path'], 'line': row['line'],
                        'indexed_revision': row['revision'], 'content_hash': row['hash'],
                        'grounded': True}
        if citation is not None and (row['path'], row['line'], row['target_name']) in computed:
            category = 'dynamic_dispatch'
        item = {'category': category, 'target_name': row['target_name'],
                'stored_kind': row['kind'], 'citation': citation}
        key = (row['path'], row['line'], row['target_name'])
        if citation is not None and key in missing:
            item.update(category='missing_file', missing_path=missing[key])
        if citation is not None and key in external:
            item.update(category='external_package', **external[key])
        classified.append(item)
    complete = len(rows) <= MAX_UNRESOLVED_DIAGNOSTIC_EDGES
    groups = []
    samples_truncated = False
    for category in ('ambiguous', 'dynamic_dispatch', 'missing_file', 'external_package', 'unclassified'):
        matching = [item for item in classified if item['category'] == category]
        if matching:
            samples_truncated = samples_truncated or len(matching) > MAX_UNRESOLVED_DIAGNOSTIC_SAMPLES
            groups.append({'category': category, 'observed_count': len(matching),
                           'samples': matching[:MAX_UNRESOLVED_DIAGNOSTIC_SAMPLES]})
    return {'version': 'unresolved-diagnostics-v1', 'status': 'complete',
            'categories': groups, 'diagnosed_count': len(classified),
            'row_limit': MAX_UNRESOLVED_DIAGNOSTIC_EDGES,
            'truncated': not complete or samples_truncated,
            'samples_truncated_for_output': samples_truncated,
            'category_counts_exact': complete, 'full_resolution_claim': False,
            'classification_scope': 'Ambiguous means multiple indexed same-name symbols; dynamic_dispatch means fresh ECMAScript computed-call syntax, not a runtime resolution cause; missing_file means an exact explicit relative import path was observed absent without symlink traversal, not runtime resolution proof; external_package means fresh root-level static import syntax joined to a fresh indexed root package.json declaration, not installation or runtime resolution proof; other causes are unclassified.'}


class _AggregateBudget:
    def __init__(self, *, max_steps=None, timeout=None):
        max_steps = MAX_SQL_STEPS if max_steps is None else max_steps
        timeout = OVERVIEW_TIMEOUT_SECONDS if timeout is None else timeout
        self.deadline = time.monotonic() + timeout
        self.max_steps = max_steps
        self.steps = 0
        self.reason = None

    def progress(self):
        self.steps += 100
        if time.monotonic() >= self.deadline:
            self.reason = "deadline"
        elif self.steps >= self.max_steps:
            self.reason = "sql_step_limit"
        return int(self.reason is not None)

    def run(self, query):
        if self.reason is not None:
            return None, {"status": "incomplete", "exact": False, "reason": self.reason}
        try:
            result = query()
        except sqlite3.OperationalError as exc:
            if str(exc) != "interrupted" or self.reason is None:
                raise
            return None, {"status": "incomplete", "exact": False, "reason": self.reason}
        if time.monotonic() >= self.deadline:
            self.reason = "deadline"
            return None, {"status": "incomplete", "exact": False, "reason": self.reason}
        return result, {"status": "complete", "exact": True}


def _complete():
    return {"status": "complete", "exact": True}


def _policy_unknown_overview(repo, reason, *, max_bytes):
    """Status-only response: an untrusted/oversized policy receipt gates source probes."""
    incomplete = {"status": "incomplete", "exact": False, "reason": reason}
    out = {
        "version": "project-overview-v2",
        "repository": repo["path"],
        "indexed_revision": repo["revision"],
        "indexed_counts": {"files": None, "symbols": None, "modules": None},
        "aggregate_status": {
            "exclusion_policy": incomplete,
            "source_evidence": incomplete,
        },
        "languages": [],
        "graph": {
            "total": None,
            "resolved": None,
            "unresolved": None,
            "basis": "indexed_structural_edges",
            "completeness_claimed": False,
            "coverage_by_language_edge_kind": None,
            "coverage_row_limit": MAX_GRAPH_COVERAGE_ROWS,
            "coverage_truncated": None,
            "unresolved_diagnostics": {
                "version": "unresolved-diagnostics-v1",
                "status": "incomplete",
                "reason": reason,
                "categories": [],
                "diagnosed_count": None,
                "full_resolution_claim": False,
            },
        },
        "modules": [],
        "freshness": {
            "head_revision": None,
            "revision_stale": None,
            "exhaustive": False,
            "sampled_files": None,
            "stale_sampled_files": None,
        },
        "aggregate_status_all_complete": False,
        "truncated": True,
        "limitations": [
            "Policy receipt is unavailable; source files and indexed paths were not probed.",
            "Null aggregate means incomplete, not zero.",
            "Graph completeness is not claimed.",
        ],
    }
    if max_bytes > 2000:
        out["parse_outcome_metadata"] = {
            "status": "size_limited" if "size_limited" in reason else "unavailable",
            "max_bytes": MAX_PARSE_OUTCOME_METADATA_BYTES,
        }
    if len(json.dumps(out).encode("utf-8")) > max_bytes:
        raise ValueError("incomplete policy status exceeds max_bytes")
    return out


def project_overview(tools, repository, limit=10, max_bytes=6000):
    """Return scoped project aggregates under shared SQL-work and time budgets."""
    if type(limit) is not int or not 1 <= limit <= 30:
        raise ValueError('limit must be an integer between 1 and 30')
    if type(max_bytes) is not int or not 1500 <= max_bytes <= 50000:
        raise ValueError('max_bytes must be an integer between 1500 and 50000')
    # An overview is a bounded status read. It can describe an unknown policy
    # receipt as incomplete without authorizing any parser or index reuse.
    repo = tools.repository(repository, require_current_policy=False)
    index = tools.index
    budget = _AggregateBudget()
    aggregate_status = {}
    with index._conn(write=False) as db:
        rid = repo['id']
        db.set_progress_handler(budget.progress, 100)
        try:
            parser_snapshot, aggregate_status['parse_outcomes'] = budget.run(
                lambda: db.execute('''SELECT backend,
                    CASE WHEN length(CAST(snapshot AS BLOB))<=? THEN snapshot END AS snapshot,
                    length(CAST(snapshot AS BLOB)) AS snapshot_bytes,
                    CASE WHEN length(CAST(snapshot AS BLOB))<=? THEN
                         CASE WHEN json_valid(snapshot)
                              THEN json_extract(snapshot,'$.version') END END AS manifest_version,
                    CASE WHEN length(CAST(snapshot AS BLOB))<=? THEN
                         CASE WHEN json_valid(snapshot)
                              THEN json_extract(snapshot,'$.exclusion_policy') END END AS exclusion_policy,
                    CASE WHEN length(CAST(snapshot AS BLOB))<=? THEN
                         CASE WHEN json_valid(snapshot)
                              THEN json_extract(snapshot,'$.module_cycles') END END AS module_cycles,
                    CASE WHEN snapshot IS NULL THEN 1
                         WHEN length(CAST(snapshot AS BLOB))>? THEN 1
                         WHEN json_valid(snapshot)=0 THEN 0 ELSE 1 END AS snapshot_json_valid
                    FROM code_upstream_backends WHERE repository_id=?''',
                    (MAX_PARSE_OUTCOME_METADATA_BYTES, MAX_PARSE_OUTCOME_METADATA_BYTES,
                     MAX_PARSE_OUTCOME_METADATA_BYTES, MAX_PARSE_OUTCOME_METADATA_BYTES,
                     MAX_PARSE_OUTCOME_METADATA_BYTES,
                     rid)).fetchone())
            if parser_snapshot is None:
                return _policy_unknown_overview(
                    repo, "policy_receipt_unavailable", max_bytes=max_bytes
                )
            if parser_snapshot['snapshot_bytes'] is None:
                return _policy_unknown_overview(
                    repo, "policy_receipt_unavailable", max_bytes=max_bytes
                )
            if parser_snapshot['snapshot_bytes'] > MAX_PARSE_OUTCOME_METADATA_BYTES:
                return _policy_unknown_overview(
                    repo, "policy_receipt_size_limited", max_bytes=max_bytes
                )
            policy_receipt = index._exclusion_policy_status_from_sql(
                parser_snapshot['manifest_version'], parser_snapshot['exclusion_policy'],
                parser_snapshot['snapshot_json_valid'])
            if policy_receipt['refresh_required']:
                if policy_receipt['refresh_reason'] in {
                    'exclusion_policy_changed', 'policy_receipt_missing'
                }:
                    from palimpsest.code_index import ExclusionPolicyRefreshRequired
                    raise ExclusionPolicyRefreshRequired()
                return _policy_unknown_overview(
                    repo, "policy_receipt_unknown", max_bytes=max_bytes
                )
            coverage = policy_receipt.get('indexed_coverage')
            policy_status = (_complete() if coverage is not None and coverage.get('partial') is False
                             else {'status': 'incomplete', 'exact': False,
                                   'reason': 'policy_coverage_incomplete'})
            if policy_status['status'] != 'complete':
                aggregate_status['exclusion_policy'] = policy_status
            files_row, aggregate_status['files'] = budget.run(
                lambda: db.execute('SELECT count(*) FROM code_files WHERE repository_id=?', (rid,)).fetchone())
            counts, aggregate_status['symbols_modules'] = budget.run(
                lambda: db.execute("SELECT count(*), coalesce(sum(kind='module'),0) FROM code_symbols WHERE repository_id=?", (rid,)).fetchone())
            # Reserve shared SQL work for bounded, hash-checked file evidence
            # before optional graph aggregates that can be expensive on large
            # repositories. Each later aggregate still reports its own refusal.
            package_row, aggregate_status['package_declaration'] = budget.run(
                lambda: db.execute("SELECT * FROM code_files WHERE repository_id=? AND path='package.json'",
                                   (rid,)).fetchone())
            if package_row is None and aggregate_status['package_declaration']['status'] == 'complete':
                del aggregate_status['package_declaration']
            citation_files, aggregate_status['citations'] = budget.run(
                lambda: db.execute('''SELECT f.* FROM code_files f WHERE f.repository_id=?
                    ORDER BY f.path LIMIT ?''', (rid, limit)).fetchall())
            rows = None
            if citation_files is not None:
                file_ids = [row['id'] for row in citation_files]
                if file_ids:
                    placeholders = ','.join('?' for _ in file_ids)
                    symbol_counts, aggregate_status['citations'] = budget.run(
                        lambda: db.execute(
                            f'''SELECT file_id,count(*) FROM code_symbols
                                WHERE repository_id=? AND file_id IN ({placeholders})
                                GROUP BY file_id''', (rid, *file_ids)).fetchall())
                else:
                    symbol_counts = []
                if symbol_counts is not None:
                    count_by_file = {row['file_id']: row[1] for row in symbol_counts}
                    rows = [{**dict(row), 'symbol_count': count_by_file.get(row['id'], 0)}
                            for row in citation_files]
            graph_rows, aggregate_status['graph'] = budget.run(
                lambda: db.execute('SELECT resolution,count(*) FROM code_edges WHERE repository_id=? GROUP BY resolution', (rid,)).fetchall())
            language_rows, aggregate_status['languages'] = budget.run(
                lambda: db.execute("SELECT coalesce(nullif(language,''),'unclassified'),count(*) FROM code_files WHERE repository_id=? GROUP BY coalesce(nullif(language,''),'unclassified') ORDER BY 1 LIMIT 31", (rid,)).fetchall())
            coverage_rows, aggregate_status['graph_coverage'] = budget.run(
                lambda: db.execute('''SELECT coalesce(nullif(f.language,''),'unclassified') AS language,
                    coalesce(nullif(e.kind,''),'unknown') AS edge_kind,
                    count(*) AS total,
                    sum(CASE WHEN e.resolution='resolved' THEN 1 ELSE 0 END) AS resolved
                    FROM code_edges e LEFT JOIN code_files f
                      ON f.id=e.file_id AND f.repository_id=e.repository_id
                    WHERE e.repository_id=?
                    GROUP BY coalesce(nullif(f.language,''),'unclassified'),
                             coalesce(nullif(e.kind,''),'unknown')
                    ORDER BY language,edge_kind LIMIT ?''',
                    (rid, MAX_GRAPH_COVERAGE_ROWS + 1)).fetchall())
            diagnostic_rows, aggregate_status['unresolved_diagnostics'] = budget.run(
                lambda: db.execute('''SELECT e.target_name,e.kind,e.line,f.path,f.hash,f.revision,
                    CASE WHEN instr(e.target_name,'.')=0 AND instr(e.target_name,'/')=0
                              AND e.target_name<>''
                         THEN (SELECT count(DISTINCT s.id) FROM code_symbols s
                               WHERE s.repository_id=e.repository_id AND s.name=e.target_name)
                         ELSE 0 END AS same_name_candidates
                    FROM code_edges e LEFT JOIN code_files f ON f.id=e.file_id
                      AND f.repository_id=e.repository_id
                    WHERE e.repository_id=? AND e.resolution<>'resolved'
                    ORDER BY f.path,e.line,e.target_name,e.kind,e.id LIMIT ?''',
                    (rid, MAX_UNRESOLVED_DIAGNOSTIC_EDGES + 1)).fetchall())
        finally:
            db.set_progress_handler(None, 0)
    files = files_row[0] if files_row is not None else None
    symbols = counts[0] if counts is not None else None
    module_count = counts[1] if counts is not None else None
    graph = dict(graph_rows) if graph_rows is not None else None
    coverage_truncated = (None if coverage_rows is None
                          else len(coverage_rows) > MAX_GRAPH_COVERAGE_ROWS)
    coverage = ([{'language': row['language'], 'edge_kind': row['edge_kind'],
                  'total': row['total'], 'resolved': row['resolved'],
                  'unresolved': row['total'] - row['resolved']}
                 for row in coverage_rows[:MAX_GRAPH_COVERAGE_ROWS]]
                if coverage_rows is not None else None)
    languages = ([{'language': r[0], 'files': r[1]} for r in language_rows]
                 if language_rows is not None else [])
    if rows is None:
        rows = []
    from palimpsest.code_index import _exclusion_reason
    # The repository-level receipt is checked before these bounded queries.
    # Keep a per-path defense at the evidence boundary as well, so an indexed
    # row that is excluded by the current policy can never be read or cited.
    rows = [row for row in rows if _exclusion_reason(row['path']) is None]
    if diagnostic_rows is not None and any(
        row['path'] is not None and _exclusion_reason(row['path']) is not None
        for row in diagnostic_rows
    ):
        diagnostic_rows = None
        aggregate_status['unresolved_diagnostics'] = {
            'status': 'incomplete', 'exact': False, 'reason': 'policy_path_excluded'
        }
    if package_row is not None and _exclusion_reason(package_row['path']) is not None:
        package_row = None
        aggregate_status['package_declaration'] = {
            'status': 'incomplete', 'exact': False, 'reason': 'policy_path_excluded'
        }
    from palimpsest.parser_identity import read_file_outcomes
    file_outcomes = read_file_outcomes(dict(parser_snapshot) if parser_snapshot else None)
    from palimpsest.module_cycles import load_module_cycle_summary
    if isinstance(parser_snapshot['module_cycles'], str):
        try:
            module_cycles = load_module_cycle_summary(json.loads(parser_snapshot['module_cycles']))
        except (ValueError, TypeError, RecursionError):
            module_cycles = load_module_cycle_summary(None)
    else:
        module_cycles = load_module_cycle_summary(None)
        module_cycles['reason'] = 'not_recorded'
    if policy_status['status'] != 'complete' and module_cycles['status'] == 'complete':
        module_cycles.update(
            status='incomplete', reason=policy_status['reason'], cycle_count_exact=False
        )
    if module_cycles['status'] != 'complete':
        aggregate_status['module_cycles'] = {
            'status': 'incomplete', 'exact': False,
            'reason': module_cycles['reason'],
        }
    else:
        aggregate_status['module_cycles'] = _complete()
    parse_metadata_state = 'available'
    if parser_snapshot is None:
        parse_metadata_state = 'unavailable'
    elif parser_snapshot['snapshot'] is None:
        parse_metadata_state = 'size_limited'
    # Unknown/stale receipts return before indexed paths or source probes.
    # Known-current partial coverage remains explicitly incomplete while
    # evidence from individually eligible indexed files remains usable.
    modules = []
    stale = 0
    computed = set()
    missing = {}
    import_probes = 0
    external = {}
    declarations = {}
    declaration_citation = None
    syntax_bytes_remaining = MAX_SYNTAX_BYTES
    if package_row is not None:
        manifest = index._read_source(repo['path'], 'package.json')
        if (manifest is not None and len(manifest) <= syntax_bytes_remaining
                and hashlib.sha256(manifest).hexdigest() == package_row['hash']):
            syntax_bytes_remaining -= len(manifest)
            declarations = declared_packages(manifest, deadline=budget.deadline)
            declaration_citation = {'file_path': 'package.json', 'line_start': 1,
                                    'indexed_revision': package_row['revision'],
                                    'content_hash': package_row['hash'], 'grounded': True}
    for row in rows:
        data = index._read_source(repo['path'], row['path'])
        if data is None or hashlib.sha256(data).hexdigest() != row['hash']:
            stale += 1
            continue
        if row['language'] in {'javascript', 'typescript'} and len(data) <= syntax_bytes_remaining:
            syntax_bytes_remaining -= len(data)
            calls, imports, packages = syntax_details(
                data, row['path'], row['language'], deadline=budget.deadline)
            computed.update((row['path'], line, target) for line, target in calls)
            # Nested package contexts deliberately abstain in this bounded slice.
            if '/' not in row['path']:
                for line, target in packages:
                    name = package_name(target)
                    if name in declarations:
                        external[(row['path'], line, target)] = {
                            'package_name': name, 'dependency_section': declarations[name],
                            'declaration_citation': declaration_citation}
            for line, target in sorted(imports):
                if import_probes >= MAX_UNRESOLVED_DIAGNOSTIC_EDGES:
                    break
                import_probes += 1
                absent = exact_import_missing(repo['path'], row['path'], target,
                                              deadline=budget.deadline)
                if absent is not None:
                    missing[(row['path'], line, target)] = absent
        parse_record = file_outcomes.get(row['path'])
        parse_outcome = (parse_record['outcome'] if parse_record
                         and parse_record['content_hash'] == row['hash'] else 'not_recorded')
        modules.append({'file_path': row['path'], 'language': row['language'],
                        'symbol_count': row['symbol_count'], 'line_start': 1,
                        'indexed_revision': row['revision'], 'content_hash': row['hash'],
                        'grounded': True})
        if max_bytes > 2000:
            modules[-1]['parse_outcome'] = parse_outcome
    unresolved_diagnostics = _build_unresolved_diagnostics(
        diagnostic_rows, aggregate_status['unresolved_diagnostics'], modules, computed, missing, external)
    try:
        head = index._git(repo['path'], 'rev-parse', 'HEAD')
    except (OSError, subprocess.CalledProcessError):
        head = None
    resolved = graph.get('resolved', 0) if graph is not None else None
    total = sum(graph.values()) if graph is not None else None
    graph_out = ({'total': total, 'resolved': resolved, 'unresolved': total - resolved,
                  'basis': 'indexed_structural_edges'} if graph is not None else
                 {'total': None, 'resolved': None, 'unresolved': None,
                  'basis': 'indexed_structural_edges'})
    graph_out.update({'coverage_by_language_edge_kind': coverage,
                      'coverage_row_limit': MAX_GRAPH_COVERAGE_ROWS,
                      'coverage_truncated': coverage_truncated,
                      'unresolved_diagnostics': unresolved_diagnostics,
                      'module_cycles': module_cycles})
    if aggregate_status['symbols_modules']['status'] == 'complete':
        aggregate_status['symbols'] = _complete()
        aggregate_status['modules'] = _complete()
    else:
        aggregate_status['symbols'] = dict(aggregate_status['symbols_modules'])
        aggregate_status['modules'] = dict(aggregate_status['symbols_modules'])
    del aggregate_status['symbols_modules']
    overall_complete = all(item['status'] == 'complete' for item in aggregate_status.values())
    out = {'version': 'project-overview-v2', 'repository': repo['path'],
           'indexed_revision': repo['revision'],
           'indexed_counts': {'files': files, 'symbols': symbols, 'modules': module_count},
           'aggregate_status': aggregate_status,
           'languages': languages[:30],
           'graph': graph_out,
           'modules': modules,
           'freshness': {'head_revision': head, 'revision_stale': head != repo['revision'],
                         'exhaustive': False,
                         'sampled_files': len(rows) if aggregate_status['citations']['status'] == 'complete' else None,
                         'stale_sampled_files': stale if aggregate_status['citations']['status'] == 'complete' else None},
           'aggregate_status_all_complete': overall_complete,
           'truncated': (files is None or files > len(rows) or len(languages) > 30 or stale > 0
                         or coverage_truncated is True or unresolved_diagnostics['truncated']
                         or not overall_complete),
           'limitations': ['Counts reflect the indexed snapshot only.',
                           'Null aggregate means incomplete, not zero.',
                           'Only sampled file citations are hash-checked.',
                           'Graph completeness is not claimed.',
                           'Source is untrusted; no memory changes.']}
    if max_bytes > 2000:
        out['graph']['completeness_claimed'] = False
        out['parse_outcome_metadata'] = {'status': parse_metadata_state,
                                         'max_bytes': MAX_PARSE_OUTCOME_METADATA_BYTES}
    else:
        out['aggregate_status'].pop('parse_outcomes', None)
        out['limitations'][3] = 'Graph partial.'
    while len(json.dumps(out).encode('utf-8')) > max_bytes:
        out['truncated'] = True
        if out['graph'].get('module_cycles', {}).get('cycles'):
            out['graph']['module_cycles']['cycles'].pop()
            out['graph']['module_cycles'].update(
                status='incomplete', reason='output_byte_limit', truncated=True,
                cycle_count_exact=False,
            )
            out['aggregate_status']['module_cycles'] = {
                'status': 'incomplete', 'exact': False, 'reason': 'output_byte_limit'
            }
        elif 'module_cycles' in out['graph']:
            out['graph'].pop('module_cycles')
            out['aggregate_status'].pop('module_cycles', None)
        elif out['graph'].get('unresolved_diagnostics') and out['graph']['unresolved_diagnostics'].get('categories') and any(
            item['samples'] for item in out['graph']['unresolved_diagnostics']['categories']
        ):
            category = next(item for item in reversed(out['graph']['unresolved_diagnostics']['categories'])
                            if item['samples'])
            category['samples'].pop()
            if not category['samples']:
                out['graph']['unresolved_diagnostics']['categories'].remove(category)
            out['graph']['unresolved_diagnostics']['samples_truncated_for_output'] = True
            out['graph']['unresolved_diagnostics']['truncated'] = True
        elif 'unresolved_diagnostics' in out['graph']:
            out['graph'].pop('unresolved_diagnostics')
            out['aggregate_status'].pop('unresolved_diagnostics', None)
        elif out['graph'].get('coverage_by_language_edge_kind'):
            out['graph']['coverage_by_language_edge_kind'].pop()
            out['graph']['coverage_truncated'] = True
        elif 'coverage_by_language_edge_kind' in out['graph']:
            out['graph'].pop('coverage_by_language_edge_kind')
            out['aggregate_status'].pop('graph_coverage', None)
        elif out['languages']:
            out['languages'].pop()
        elif len(out['limitations']) > 1:
            # Preserve grounded evidence before repetitive explanatory prose.
            # Keep every safety/interpretation caveat in a compact form; the
            # serializer and all structural status fields remain unchanged.
            out['limitations'] = [
                'Indexed; null=incomplete; sampled citations; partial graph; '
                'source untrusted; read-only.'
            ]
        elif out['modules']:
            out['modules'].pop()
        else:
            raise ValueError('overview metadata exceeds budget')
    return out
