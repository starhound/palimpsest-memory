"""Bounded repository-scoped coding context. Source is evidence, never instructions."""
import hashlib, json, os, re, sqlite3, subprocess, time
from pathlib import Path

class CodingTools:
    def __init__(self, service):
        self.service=service; self.index=service.code_index
    def repository(self, repository, budget=None, require_current_policy=True):
        root=Path(repository).resolve()
        if budget is not None:
            budget.check('sql_or_validation')
        policy_columns = f",{self.index._snapshot_policy_sql()}" if require_current_policy else ""
        with self.index._conn(budget=budget) as db:
            row=db.execute(f"SELECT r.*{policy_columns} FROM code_repositories r JOIN code_repository_scopes s ON s.repository_id=r.id LEFT JOIN code_upstream_backends b ON b.repository_id=r.id WHERE r.path=? AND s.namespace=? AND s.workspace=?",(str(root),self.service.store.namespace,self.service.store.workspace)).fetchone()
        if budget is not None:
            budget.check('sql_or_validation')
        if not row: raise ValueError("repository must be explicitly indexed in this service")
        if require_current_policy:
            policy = self.index._exclusion_policy_status_from_sql(
                row['manifest_version'], row['exclusion_policy'], row['snapshot_json_valid']
            )
            if policy['refresh_required']:
                from .code_index import ExclusionPolicyRefreshRequired
                raise ExclusionPolicyRefreshRequired()
        result = dict(row)
        for key in ('manifest_version', 'exclusion_policy', 'snapshot_json_valid'):
            result.pop(key, None)
        return result
    def source(self, repo, row):
        data=self.index._read_source(repo['path'],row['path'])
        if data is None or hashlib.sha256(data).hexdigest()!=row['hash']: return None
        return self.index._safe_text(data)
    def freshness(self, repository):
        repo=self.repository(repository)
        with self.index._conn() as db:
            rows=db.execute("SELECT * FROM code_files WHERE repository_id=?",(repo['id'],)).fetchall()
        stale=[row['path'] for row in rows if self.source(repo,row) is None]
        head=self.index._git(repo['path'],'rev-parse','HEAD')
        raw=subprocess.check_output(['git','-C',repo['path'],'status','--porcelain','-z'],timeout=10).decode('utf-8','replace')
        return {'indexed_revision':repo['revision'],'head_revision':head,'revision_stale':head!=repo['revision'],'stale_files':stale[:100],'stale_count':len(stale),'dirty':bool(raw),'dirty_entries':raw.split('\0')[:100] if raw else [],'exhaustive':True,'policy':'refresh_on_access' if os.environ.get('PALIMPSEST_CODE_AUTO_REFRESH')=='1' else 'explicit_refresh'}
    def refresh(self, repository):
        from .code_index import _IngestionBudget
        budget=_IngestionBudget(self.index.INGESTION_TIMEOUT)
        repo=self.repository(repository,budget=budget,require_current_policy=False)
        result=self.index._index_with_budget(repo['path'],budget)
        result['freshness']=self.freshness(repo['path'])
        return result

    def incoming_calls(self, repository, symbol_id, snapshot=None, depth=2, limit=20, offset=0, max_bytes=12000):
        """Return a bounded, hash-checked incoming call graph for one indexed symbol."""
        bounds = {'symbol_id': (symbol_id, 1, 2**63 - 1), 'depth': (depth, 1, 5),
                  'limit': (limit, 1, 30), 'offset': (offset, 0, 500),
                  'max_bytes': (max_bytes, 2000, 30000)}
        for name, (value, minimum, maximum) in bounds.items():
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f'{name} must be an integer between {minimum} and {maximum}')
        if snapshot is not None and (not isinstance(snapshot, str) or not snapshot or len(snapshot) > 300):
            raise ValueError('snapshot must be bounded text')
        if offset and snapshot is None:
            raise ValueError('snapshot is required when continuing a page')
        repo = self.repository(repository)
        max_edges, max_nodes, fan_in = 500, 100, 50
        deadline = time.monotonic() + 0.5
        progress_steps = [0]
        visited = set()
        all_edges = []
        stale_withheld = 0
        partial = False
        partial_reasons = set()
        with self.index._conn(write=False) as db:
            symbol = db.execute('''SELECT s.*,f.path,f.hash,f.revision file_revision
                FROM code_symbols s JOIN code_files f ON f.id=s.file_id
                WHERE s.id=? AND s.repository_id=?''', (symbol_id, repo['id'])).fetchone()
            if symbol is None:
                raise ValueError('symbol_id is not indexed in the selected repository')
            snapshot_id = f"{repo['revision']}:{repo['last_indexed']}"
            if snapshot is not None and snapshot != snapshot_id:
                raise ValueError('indexed snapshot changed; restart traversal from the first page')
            if symbol['file_revision'] != repo['revision'] or self.source(repo, symbol) is None:
                raise ValueError('target symbol source is stale; refresh the repository before traversal')
            target = {'symbol_id': symbol['id'], 'name': symbol['name'],
                      'qualified_name': symbol['qualified_name'], 'file_path': symbol['path'],
                      'line': symbol['line'], 'content_hash': symbol['hash'],
                      'indexed_revision': symbol['file_revision']}
            source_cache = {}

            def current_file(row):
                key = (row['path'], row['hash'], row['file_revision'])
                if key not in source_cache:
                    data = self.index._read_source(repo['path'], row['path'])
                    source_cache[key] = (row['file_revision'] == repo['revision'] and data is not None
                                         and hashlib.sha256(data).hexdigest() == row['hash'])
                return source_cache[key]

            frontier = [symbol_id]
            def progress():
                progress_steps[0] += 100
                return int(progress_steps[0] >= 100_000 or time.monotonic() >= deadline)
            db.set_progress_handler(progress, 100)
            try:
                for level in range(1, depth + 1):
                    if not frontier:
                        break
                    next_frontier = set()
                    for target_id in sorted(frontier):
                        if time.monotonic() >= deadline:
                            partial = True
                            partial_reasons.add('deadline')
                            break
                        if len(visited) >= max_nodes or len(all_edges) >= max_edges:
                            partial = True
                            partial_reasons.add('node_limit' if len(visited) >= max_nodes else 'edge_limit')
                            break
                        visited.add(target_id)
                        rows = db.execute('''SELECT e.id,e.source_symbol_id,e.target_name,e.kind,e.line,
                                f.path,f.hash,f.revision file_revision,
                                s.name caller_name,s.qualified_name caller_qualified_name,
                                sf.path caller_path,sf.hash caller_hash,sf.revision caller_revision
                            FROM code_edges e JOIN code_files f ON f.id=e.file_id
                            LEFT JOIN code_symbols s ON s.id=e.source_symbol_id AND s.repository_id=e.repository_id
                            LEFT JOIN code_files sf ON sf.id=s.file_id
                            WHERE e.repository_id=? AND e.resolution='resolved' AND e.kind='call'
                              AND e.resolved_symbol_id=?
                            ORDER BY f.path,e.line,e.id LIMIT ?''',
                            (repo['id'], target_id, fan_in + 1)).fetchall()
                        if len(rows) > fan_in:
                            partial = True
                            partial_reasons.add('fan_in_limit')
                            rows = rows[:fan_in]
                        for row in rows:
                            if time.monotonic() >= deadline:
                                partial = True
                                partial_reasons.add('deadline')
                                break
                            if len(all_edges) >= max_edges:
                                partial = True
                                partial_reasons.add('edge_limit')
                                break
                            if not current_file(row):
                                stale_withheld += 1
                                partial = True
                                partial_reasons.add('stale_sources')
                                continue
                            if row['source_symbol_id'] is not None:
                                if row['caller_path'] is None or not current_file({
                                    'path': row['caller_path'], 'hash': row['caller_hash'],
                                    'file_revision': row['caller_revision']}):
                                    stale_withheld += 1
                                    partial = True
                                    partial_reasons.add('stale_sources')
                                    continue
                                next_frontier.add(row['source_symbol_id'])
                            all_edges.append({'depth': level, 'edge_id': row['id'],
                                'caller_symbol_id': row['source_symbol_id'],
                                'caller': row['caller_qualified_name'] or row['caller_name'],
                                'target_symbol_id': target_id, 'target_name': row['target_name'],
                                'kind': row['kind'], 'citation': {'file_path': row['path'],
                                    'line': row['line'], 'content_hash': row['hash'],
                                    'indexed_revision': row['file_revision']}})
                    frontier = sorted(next_frontier - visited)
                    if partial:
                        break
                if time.monotonic() >= deadline or progress_steps[0] >= 100_000:
                    partial = True
                    partial_reasons.add('deadline' if time.monotonic() >= deadline else 'sql_step_limit')
                unresolved = db.execute('''SELECT e.id,e.target_name,e.line,f.path,f.hash,f.revision file_revision
                    FROM code_edges e JOIN code_files f ON f.id=e.file_id
                    WHERE e.repository_id=? AND e.resolution='unresolved' AND e.target_name IN (?,?)
                    ORDER BY f.path,e.line,e.id LIMIT 51''',
                    (repo['id'], symbol['qualified_name'], symbol['name'])).fetchall()
            except sqlite3.OperationalError as exc:
                if str(exc) != 'interrupted' or (time.monotonic() < deadline and progress_steps[0] < 100_000):
                    raise
                partial = True
                partial_reasons.add('deadline' if time.monotonic() >= deadline else 'sql_step_limit')
                unresolved = []
            finally:
                db.set_progress_handler(None, 0)
        unresolved_refs = []
        for row in unresolved:
            if current_file(row):
                unresolved_refs.append({'target_name': row['target_name'], 'citation': {
                    'file_path': row['path'], 'line': row['line'], 'content_hash': row['hash'],
                    'indexed_revision': row['file_revision']}})
            else:
                stale_withheld += 1
                partial = True
                partial_reasons.add('stale_sources')
        if len(unresolved) > 50:
            partial = True
            partial_reasons.add('unresolved_limit')
        deduped = {}
        for item in all_edges:
            key = (item['depth'], item['citation']['file_path'], item['citation']['line'],
                   item['caller_symbol_id'], item['target_symbol_id'], item['kind'])
            deduped.setdefault(key, item)
        all_edges = sorted(deduped.values(), key=lambda item: (
            item['depth'], item['citation']['file_path'], item['citation']['line'], item['edge_id']))
        page = all_edges[offset:offset + limit]
        out = {'version': 'code-incoming-calls-v1', 'repository': repo['path'],
            'indexed_revision': repo['revision'], 'snapshot_id': snapshot_id,
            'target': target, 'depth': depth,
            'offset': offset, 'results': page, 'unresolved_refs': unresolved_refs[:50],
            'stale_withheld': stale_withheld, 'partial': partial, 'partial_reasons': sorted(partial_reasons),
            'truncated': partial,
            'next_offset': None,
            'limitations': ['Only recorded resolved call edges are traversed.',
                'Unresolved same-name references are observations, not callers.',
                'Traversal does not establish compiler semantics, runtime behavior or coverage.']}
        while True:
            next_offset = offset + len(out['results'])
            has_more = next_offset < len(all_edges)
            out['next_offset'] = next_offset if has_more else None
            out['truncated'] = out['partial'] or has_more
            if len(json.dumps(out).encode()) <= max_bytes:
                break
            out['partial'] = True
            out['truncated'] = True
            out['partial_reasons'] = sorted(set(out['partial_reasons']) | {'response_byte_limit'})
            if out['results']:
                out['results'].pop()
            elif out['unresolved_refs']:
                out['unresolved_refs'].pop()
            else:
                raise ValueError('traversal metadata exceeds max_bytes')
        if offset < len(all_edges) and not out['results']:
            raise ValueError('one call edge exceeds max_bytes; increase the response budget')
        return out

    def outgoing_dependencies(self, repository, symbol_id, kinds, snapshot=None,
                              depth=2, limit=20, offset=0, max_bytes=12000):
        """Return bounded outgoing resolved edges and unresolved refs separately."""
        bounds = {'symbol_id': (symbol_id, 1, 2**63 - 1), 'depth': (depth, 1, 5),
                  'limit': (limit, 1, 30), 'offset': (offset, 0, 500),
                  'max_bytes': (max_bytes, 2000, 30000)}
        for name, (value, minimum, maximum) in bounds.items():
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f'{name} must be an integer between {minimum} and {maximum}')
        allowed_kinds = {'call', 'import', 'reference', 'base', 'decorator'}
        if (not isinstance(kinds, list) or not 1 <= len(kinds) <= len(allowed_kinds)
                or any(not isinstance(kind, str) or kind not in allowed_kinds for kind in kinds)
                or len(set(kinds)) != len(kinds)):
            raise ValueError('kinds must be a nonempty list of unique call, import, reference, base, or decorator values')
        if snapshot is not None and (not isinstance(snapshot, str) or not snapshot or len(snapshot) > 300):
            raise ValueError('snapshot must be bounded text')
        if offset and snapshot is None:
            raise ValueError('snapshot is required when continuing a page')
        repo = self.repository(repository)
        max_edges, max_nodes, fan_out = 500, 100, 50
        deadline = time.monotonic() + 0.5
        progress_steps = [0]
        visited = set()
        all_edges = []
        unresolved_refs = []
        stale_withheld = 0
        partial = False
        partial_reasons = set()
        with self.index._conn(write=False) as db:
            symbol = db.execute('''SELECT s.*,f.path,f.hash,f.revision file_revision
                FROM code_symbols s JOIN code_files f ON f.id=s.file_id
                WHERE s.id=? AND s.repository_id=?''', (symbol_id, repo['id'])).fetchone()
            if symbol is None:
                raise ValueError('symbol_id is not indexed in the selected repository')
            snapshot_id = f"{repo['revision']}:{repo['last_indexed']}"
            if snapshot is not None and snapshot != snapshot_id:
                raise ValueError('indexed snapshot changed; restart traversal from the first page')
            if symbol['file_revision'] != repo['revision'] or self.source(repo, symbol) is None:
                raise ValueError('selected symbol source is stale; refresh the repository before traversal')
            source_symbol = {'symbol_id': symbol['id'], 'name': symbol['name'],
                'qualified_name': symbol['qualified_name'], 'file_path': symbol['path'],
                'line': symbol['line'], 'content_hash': symbol['hash'],
                'indexed_revision': symbol['file_revision']}
            source_cache = {}

            def current_file(row):
                key = (row['path'], row['hash'], row['file_revision'])
                if key not in source_cache:
                    data = self.index._read_source(repo['path'], row['path'])
                    source_cache[key] = (row['file_revision'] == repo['revision'] and data is not None
                                         and hashlib.sha256(data).hexdigest() == row['hash'])
                return source_cache[key]

            marks = ','.join('?' for _ in kinds)
            frontier = [symbol_id]
            def progress():
                progress_steps[0] += 100
                return int(progress_steps[0] >= 100_000 or time.monotonic() >= deadline)
            db.set_progress_handler(progress, 100)
            try:
                for level in range(1, depth + 1):
                    if not frontier:
                        break
                    next_frontier = set()
                    for source_id in sorted(frontier):
                        if time.monotonic() >= deadline:
                            partial = True
                            partial_reasons.add('deadline')
                            break
                        if len(visited) >= max_nodes or len(all_edges) >= max_edges:
                            partial = True
                            partial_reasons.add('node_limit' if len(visited) >= max_nodes else 'edge_limit')
                            break
                        visited.add(source_id)
                        rows = db.execute(f'''SELECT e.id,e.source_symbol_id,e.resolved_symbol_id,e.target_name,e.kind,e.line,
                                f.path,f.hash,f.revision file_revision,t.name target_name_value,
                                t.qualified_name target_qualified_name,t.kind target_kind,tf.path target_path,
                                tf.hash target_hash,tf.revision target_revision,
                                s.name source_name,s.qualified_name source_qualified_name,s.kind source_kind,
                                sf.path source_path,sf.hash source_hash,sf.revision source_revision
                            FROM code_edges e JOIN code_files f ON f.id=e.file_id
                            JOIN code_symbols t ON t.id=e.resolved_symbol_id AND t.repository_id=e.repository_id
                            JOIN code_files tf ON tf.id=t.file_id
                            JOIN code_symbols s ON s.id=e.source_symbol_id AND s.repository_id=e.repository_id
                            JOIN code_files sf ON sf.id=s.file_id
                            WHERE e.repository_id=? AND e.source_symbol_id=?
                              AND e.resolution='resolved' AND e.kind IN ({marks})
                            ORDER BY f.path,e.line,e.id LIMIT ?''',
                            [repo['id'], source_id, *kinds, fan_out + 1]).fetchall()
                        if len(rows) > fan_out:
                            partial = True
                            partial_reasons.add('fan_out_limit')
                            rows = rows[:fan_out]
                        unresolved = db.execute('''SELECT e.id,e.target_name,e.kind,e.line,
                                f.path,f.hash,f.revision file_revision,s.kind source_kind
                            FROM code_edges e JOIN code_files f ON f.id=e.file_id
                            LEFT JOIN code_symbols s ON s.id=e.source_symbol_id AND s.repository_id=e.repository_id
                            WHERE e.repository_id=? AND e.source_symbol_id=? AND e.resolution='unresolved'
                            ORDER BY f.path,e.line,e.id LIMIT 51''', (repo['id'], source_id)).fetchall()
                        for row in unresolved:
                            if time.monotonic() >= deadline:
                                partial = True
                                partial_reasons.add('deadline')
                                break
                            if len(unresolved_refs) >= 500:
                                partial = True
                                partial_reasons.add('unresolved_limit')
                                break
                            if not current_file(row):
                                stale_withheld += 1
                                partial = True
                                partial_reasons.add('stale_sources')
                                continue
                            unresolved_item = {'source_symbol_id': source_id,
                                'target_name': row['target_name'], 'kind': row['kind'],
                                'resolution': 'unresolved',
                                'citation': {'file_path': row['path'], 'line': row['line'],
                                    'content_hash': row['hash'], 'indexed_revision': row['file_revision']}}
                            if row['kind'] in {'base', 'base_unresolved', 'decorator',
                                               'decorator_unresolved', 'metaclass'}:
                                unresolved_item['source_kind'] = row['source_kind']
                            unresolved_refs.append(unresolved_item)
                        if len(unresolved) > 50:
                            partial = True
                            partial_reasons.add('unresolved_limit')
                        for row in rows:
                            if time.monotonic() >= deadline:
                                partial = True
                                partial_reasons.add('deadline')
                                break
                            if len(all_edges) >= max_edges:
                                partial = True
                                partial_reasons.add('edge_limit')
                                break
                            if (not current_file(row) or not current_file({'path': row['source_path'],
                                    'hash': row['source_hash'], 'file_revision': row['source_revision']})
                                    or not current_file({'path': row['target_path'],
                                    'hash': row['target_hash'], 'file_revision': row['target_revision']})):
                                stale_withheld += 1
                                partial = True
                                partial_reasons.add('stale_sources')
                                continue
                            next_frontier.add(row['resolved_symbol_id'])
                            source_evidence = {'symbol_id': row['source_symbol_id'],
                                'name': row['source_name'],
                                'qualified_name': row['source_qualified_name'],
                                'file_path': row['source_path'], 'content_hash': row['source_hash'],
                                'indexed_revision': row['source_revision']}
                            if row['kind'] in {'base', 'decorator'}:
                                source_evidence['kind'] = row['source_kind']
                            edge = {'depth': level, 'edge_id': row['id'],
                                'source_symbol_id': row['source_symbol_id'],
                                'source': source_evidence,
                                'target_symbol_id': row['resolved_symbol_id'],
                                'target': row['target_qualified_name'] or row['target_name_value'],
                                'target_name': row['target_name'], 'kind': row['kind'],
                                'target_kind': row['target_kind'],
                                'resolution': 'resolved', 'citation': {'file_path': row['path'],
                                    'line': row['line'], 'content_hash': row['hash'],
                                    'indexed_revision': row['file_revision']}}
                            if row['kind'] not in {'base', 'decorator'}:
                                edge.pop('target_kind')
                            all_edges.append(edge)
                    frontier = sorted(next_frontier - visited)
                    if partial:
                        break
                if time.monotonic() >= deadline or progress_steps[0] >= 100_000:
                    partial = True
                    partial_reasons.add('deadline' if time.monotonic() >= deadline else 'sql_step_limit')
            except sqlite3.OperationalError as exc:
                if str(exc) != 'interrupted' or (time.monotonic() < deadline and progress_steps[0] < 100_000):
                    raise
                partial = True
                partial_reasons.add('deadline' if time.monotonic() >= deadline else 'sql_step_limit')
            finally:
                db.set_progress_handler(None, 0)
        edge_keys = {}
        for item in all_edges:
            key = (item['depth'], item['citation']['file_path'], item['citation']['line'],
                   item['source_symbol_id'], item['target_symbol_id'], item['kind'])
            edge_keys.setdefault(key, item)
        all_edges = sorted(edge_keys.values(), key=lambda item: (
            item['depth'], item['citation']['file_path'], item['citation']['line'], item['edge_id']))
        unresolved_keys = {}
        for item in unresolved_refs:
            key = (item['source_symbol_id'], item['target_name'], item['citation']['file_path'], item['citation']['line'])
            unresolved_keys.setdefault(key, item)
        if len(unresolved_keys) > 50:
            partial = True
            partial_reasons.add('unresolved_limit')
        unresolved_refs = sorted(unresolved_keys.values(), key=lambda item: (
            item['citation']['file_path'], item['citation']['line'], item['target_name']))[:50]
        out = {'version': 'code-outgoing-dependencies-v1', 'repository': repo['path'],
            'indexed_revision': repo['revision'], 'snapshot_id': snapshot_id,
            'source': source_symbol, 'kinds': list(kinds), 'depth': depth, 'offset': offset,
            'results': all_edges[offset:offset + limit], 'unresolved_refs': unresolved_refs,
            'stale_withheld': stale_withheld, 'partial': partial,
            'partial_reasons': sorted(partial_reasons), 'next_offset': None,
            'limitations': ['Only selected recorded resolved edge kinds are traversed.',
                'Unresolved Python base/decorator/metaclass relations keep an explicit static relation kind; unresolved calls/imports/references may be coarsened.',
                'External-looking names are unresolved source references, not verified external packages.',
                'Traversal does not establish compiler resolution, runtime behavior or test coverage.']}
        while True:
            next_offset = offset + len(out['results'])
            has_more = next_offset < len(all_edges)
            out['next_offset'] = next_offset if has_more else None
            out['truncated'] = out['partial'] or has_more
            if len(json.dumps(out).encode()) <= max_bytes:
                if offset < len(all_edges) and not out['results']:
                    raise ValueError('one dependency edge exceeds max_bytes')
                break
            out['partial'] = True
            out['truncated'] = True
            out['partial_reasons'] = sorted(set(out['partial_reasons']) | {'response_byte_limit'})
            # Preserve forward progress when the final resolved edge fits
            # only after dropping optional unresolved references.
            if len(out['results']) == 1 and out['unresolved_refs']:
                out['unresolved_refs'].pop()
            elif out['results']:
                out['results'].pop()
            elif out['unresolved_refs']:
                out['unresolved_refs'].pop()
            else:
                raise ValueError('traversal metadata exceeds max_bytes')
        return out

    def task_context(self, repository, task, limit=10, max_bytes=12000, principal=None, detail="compact"):
        if detail not in {"compact","expanded"}: raise ValueError("detail must be compact or expanded")
        started=time.perf_counter()
        repo=self.repository(repository)
        # Authenticated read operations must not smuggle an indexing mutation
        # through an agent/viewer credential. Explicit code_refresh is authorized
        # separately; only legacy in-process callers retain the opt-in policy.
        auto_refresh=principal is None and os.environ.get('PALIMPSEST_CODE_AUTO_REFRESH')=='1'
        if auto_refresh:
            self.refresh(repository); repo=self.repository(repository)
        limit=max(1,min(int(limit),30)); budget=max(1500,min(int(max_bytes),50000))
        if detail=="compact": budget=min(budget,7000)
        if not isinstance(task,str) or len(task)>4000: raise ValueError('task must be bounded text')
        from .coding_search import candidates
        tick=time.perf_counter()
        # Native candidates only: the CodeGraph upstream ranker was retired in 0.6.0.
        rows=candidates(self.index,repo['id'],task)
        candidate_count=len(rows)
        candidate_ms=(time.perf_counter()-tick)*1000
        tick=time.perf_counter()
        ranked=[]
        cache={}
        def read_source(row):
            key=(row['path'],row['hash'])
            if key not in cache: cache[key]=self.source(repo,row)
            return cache[key]
        for row in rows[:max(40,limit*4)]:
            text=read_source(row)
            if text is None: continue
            start=max(1,row['line']); end=min(row['end_line'],start+(11 if detail=='compact' else 59))
            snippet='\n'.join(text.splitlines()[start-1:end])
            evidence={'repository_path':repo['path'],'file_path':row['path'],'line_start':start,'line_end':end,'snippet':snippet,'symbol':row['qualified_name'],'indexed_revision':row['revision'],'content_hash':row['hash'],'grounded':True,'score':row['score'],'reasons':row['reasons'][:6],'ranking_policy':row['ranking_policy'],'symbol_id':row['id']}
            ranked.append(evidence)
        ranked.sort(key=lambda e:(-e['score'],e['file_path'],e['line_start']))
        # Distinct files first, then nonoverlapping ranges; matching child beats its parent.
        selected=[]; deferred=[]; seen_files=set()
        for e in ranked:
            if e['file_path'] in seen_files: deferred.append(e)
            else: selected.append(e); seen_files.add(e['file_path'])
        evidence=[]; content_budget=min(int(budget*.65),6000 if detail=='compact' else 30000)
        for e in selected+deferred:
            if any(e['file_path']==old['file_path'] and not (e['line_end']<old['line_start'] or old['line_end']<e['line_start']) for old in evidence): continue
            if len(json.dumps(evidence+[e]).encode())>content_budget: continue
            evidence.append(e)
            if len(evidence)>=limit: break
        names={e['symbol'].split('.')[-1] for e in evidence}
        evidence_ms=(time.perf_counter()-tick)*1000
        tick=time.perf_counter()
        dependents=[]; tests=[]; test_evidence=[]
        with self.index._conn() as db:
            symbol_ids=[e['symbol_id'] for e in evidence]
            file_paths=list(dict.fromkeys(e['file_path'] for e in evidence))
            if symbol_ids:
                marks=','.join('?' for _ in symbol_ids)
                paths_marks=','.join('?' for _ in file_paths)
                rows=db.execute(f"""SELECT e.*,f.path,f.hash,f.revision,t.qualified_name target_symbol,
                    CASE WHEN e.resolved_symbol_id IN ({marks}) THEN 0 ELSE 1 END distance
                    FROM code_edges e JOIN code_files f ON f.id=e.file_id
                    JOIN code_symbols t ON t.id=e.resolved_symbol_id
                    JOIN code_files target_file ON target_file.id=t.file_id
                    WHERE e.repository_id=? AND e.resolution='resolved' AND e.kind<>'definition'
                    AND (e.resolved_symbol_id IN ({marks}) OR target_file.path IN ({paths_marks}))
                    ORDER BY distance,CASE WHEN f.path LIKE 'tests/%' OR f.path LIKE 'test_%' THEN 0 ELSE 1 END,f.path,e.line LIMIT 300""",[*symbol_ids,repo['id'],*symbol_ids,*file_paths]).fetchall()
                for row in rows:
                    is_test=bool(re.search(r'(^|/)(test[^/]*|tests?)(/|\.|$)',row['path']))
                    if len(dependents)>=limit and (not is_test or len(test_evidence)>=limit*2):continue
                    if read_source(row) is None: continue
                    basis='resolved_symbol' if row['distance']==0 else 'resolved_module_reference'
                    item={'file_path':row['path'],'line':row['line'],'target':row['target_symbol'],'resolution':'resolved','basis':basis}
                    if len(dependents)<limit and item not in dependents:dependents.append(item)
                    if re.search(r'(^|/)(test[^/]*|tests?)(/|\.|$)',row['path']):
                        if row['path'] not in tests and len(tests)<limit: tests.append(row['path'])
                        proof={'file_path':row['path'],'line':row['line'],'target_symbol':row['target_symbol'],
                               'basis':basis,'edge_kind':row['kind'],'edge_target':row['target_name'],
                               'support':'resolved_indexed_edge','coverage_measured':False}
                        if len(test_evidence)<limit and not any(p['file_path']==proof['file_path'] for p in test_evidence):test_evidence.append(proof)
            has_links=db.execute("SELECT 1 FROM code_memory_links WHERE repository_id=? AND namespace=? AND workspace=? AND status='grounded' LIMIT 1",(repo['id'],self.service.store.namespace,self.service.store.workspace)).fetchone() is not None
        decisions=[]
        # Reuse normal retrieval's lifecycle/visibility/conflict gates; inspection is not injection.
        # Eligibility (<=30 memories) and evidence (<=limit files) are applied inside the bounded link
        # query, so newer links to ineligible memories cannot crowd out older eligible ones.
        eligible={}
        if has_links and evidence:
            recalled=self.service.dispatch('search_hybrid',{'query':task,'limit':30},principal=principal)
            eligible={m['id']:m for m in recalled.get('results',[])}
        if eligible:
            mem_marks=','.join('?' for _ in eligible)
            ev_clause=' OR '.join('(path=? AND content_hash=? AND revision=?)' for _ in evidence)
            ev_params=[x for e in evidence for x in (e['file_path'],e['content_hash'],e['indexed_revision'])]
            with self.index._conn() as db:
                links=db.execute(f"SELECT * FROM code_memory_links WHERE repository_id=? AND namespace=? AND workspace=? AND status='grounded' AND memory_id IN ({mem_marks}) AND ({ev_clause}) ORDER BY id DESC LIMIT 1000",[repo['id'],self.service.store.namespace,self.service.store.workspace,*eligible,*ev_params]).fetchall()
            for link in links:
                memory=eligible.get(link['memory_id'])
                if not memory: continue
                decisions.append({'memory_id':link['memory_id'],'relation':link['relation'],'path':link['path'],'content':memory['content'],'source':memory.get('source'),'provenance_status':memory.get('provenance_status')})
                if len(decisions)>=limit: break
        graph_ms=(time.perf_counter()-tick)*1000
        tick=time.perf_counter()
        revisions=self.index._git(repo['path'],'log','-3','--format=%H').splitlines()
        head=revisions[0]
        base=revisions[1] if len(revisions)>1 else head
        changed=self.index._git(repo['path'],'diff','--name-only',base,head,'--').splitlines()
        with self.index._conn() as db:
            allowed={r['path'] for r in db.execute('SELECT path FROM code_files WHERE repository_id=?',(repo['id'],))}
        recent={'head_revision':head,'base_revision':base,'commit_revisions':revisions,'changed_files':[p for p in changed if p in allowed][:limit]}
        raw=subprocess.check_output(['git','-C',repo['path'],'status','--porcelain','-z'],timeout=10).decode('utf-8','replace')
        stale=[key[0] for key,text in cache.items() if text is None]
        freshness={'indexed_revision':repo['revision'],'head_revision':head,'revision_stale':head!=repo['revision'],'stale_files':stale[:100],'stale_count':len(stale),'dirty':bool(raw),'dirty_entries':raw.split('\0')[:100] if raw else [],'exhaustive':False,'verified_files':len(cache),'policy':'refresh_on_access' if auto_refresh else 'explicit_refresh'}
        metadata_ms=(time.perf_counter()-tick)*1000
        out={'version':'coding-context-v1','repository':repo['path'],'indexed_revision':repo['revision'],'freshness':freshness,'recent_changes':recent,'evidence':evidence,'dependents':dependents[:limit],'likely_tests':tests[:limit],'test_evidence':test_evidence,'linked_decisions':decisions,'limitations':['Structural evidence, not compiler semantics or measured test coverage.'],'truncated':len(evidence)<len(ranked),'detail':detail,'retrieval_status':'supported' if evidence else 'insufficient_evidence','retrieval_stats':{'candidates_ranked':candidate_count,'files_read':len(cache)},'timings':{'candidate_ms':round(candidate_ms,3),'evidence_ms':round(evidence_ms,3),'graph_ms':round(graph_ms,3),'metadata_ms':round(metadata_ms,3)}}
        def serialized_size():
            # Finalize status from the evidence actually present BEFORE measuring, so the measured bytes
            # are the returned bytes. Rewriting it after the loop let 'supported' (accepted at <=budget)
            # become 'insufficient_evidence' (+12 bytes) once the last evidence item was trimmed.
            out['retrieval_status']='supported' if out['evidence'] else 'insufficient_evidence'
            return len(json.dumps(out).encode())
        while serialized_size()>budget:
            out['truncated']=True
            for key in ('linked_decisions','dependents','test_evidence','likely_tests','evidence'):
                if out[key]:
                    out[key].pop()
                    if key == 'test_evidence':
                        out['likely_tests'] = list(dict.fromkeys(
                            proof['file_path'] for proof in out['test_evidence']))
                    break
            else:
                if out['freshness'].get('dirty_entries'): out['freshness']['dirty_entries'].pop()
                elif out['freshness'].get('stale_files'): out['freshness']['stale_files'].pop()
                elif out['recent_changes']['changed_files']: out['recent_changes']['changed_files'].pop()
                else: raise ValueError('context metadata exceeds budget')
        return out

    def change_analysis(self, repository, base_revision='HEAD', limit=20):
        repo=self.repository(repository); limit=max(1,min(int(limit),100))
        if not isinstance(base_revision,str) or base_revision.startswith('-') or len(base_revision)>200: raise ValueError('invalid base revision')
        try: base=self.index._git(repo['path'],'rev-parse','--verify',base_revision+'^{commit}')
        except subprocess.CalledProcessError: raise ValueError('invalid base revision') from None
        raw=subprocess.check_output(['git','-C',repo['path'],'diff','--name-only','-z',base,'--'],timeout=15)
        tracked=set(self.index._tracked(repo['path']))
        changed=[p.decode('utf-8','replace') for p in raw.split(b'\0') if p and p.decode('utf-8','replace') in tracked][:limit]
        symbols=[]; dependents=[]; tests=[]; gaps=[]
        # Parse only changed working-tree bytes in memory; do not overwrite the index.
        for path in changed:
            data=self.index._read_source(repo['path'],path)
            if data is None: continue
            text=self.index._safe_text(data)
            if text is None: continue
            language=self.index._language(path)
            extracted,_=self.index._extract_python(text,path) if language=='python' else self.index._extract_text_language(text,path,language) if language else ([],[])
            for sym in extracted[:limit]:
                if sym['kind']=='module': continue
                item={**sym,'file_path':path,'content_hash':hashlib.sha256(data).hexdigest(),'basis':'worktree_parse'}
                symbols.append(item)
                with self.index._conn() as db:
                    rows=db.execute("SELECT e.*,f.path,f.hash,f.revision,t.qualified_name target_symbol,target_file.path target_path FROM code_edges e JOIN code_files f ON f.id=e.file_id LEFT JOIN code_symbols t ON t.id=e.resolved_symbol_id LEFT JOIN code_files target_file ON target_file.id=t.file_id WHERE e.repository_id=? AND (e.target_name=? OR e.target_name LIKE ?) ORDER BY f.path,e.line LIMIT ?",(repo['id'],sym['name'],'%.'+sym['name'],limit)).fetchall()
                matching=[]; support={}
                for row in rows:
                    if self.source(repo,row) is None: continue
                    dep={'file_path':row['path'],'line':row['line'],'symbol':sym['name'],'resolution':row['resolution'],'basis':'indexed_edge'}
                    if dep not in dependents: dependents.append(dep)
                    if (re.search(r'(^|/)(test[^/]*|tests?)(/|\.|$)',row['path'])
                            and row['resolution']=='resolved' and row['target_path']==path
                            and row['target_symbol']==sym['qualified_name']):
                        matching.append(row['path'])
                        support.setdefault(row['path'],[]).append({'basis':'resolved_indexed_edge',
                            'file_path':row['path'],'line':row['line'],'target_symbol':row['target_symbol'],
                            'edge_kind':row['kind'],'edge_target':row['target_name'],
                            'content_hash':row['hash'],'indexed_revision':row['revision']})
                for test in sorted(tracked):
                    if not (re.search(r'(^|/)(test[^/]*|tests?)(/|\.|$)',test)
                            and Path(test).stem.replace('test_','')==Path(path).stem): continue
                    with self.index._conn() as db:
                        indexed=db.execute('SELECT path,hash,revision FROM code_files WHERE repository_id=? AND path=?',
                                           (repo['id'],test)).fetchone()
                    if indexed is None or self.source(repo,indexed) is None: continue
                    matching.append(test)
                    support.setdefault(test,[]).append({'basis':'filename_relationship','file_path':test,
                        'changed_file_path':path,'content_hash':indexed['hash'],'indexed_revision':indexed['revision']})
                for test in sorted(set(matching)):
                    suggestion={'file_path':test,'symbol':sym['name'],'basis':'heuristic',
                                'support':support[test],'coverage_measured':False,
                                'reason':'static support only; not runtime coverage or guaranteed relevance'}
                    if suggestion not in tests: tests.append(suggestion)
                if not matching: gaps.append({'file_path':path,'symbol':sym['name'],'basis':'heuristic','reason':'no indexed test reference or filename relationship; not proof of missing coverage'})
        return {'version':'coding-changes-v1','repository':repo['path'],'base_revision':base,'head_revision':self.index._git(repo['path'],'rev-parse','HEAD'),'includes_worktree':True,'changed_files':changed,'symbols':symbols[:limit],'dependents':dependents[:limit],'suggested_tests':tests[:limit],'test_gaps':gaps[:limit],'coverage_measured':False,'freshness':self.freshness(repository),'limitations':['Only tracked non-secret non-generated files are inspected.','Deleted files are listed but have no current symbols.','Dynamic dispatch and compiler semantics are not proven.']}
