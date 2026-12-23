"""Optional cutting-edge memory methods built on the transactional Store."""
from __future__ import annotations
import hashlib, math, os, re, uuid
from palimpsest.domains.operations.merge import plan_merge
from palimpsest.domains.vectors.vector_identity import GENERATION_POLICY, identity, compatible, batch_vectors
from palimpsest import vector_invalidation
from palimpsest.domains.vectors.vector_lifecycle import lifecycle_for
from palimpsest.domains.operations.observability import AggregateMetrics, observed_retrieval

_EMAIL=re.compile(r'\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b',re.I)
_PHONE=re.compile(r'(?<!\d)(?:\+?\d[\d .()/-]{7,}\d)(?!\d)')
_TOKEN=re.compile(r'\w+',re.UNICODE)

class ResearchLayer:
    def __init__(self, store):
        self.store=store
        self._metrics = AggregateMetrics()
        self._observability_scope = (store._path, store.namespace, store.workspace)
        self._observability_configuration = None
        self.vector_provider = None
        self.vector_store = None
        self._embedding_cache = {}
        self._query_embedding_cache = {}
        # An explicitly configured native search backend is validated before the
        # optional enrichment gate: invalid explicit configuration is rejected
        # instead of being silently ignored, and an absent selector changes
        # nothing. Selection validates configuration only; no request is made
        # and no index is created here.
        from palimpsest.domains.vectors.native_search_backends import native_vector_backend_from_environment
        native_backend = native_vector_backend_from_environment()
        # Opt in only when a remote GPU endpoint is explicitly configured; failures
        # leave deterministic retrieval fully available.
        embedding_url = os.environ.get("REMOTE_GPU_EMBEDDING_URL")
        embedding_enabled = os.environ.get("PALIMPSEST_EMBEDDING_ENABLED", "1").lower() not in {"0", "false", "no"}
        if embedding_enabled and embedding_url:
            try:
                from palimpsest.domains.vectors.embedding_provider import RemoteGPUEmbeddingProvider
                from palimpsest.domains.vectors.vector_store import SQLiteVectorStore
                self.vector_provider = RemoteGPUEmbeddingProvider.from_environment()
                if native_backend is None:
                    vector_path = os.environ.get("PALIMPSEST_VECTOR_DB", store._path + ".vectors.sqlite3")
                    self.vector_store = SQLiteVectorStore(vector_path)
                else:
                    # Derived enrichment index only: the SQLite Store stays the
                    # memory authority, and this index is never contacted or
                    # created here; initialize() stays an explicit operator call.
                    self.vector_store = native_backend
            except Exception:
                self.vector_provider = None
                self.vector_store = None
        with store._connection(write=True) as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS gists (id TEXT PRIMARY KEY, namespace TEXT, workspace TEXT, gist TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS gist_sources (gist_id TEXT, fact_id TEXT, PRIMARY KEY(gist_id,fact_id));
            CREATE TABLE IF NOT EXISTS uncertainty (fact_id TEXT PRIMARY KEY, confidence REAL, status TEXT, reason TEXT, updated_at TEXT);
            CREATE TABLE IF NOT EXISTS graph_edges (src TEXT, dst TEXT, kind TEXT, weight REAL DEFAULT 1.0, PRIMARY KEY(src,dst,kind));
            CREATE TABLE IF NOT EXISTS clarifications (id TEXT PRIMARY KEY, namespace TEXT, workspace TEXT, question TEXT, fact_ids TEXT, status TEXT, priority INTEGER NOT NULL DEFAULT 0, due_at TEXT, reason TEXT, created_at TEXT, updated_at TEXT);
            CREATE TABLE IF NOT EXISTS clarification_links (clarification_id TEXT NOT NULL, link_type TEXT NOT NULL, link_id TEXT NOT NULL, PRIMARY KEY(clarification_id,link_type,link_id));
            CREATE TABLE IF NOT EXISTS learning_events (id TEXT PRIMARY KEY, namespace TEXT, workspace TEXT, episode_id TEXT, attribution_id TEXT, usefulness REAL, factual_confirmation REAL, task_success REAL, note TEXT, request_id TEXT UNIQUE, created_at TEXT);
            CREATE TABLE IF NOT EXISTS embeddings (fact_id TEXT PRIMARY KEY, vector TEXT, model TEXT);
            CREATE TABLE IF NOT EXISTS retention (fact_id TEXT PRIMARY KEY, expires_at TEXT, policy TEXT);
            CREATE TABLE IF NOT EXISTS reconsolidation_events (
                id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                episode_id TEXT NOT NULL, cited_fact_ids TEXT NOT NULL,
                before_confidence TEXT NOT NULL, after_confidence TEXT NOT NULL,
                policy_version TEXT NOT NULL, conflict_snapshot TEXT NOT NULL,
                actor TEXT NOT NULL, request_id TEXT, idempotency_key TEXT,
                created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS reconsolidation_request ON reconsolidation_events(namespace,workspace,request_id) WHERE request_id IS NOT NULL;
            ''')
    def _fact(self,fid):
        with self.store._connection() as db:
            row = self.store._get(db,fid,owning=True)
            if row['status'] in {'deleted', 'tombstoned'}:
                raise ValueError('memory not available')
            return row
    def consolidate(self,fact_ids,source='consolidation',principal=None):
        from palimpsest.retrieval import support_decision
        if not fact_ids: raise ValueError('fact_ids cannot be empty')
        # Read, validate, insert and link under the same writer transaction as
        # forget. A concurrent consolidation cannot recreate forgotten content.
        with self.store.transaction() as db:
            facts=[self.store._get(db,x,owning=True,principal=principal) for x in fact_ids]
            if any(str(f.get('provenance_ref') or '').startswith('knowledge-proposal:') for f in facts):
                raise ValueError('source-derived changes require fresh evidence review')
            if any(f['status'] != 'active' or not support_decision(f, threshold=self.store.support_threshold).supported for f in facts):
                raise ValueError('consolidation requires eligible active facts')
            privacy={(f['visibility'], f['owner_agent'], f['owner_deployment']) for f in facts}
            restricted={p for p in privacy if p[0] in {'private', 'agent'}}
            if len(restricted) > 1:
                raise ValueError('cannot consolidate different private owners')
            visibility, owner_agent, owner_deployment = next(iter(restricted)) if restricted else (
                'workspace' if any(f['visibility']=='workspace' for f in facts) else 'global', None, None)
            sentences=[]
            for f in facts:
                text=f['content'].strip()
                if text and text not in sentences: sentences.append(text.rstrip('. ')+'.')
            gist=' '.join(sentences[:5])[:1200]
            created=self.store.remember(gist,source,category='gist',visibility=visibility,
                                        owner_agent=owner_agent,owner_deployment=owner_deployment)
            gid=created['id']; db.execute('INSERT INTO gists VALUES(?,?,?,?,?)',(gid,self.store.namespace,self.store.workspace,gist,self.store._now()))
            for fid in fact_ids:
                db.execute('INSERT OR IGNORE INTO gist_sources VALUES(?,?)',(gid,fid))
                db.execute('INSERT OR IGNORE INTO graph_edges VALUES(?,?,?,?)',(gid,fid,'gist_source',1.0))
        return {'gist':created,'source_ids':list(fact_ids),'method':'extractive_deterministic'}

    def invalidate_forgotten(self):
        # Direct Store calls and other processes invalidate this cache too.
        with self.store._connection() as db:
            generation = db.execute("SELECT value FROM schema_meta WHERE key='vector_mutation_generation'").fetchone()[0]
        if generation != getattr(self, '_forget_generation', None):
            self._embedding_cache.clear()
            self._query_embedding_cache.clear()
            self._forget_generation = generation

    def forget_cleanup_process(self, limit=100, principal=None):
        jobs = self.store.forget_cleanup_jobs(limit=limit, principal=principal)
        self.invalidate_forgotten()
        completed = failed = 0
        available = callable(getattr(self.vector_store, 'delete', None))
        backend = self.vector_store
        lifecycle = lifecycle_for(backend)
        target_id = lifecycle.identity() if lifecycle else None
        reason = None
        for job in jobs if available else []:
            try:
                # Serialize delete AND acknowledgement with mutations/upserts.
                with self.store.transaction() as db:
                    current = db.execute("SELECT * FROM forget_cleanup_jobs WHERE job_id=? AND status='pending' AND generation=?",
                                         (job['job_id'], job['generation'])).fetchone()
                    if current is None:
                        continue
                    if principal is not None:
                        self.store._get(db, job['fact_id'], owning=True, principal=principal)
                    binding = db.execute('SELECT * FROM vector_materializations WHERE fact_id=? AND target_id=?',
                                         (job['fact_id'], target_id)).fetchone() if target_id else None
                    if binding is None:
                        reason = ('vector_backend_identity_unknown' if current['unknown_target'] or not target_id
                                  else 'vector_backend_identity_mismatch')
                        vector_invalidation.retry(self.store, db, job, reason)
                        continue
                    if lifecycle.remote and binding['write_generation'].startswith('opensearch-inflight:'):
                        # A timed-out/crashed PUT may execute after DELETE
                        # readback. Keep this evidence across mutations/restart.
                        reason = 'vector_remote_write_outcome_uncertain'
                        vector_invalidation.retry(self.store, db, job, reason)
                        continue
                    if lifecycle.transaction_active():
                        reason = 'vector_backend_transaction_active'
                        vector_invalidation.retry(self.store, db, job, reason)
                        continue
                    durable = lifecycle.delete(job['fact_id'], target_id)
                    # External code can re-enter Store even while the writer
                    # lock is held. Recheck generation AFTER the external call.
                    if (durable and self.vector_store is backend and lifecycle.identity() == target_id
                            and vector_invalidation.acknowledge(self.store, db, current, target_id)):
                        completed += 1
                    else:
                        reason = ('vector_backend_identity_unknown' if current['unknown_target']
                                  else 'vector_cleanup_generation_pending')
                        vector_invalidation.retry(self.store, db, job, reason)
            except Exception as exc:
                with self.store._connection(write=True) as db:
                    vector_invalidation.retry(self.store, db, job, type(exc).__name__)
                failed += 1
        with self.store._connection() as db:
            pending = 0
            for row in db.execute("SELECT fact_id FROM forget_cleanup_jobs WHERE namespace=? AND workspace=? AND status='pending'",
                                  (self.store.namespace, self.store.workspace)):
                try:
                    if principal is not None:
                        self.store._get(db, row['fact_id'], principal=principal)
                except ValueError:
                    continue
                pending += 1
        return {'contract_version': 'cascade-forget-v1',
                'status': 'retry_pending' if pending else 'complete',
                'attempted': len(jobs) if available else 0, 'completed': completed,
                'failed': failed, 'pending': pending,
                'reason_code': ('vector_store_unavailable' if not available else reason) if pending else None}
    def set_uncertainty(self,fact_id,confidence,reason='',principal=None):
        if not isinstance(confidence,(int,float)) or not 0<=confidence<=1: raise ValueError('confidence must be 0..1')
        status='certain' if confidence>=.8 else 'uncertain' if confidence>=.35 else 'speculative'
        with self.store.transaction() as db:
            row = self.store._get(db, fact_id, principal=principal)
            if row['status'] in {'deleted', 'tombstoned'}:
                raise ValueError('memory not available')
            now=self.store._now(); db.execute('INSERT INTO uncertainty VALUES(?,?,?,?,?) ON CONFLICT(fact_id) DO UPDATE SET confidence=?,status=?,reason=?,updated_at=?',(fact_id,float(confidence),status,reason,now,float(confidence),status,reason,now))
        return {'fact_id':fact_id,'confidence':float(confidence),'status':status,'reason':reason}
    def get_uncertainty(self,fact_id):
        with self.store._connection() as db:
            self.store._get(db, fact_id, owning=True)
            row=db.execute('SELECT * FROM uncertainty WHERE fact_id=?',(fact_id,)).fetchone()
        return dict(row) if row else {'fact_id':fact_id,'confidence':0.5,'status':'unknown','reason':''}
    def reconsolidate(self,episode_id,positive=True,request_id=None,actor="service",policy_version="reconsolidation-v1"):
        with self.store._connection() as db:
            ep=db.execute('SELECT id FROM episodes WHERE id=? AND namespace=? AND workspace=?',(episode_id,self.store.namespace,self.store.workspace)).fetchone()
            if not ep: raise ValueError('episode not found in scope')
            ids=[r['fact_id'] for r in db.execute('SELECT fact_id FROM citations WHERE episode_id=?',(episode_id,)).fetchall()]
        if not ids: raise ValueError('episode has no citations')
        before={}; after={}
        for fid in ids:
            old=self.get_uncertainty(fid); before[fid]=old['confidence']
            after[fid]=max(0,min(1,old['confidence']+(.1 if positive else -.1)))
        import json
        with self.store._connection(write=True) as db:
            if request_id:
                prior=db.execute('SELECT * FROM reconsolidation_events WHERE namespace=? AND workspace=? AND request_id=?',(self.store.namespace,self.store.workspace,request_id)).fetchone()
                if prior: return {'episode_id':episode_id,'positive':positive,'updated':[self.get_uncertainty(fid) for fid in ids],'event_id':prior['id'],'idempotent':True}
            conflict={'episode_id':episode_id,'cited_fact_ids':ids,'uncertainty':before}
            now=self.store._now(); event_id=str(uuid.uuid4())
            for fid in ids:
                db.execute('INSERT INTO uncertainty VALUES(?,?,?,?,?) ON CONFLICT(fact_id) DO UPDATE SET confidence=?,status=?,reason=?,updated_at=?',(fid,after[fid],'certain' if after[fid]>=.8 else 'uncertain' if after[fid]>=.35 else 'speculative',f'episode:{episode_id}',now,after[fid],'certain' if after[fid]>=.8 else 'uncertain' if after[fid]>=.35 else 'speculative',f'episode:{episode_id}',now))
            db.execute('INSERT INTO reconsolidation_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(event_id,self.store.namespace,self.store.workspace,episode_id,json.dumps(ids),json.dumps(before,sort_keys=True),json.dumps(after,sort_keys=True),policy_version,json.dumps(conflict,sort_keys=True),str(actor),request_id,request_id,now))
        updated=[self.get_uncertainty(fid) for fid in ids]
        return {'episode_id':episode_id,'positive':positive,'updated':updated,'event_id':event_id,'policy_version':policy_version,'cited_fact_ids':ids,'before_confidence':before,'after_confidence':after,'actor':str(actor),'request_id':request_id,'idempotent':False}
    def reconsolidation_events(self,episode_id=None,limit=100):
        with self.store._connection() as db:
            q='SELECT * FROM reconsolidation_events WHERE namespace=? AND workspace=?'; args=[self.store.namespace,self.store.workspace]
            if episode_id: q+=' AND episode_id=?'; args.append(episode_id)
            q+=' ORDER BY created_at DESC LIMIT ?'; args.append(max(1,min(int(limit),1000)))
            return [dict(r) for r in db.execute(q,args).fetchall()]

    def graph_walk(self,fact_id,depth=2):
        self._fact(fact_id); seen={fact_id}; frontier=[fact_id]
        for _ in range(max(0,min(int(depth),5))):
            nxt=[]
            with self.store._connection() as db:
                for node in frontier:
                    rows=db.execute('''SELECT dst FROM graph_edges WHERE src=? UNION SELECT src FROM graph_edges WHERE dst=?
                        UNION SELECT parent_id FROM memories WHERE id=? AND parent_id IS NOT NULL
                        UNION SELECT id FROM memories WHERE parent_id=?
                        UNION SELECT me2.memory_id FROM memory_entities me1 JOIN memory_entities me2 ON me1.entity_name=me2.entity_name WHERE me1.memory_id=?''',(node,node,node,node,node)).fetchall()
                    for r in rows:
                        if r[0] and r[0] not in seen:
                            try:
                                self.store._get(db, r[0], owning=False)
                            except ValueError:
                                continue
                            seen.add(r[0]); nxt.append(r[0])
            frontier=nxt
        return list(seen)
    def enqueue_clarification(self,question,fact_ids=(),priority=0,due_at=None,reason="",links=None,request_id=None,principal=None):
        if not question.strip(): raise ValueError("question required")
        ident=str(uuid.uuid4()); now=self.store._now()
        with self.store._connection(write=True) as db:
            linked_ids = set(fact_ids)
            for typ, values in (links or {}).items():
                if typ in {'fact', 'memory', 'fact_id', 'memory_id'}:
                    linked_ids.update(values if isinstance(values, list) else [values])
            for fid in linked_ids:
                row = self.store._get(db, fid, principal=principal)
                if row['status'] in {'deleted', 'tombstoned'}:
                    raise ValueError('memory not available')
            db.execute("INSERT INTO clarifications(id,namespace,workspace,question,fact_ids,status,priority,due_at,reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",(ident,self.store.namespace,self.store.workspace,question,','.join(fact_ids),'open',priority,due_at,reason,now,now))
            for typ,ids in (links or {}).items():
                for link_id in ids if isinstance(ids,list) else [ids]: db.execute("INSERT OR IGNORE INTO clarification_links VALUES(?,?,?)",(ident,typ,str(link_id)))
        return {"id":ident,"question":question,"fact_ids":list(fact_ids),"status":"open","priority":priority,"due_at":due_at,"reason":reason,"links":links or {}}
    def _clarification_available(self, db, row, principal=None):
        ids = {fid for fid in row['fact_ids'].split(',') if fid}
        ids.update(link[0] for link in db.execute("SELECT link_id FROM clarification_links WHERE clarification_id=? AND link_type IN ('fact','memory','fact_id','memory_id')", (row['id'],)))
        for fid in ids:
            try:
                fact = self.store._get(db, fid, principal=principal)
            except ValueError:
                return False
            if fact['status'] in {'deleted', 'tombstoned'}:
                return False
        return True

    def clarifications(self,limit=50,principal=None):
        with self.store._connection() as db:
            rows = db.execute('SELECT * FROM clarifications WHERE namespace=? AND workspace=? AND status="open" ORDER BY created_at',(self.store.namespace,self.store.workspace)).fetchall()
            return [dict(r) for r in rows if self._clarification_available(db, r, principal)][:limit]

    def clarification_update(self,id,status,priority=None,due_at=None,reason=None,request_id=None,principal=None):
        if status not in {'open','answered','resolved','deferred'}: raise ValueError('invalid clarification status')
        with self.store._connection(write=True) as db:
            row=db.execute('SELECT * FROM clarifications WHERE id=? AND namespace=? AND workspace=?',(id,self.store.namespace,self.store.workspace)).fetchone()
            if not row or not self._clarification_available(db, row, principal): raise ValueError('clarification not found')
            now=self.store._now(); db.execute('UPDATE clarifications SET status=?,priority=COALESCE(?,priority),due_at=COALESCE(?,due_at),reason=COALESCE(?,reason),updated_at=? WHERE id=?',(status,priority,due_at,reason,now,id))
            out=dict(db.execute('SELECT * FROM clarifications WHERE id=?',(id,)).fetchone()); out['fact_ids']=[x for x in out['fact_ids'].split(',') if x]; return out
    def learning_feedback(self,episode_id=None,attribution_id=None,usefulness=0,factual_confirmation=0,task_success=0,note='',request_id=None):
        vals=(usefulness,factual_confirmation,task_success)
        if not all(isinstance(x,(int,float)) and not isinstance(x,bool) and -1<=x<=1 for x in vals): raise ValueError('learning signals must be -1..1')
        with self.store._connection(write=True) as db:
            if request_id:
                old=db.execute('SELECT * FROM learning_events WHERE request_id=?',(request_id,)).fetchone()
                if old:return dict(old)
            ident=str(uuid.uuid4()); db.execute('INSERT INTO learning_events VALUES(?,?,?,?,?,?,?,?,?,?,?)',(ident,self.store.namespace,self.store.workspace,episode_id,attribution_id,float(usefulness),float(factual_confirmation),float(task_success),note,request_id,self.store._now())); return dict(db.execute('SELECT * FROM learning_events WHERE id=?',(ident,)).fetchone())
    def learning_summary(self,limit=100,principal=None,for_context=False):
        limit=max(1,min(int(limit),1000))
        with self.store._connection() as db: rows=[dict(r) for r in db.execute('SELECT * FROM learning_events WHERE namespace=? AND workspace=? ORDER BY created_at DESC LIMIT ?',(self.store.namespace,self.store.workspace,limit)).fetchall()]
        if for_context or principal is not None:
            visible = []
            with self.store._connection() as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for row in rows:
                    ids = set()
                    if row['attribution_id']:
                        if 'attribution_events' not in tables:
                            continue
                        ids.update(r[0] for r in db.execute('SELECT memory_id FROM attribution_events WHERE id=? AND namespace=? AND workspace=?',
                                   (row['attribution_id'], self.store.namespace, self.store.workspace)))
                        if not ids:
                            continue
                    if row['episode_id']:
                        ids.update(r[0] for r in db.execute('SELECT fact_id FROM citations WHERE episode_id=?', (row['episode_id'],)))
                    try:
                        facts = [self.store._get(db, fid, principal=principal) for fid in ids]
                    except ValueError:
                        continue
                    if not for_context or all(f['status'] not in {'deleted', 'tombstoned'} for f in facts):
                        visible.append(row)
            rows = visible
        n=len(rows); return {'count':n,'bounded':True,'means':{k:round(sum(r[k] for r in rows)/n,4) if n else 0.0 for k in ('usefulness','factual_confirmation','task_success')},'events':rows}
    def inspect_context(self,query=None,fact_id=None,limit=20,principal=None):
        if fact_id:
            with self.store._connection() as db:
                row = self.store._get(db, fact_id, owning=True, principal=principal)
            facts = [row] if row['status']=='active' else []
        else:
            facts=self.store.search(query or '',limit=limit,resolve=False,principal=principal)
        return {'facts':facts,'clarifications':self.clarifications(limit=limit,principal=principal),'learning':self.learning_summary(limit=limit,principal=principal,for_context=True),'retrieval_explanation':{'query':query,'deterministic':True,'count':len(facts)},'scope':{'namespace':self.store.namespace,'workspace':self.store.workspace},'retention':[]}

    def clarification_answer(self,id,reason="",request_id=None,principal=None): return self.clarification_update(id,"answered",reason=reason,request_id=request_id,principal=principal)
    def clarification_resolve(self,id,reason="",request_id=None,principal=None): return self.clarification_update(id,"resolved",reason=reason,request_id=request_id,principal=principal)
    def clarification_defer(self,id,reason="",due_at=None,request_id=None,principal=None): return self.clarification_update(id,"deferred",reason=reason,due_at=due_at,request_id=request_id,principal=principal)
    def clarification_reopen(self,id,reason="",request_id=None,principal=None): return self.clarification_update(id,"open",reason=reason,request_id=request_id,principal=principal)
    def _vec(self,text,n=64):
        v=[0.0]*n
        for tok in _TOKEN.findall(text.lower()):
            h=int(hashlib.sha256(tok.encode()).hexdigest(),16)
            for i in range(4): v[(h>>(i*8))%n]+=1 if (h>>(i*8+8))&1 else -1
        norm=math.sqrt(sum(x*x for x in v)) or 1
        return [round(x/norm,6) for x in v]
    @observed_retrieval
    def embedding_search(self, query, limit=5, as_of=None, principal=None, prefetch=False):
        self.invalidate_forgotten()
        if not isinstance(limit,int) or isinstance(limit,bool) or not 1<=limit<=1000:
            raise ValueError('limit must be an integer between 1 and 1000')
        if self.vector_provider is not None and self.vector_store is not None:
            candidate_limit=min(50,max(10,limit))
            return self.hybrid_search(query, self.vector_provider, self.vector_store,
                                      limit=limit, candidate_limit=candidate_limit,
                                      principal=principal, prefetch=prefetch, as_of=as_of)
        rows = self.store.search(query, limit=200, resolve=False, principal=principal,
                                 prefetch=prefetch, as_of=as_of)
        from palimpsest.retrieval import normalize_query_support_input
        q = self._vec(normalize_query_support_input(query))
        scored = [(sum(a*b for a,b in zip(q,self._vec(row['content']))), row) for row in rows]
        if not any(score > 0 for score, _ in scored):
            return [dict(row, retrieval_method='deterministic-fallback',
                         embedding_status='no-positive-signal',
                         retrieval_metadata_version=row.get('retrieval_metadata_version','retrieval-v1'))
                    for row in rows[:limit]]
        scored.sort(key=lambda item: (-item[0], item[1]['id']))
        return [dict(row, embedding_score=round(score,4),
                     embedding_model='deterministic-hash-v1',
                     retrieval_method='deterministic+hash-rerank',
                     retrieval_metadata_version=row.get('retrieval_metadata_version','retrieval-v1'))
                for score,row in scored[:limit]]

    def embed_current_memories(self, limit=1000, dry_run=False, request_id=None, principal=None):
        """Embed active current memories, skipping compatible stored vectors.

        This is enrichment only: it never changes provenance, trust, eligibility,
        scope, or the authoritative deterministic retrieval path. Repeated runs
        avoid provider calls when the stored model, source hash, and scope match.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 10000:
            raise ValueError("limit must be between 1 and 10000")
        if not dry_run and getattr(self.store._transaction_state, 'connection', None) is not None:
            raise ValueError('vector materialization requires its own durable write-intent transaction')
        lifecycle = lifecycle_for(self.vector_store)
        if not dry_run and lifecycle and lifecycle.transaction_active():
            raise ValueError('vector materialization refuses a caller-owned backend transaction')
        with self.store._connection() as db:
            knowledge, knowledge_params = self.store._knowledge_access_sql(db, principal, memory_alias='memories')
            rows = db.execute("""SELECT *
                FROM memories
                WHERE namespace=? AND workspace=? AND status='active'
                  AND category NOT IN ('secret','prompt_injection','do_not_remember','deleted','query_negative')
                  AND source!='canary'
                  AND (COALESCE(memory_type,'fact')!='preference' OR preference_state='active')
                  AND (t_invalid IS NULL)
                  AND COALESCE(stale_status,'current')='current'
                  AND NOT EXISTS (SELECT 1 FROM retention r WHERE r.fact_id=memories.id
                      AND r.expires_at IS NOT NULL AND (palimpsest_instant(r.expires_at) IS NULL
                          OR palimpsest_instant(r.expires_at)<=palimpsest_instant(strftime('%Y-%m-%dT%H:%M:%fZ','now'))))
                AND """ + knowledge + " ORDER BY created_at, id LIMIT ?", (self.store.namespace, self.store.workspace, *knowledge_params, limit)).fetchall()
            if principal is not None:
                authorized = []
                for row in rows:
                    try:
                        self.store._get(db, row['id'], owning=True, principal=principal)
                    except ValueError:
                        continue
                    authorized.append(row)
                rows = authorized
        total = len(rows)
        provider_model = getattr(self.vector_provider, "model_id", None)
        provider_dimension = getattr(self.vector_provider, "dimension", None) or getattr(self.vector_provider, "_dimension", None)
        getter = getattr(self.vector_store, "get", None)
        pending = []
        unchanged = 0
        for row in rows:
            content_hash = hashlib.sha256(row["content"].encode()).hexdigest()
            try:
                existing = getter(row["id"]) if callable(getter) else None
                dimension = provider_dimension or (existing[1].get("dimension") if existing else None)
                unchanged_record = compatible(existing, identity(row, provider_model, dimension))
            except (TypeError, ValueError, IndexError, AttributeError):
                unchanged_record = False
            if unchanged_record:
                unchanged += 1
            else:
                pending.append((row, content_hash))
        needed = len(pending)
        if dry_run:
            return {"status": "dry_run", "eligible": total, "embedded": 0,
                    "unchanged": unchanged, "to_embed": needed,
                    "namespace": self.store.namespace, "workspace": self.store.workspace}
        if self.vector_provider is None or self.vector_store is None:
            return {"status": "provider_unavailable", "eligible": total, "embedded": 0,
                    "unchanged": unchanged, "to_embed": needed,
                    "reason": "embedding provider or local vector store is not configured"}
        provider = self.vector_provider
        backend = self.vector_store
        target_id = lifecycle.identity() if lifecycle else None
        if target_id is None:
            return {"status": "unsupported-destination", "eligible": total, "embedded": 0,
                    "unchanged": unchanged, "to_embed": needed,
                    "reason": "stable-cleanup-identity-required"}
        if lifecycle.remote:
            # An uncertain earlier write must be cleaned, not overwritten or
            # adopted from a readback on the next invocation (including restart).
            with self.store._connection() as db:
                for row in rows:
                    targets = {r[0] for r in db.execute(
                        'SELECT target_id FROM vector_materializations WHERE fact_id=?', (row['id'],))}
                    if targets and target_id not in targets:
                        return {"status": "unsupported-destination", "eligible": total, "embedded": 0,
                                "unchanged": unchanged, "to_embed": needed,
                                "reason": "vector-backend-identity-mismatch"}
                if any(db.execute("SELECT 1 FROM forget_cleanup_jobs WHERE fact_id=? AND status='pending'",
                                  (row['id'],)).fetchone() for row in rows):
                    return {"status": "cleanup-pending", "eligible": total, "embedded": 0,
                            "unchanged": unchanged, "to_embed": needed,
                            "reason": "remote-write-requires-cleanup-first"}
        if not pending:
            return {"status": "embedded", "eligible": total, "embedded": 0,
                    "unchanged": unchanged,
                    "model_id": str(provider_model or "unknown"),
                    "namespace": self.store.namespace, "workspace": self.store.workspace}
        scope = (self.store.namespace, self.store.workspace)
        batch = provider.embed([row["content"] for row, _ in pending])
        vectors = batch_vectors(batch, needed, provider_model, provider_dimension)
        embedded = 0
        for (row, content_hash), vector in zip(pending, vectors):
            # Persist intent before a nontransactional backend write. A partial
            # failure or process exit leaves an idempotent delete to retry.
            with self.store.transaction() as db:
                if lifecycle.remote and db.execute(
                        "SELECT 1 FROM forget_cleanup_jobs WHERE fact_id=? AND status='pending'",
                        (row['id'],)).fetchone():
                    continue
                known = db.execute('SELECT 1 FROM vector_materializations WHERE fact_id=? AND target_id=?',
                                   (row['id'], target_id)).fetchone() if target_id else None
                if lifecycle.remote and not known and db.execute(
                        'SELECT 1 FROM vector_materializations WHERE fact_id=?', (row['id'],)).fetchone():
                    continue
                # A row observed before tracking is not historical inventory.
                unknown_prior = not known and callable(getter) and getter(row['id']) is not None
                intent = vector_invalidation.enqueue(self.store, db, row['id'], target_id, unknown_prior)
                if lifecycle.remote:
                    db.execute('UPDATE vector_materializations SET write_generation=? WHERE fact_id=? AND target_id=?',
                               ('opensearch-inflight:' + intent, row['id'], target_id))
            # Serialize the final upsert against forget, not the slow embedding
            # request. Either the upsert precedes a durable delete job or it is
            # skipped; a late provider reply cannot resurrect a cleaned vector.
            with self.store.transaction() as db:
                job = db.execute("SELECT * FROM forget_cleanup_jobs WHERE fact_id=? AND namespace=? AND workspace=? AND generation=? AND status='pending'",
                                 (row['id'], scope[0], scope[1], intent)).fetchone()
                current = db.execute('SELECT * FROM memories WHERE id=?', (row['id'],)).fetchone()
                if (job is None or current is None or current['status'] != 'active'
                        or current['vector_revision'] != row['vector_revision']
                        or not vector_invalidation.unexpired(db, row['id'])
                        or (self.store.namespace, self.store.workspace) != scope
                        or self.vector_provider is not provider or self.vector_store is not backend
                        or lifecycle.identity() != target_id
                        or lifecycle.transaction_active()
                        or getattr(provider, 'model_id', None) != provider_model
                        or (getattr(provider, 'dimension', None) or getattr(provider, '_dimension', None)
                            or batch.dimension) != batch.dimension
                        or any(current[k] != row[k] for k in (
                            'content', 'namespace', 'workspace', 'category', 'source',
                            'memory_type', 'preference_state', 't_invalid', 'stale_status',
                            'visibility', 'owner_agent', 'owner_deployment',
                            'provenance_status', 'provenance_complete'))):
                    continue
                lifecycle.upsert(row["id"], vector, {
                    **identity(row, batch.model_id, batch.dimension),
                    "provenance_status": row["provenance_status"],
                }, target_id)
                after = db.execute('SELECT vector_revision FROM memories WHERE id=?', (row['id'],)).fetchone()
                if (after is None or after[0] != row['vector_revision']
                        or not vector_invalidation.unexpired(db, row['id'])
                        or self.vector_store is not backend or self.vector_provider is not provider
                        or lifecycle.transaction_active()
                        or db.execute("SELECT 1 FROM forget_cleanup_jobs WHERE job_id=? AND generation=? AND status='pending'",
                                      (job['job_id'], intent)).fetchone() is None
                        or lifecycle.identity() != target_id):
                    continue
                if lifecycle.remote:
                    db.execute('UPDATE vector_materializations SET write_generation=? WHERE fact_id=? AND target_id=?',
                               (intent, row['id'], target_id))
                vector_invalidation.acknowledge(self.store, db, job, target_id)
                embedded += 1
        return {"status": "embedded", "eligible": total, "embedded": embedded,
                "unchanged": unchanged, "model_id": str(batch.model_id),
                "dimension": int(batch.dimension),
                "namespace": self.store.namespace, "workspace": self.store.workspace}

    @observed_retrieval
    def configured_hybrid_search(self, query, limit=5, principal=None, prefetch=False, as_of=None):
        rows = self._configured_hybrid_search(query, limit, principal, prefetch, as_of)
        self.invalidate_forgotten()
        return self._filter_vector_sources(rows, principal, as_of)

    def _filter_vector_sources(self, rows, principal=None, as_of=None):
        rows = self.store._filter_forgotten_candidates(rows, principal=principal)
        with self.store._connection() as db:
            output = []
            for row in rows:
                try:
                    current = self.store._get(db, row['id'], owning=False, principal=principal)
                except ValueError:
                    continue
                if (vector_invalidation.unexpired(db, row['id'], as_of)
                        and all(current[k] == row[k] for k in ('content', 'namespace', 'workspace', 'vector_revision'))):
                    output.append(row)
            return output

    def _configured_hybrid_search(self, query, limit=5, principal=None, prefetch=False, as_of=None):
        self.invalidate_forgotten()
        if not isinstance(limit,int) or isinstance(limit,bool) or not 1<=limit<=1000:
            raise ValueError('limit must be an integer between 1 and 1000')
        # PALIMPSEST_MEMORY_BACKEND=hms selected the retired upstream reranker;
        # refuse explicitly rather than silently answering from the native path.
        from palimpsest.domains.lifecycle.retired import check_environment
        check_environment(os.environ)
        if self.vector_provider is None or self.vector_store is None:
            return [dict(row, retrieval_method="deterministic-fallback", retrieval_metadata_version=row.get("retrieval_metadata_version","retrieval-v1")) for row in self.store.search_hybrid(query, limit=limit, resolve=False, principal=principal, prefetch=prefetch, as_of=as_of)]
        return self.hybrid_search(query, self.vector_provider, self.vector_store, limit=limit,
                                  principal=principal, prefetch=prefetch, as_of=as_of)

    def _vector_rerank_candidates(self, query, candidates, provider, vector_store, limit):
        if not candidates:
            return []
        try:
            lifecycle = lifecycle_for(vector_store)
            target_id = None
            if lifecycle and lifecycle.remote:
                target_id = lifecycle.identity()
                if target_id is None:
                    raise ValueError('vector backend identity unavailable')
                with self.store._connection() as db:
                    if any(db.execute('SELECT 1 FROM vector_materializations WHERE fact_id=? AND target_id=?',
                                      (row['id'], target_id)).fetchone() is None for row in candidates):
                        raise ValueError('vector backend materialization identity mismatch')
            rows = self._vector_rerank_candidates_unobserved(query, candidates, provider, vector_store, limit)
            if lifecycle and lifecycle.remote and lifecycle.identity() != target_id:
                raise ValueError('vector backend identity changed during read')
        except Exception:
            self._metrics.component('vector', 'unavailable')
            raise
        self._metrics.component('vector', 'available')
        return rows

    def _candidate_vector_jobs(self, db, candidate_ids):
        return vector_invalidation.candidate_jobs(db, candidate_ids)

    def _vector_rerank_candidates_unobserved(self, query, candidates, provider, vector_store, limit):
        if not candidates:
            return []
        candidate_ids = tuple(dict.fromkeys(row['id'] for row in candidates))
        with self.store._connection() as db:
            history, pending = self._candidate_vector_jobs(db, candidate_ids)
            if pending:
                raise ValueError('vector invalidation pending; deterministic reads only')
        configured_model = str(getattr(provider, "model_id", "") or "")
        configured_dimension = getattr(provider, 'dimension', None) or getattr(provider, '_dimension', None)
        # Cleanup is deletion, never permission to silently regenerate. Once a
        # source has an outbox history, only explicitly materialized compatible
        # backend records can restore its vector signal (not an old RAM cache).
        for row in candidates:
            if row['id'] in history:
                getter = getattr(vector_store, 'get', None)
                record = getter(row['id']) if callable(getter) else None
                dimension = configured_dimension or (record[1].get('dimension') if record else None)
                if not compatible(record, identity(row, configured_model, dimension)):
                    raise ValueError('invalidated vector requires explicit materialization')
        scope = (self.store.namespace, self.store.workspace)
        query_key = (id(provider), configured_model, configured_dimension,
                     self.store.namespace, self.store.workspace, GENERATION_POLICY,
                     hashlib.sha256(str(query).encode()).hexdigest())
        cached_query = self._query_embedding_cache.get(query_key) if configured_model else None
        query_cache_hit = cached_query is not None
        if cached_query is None:
            query_batch = provider.embed([query])
            query_vector = batch_vectors(query_batch, 1, configured_model, configured_dimension)[0]
            model = query_batch.model_id
            dimension = query_batch.dimension
            if configured_model and model == configured_model:
                if len(self._query_embedding_cache) >= 256:
                    self._query_embedding_cache.pop(next(iter(self._query_embedding_cache)))
                self._query_embedding_cache[query_key] = (model, dimension, query_vector)
        else:
            model, dimension, query_vector = cached_query
        get_vector = getattr(vector_store, "get", None)
        vectors_by_id = {}
        stale = []
        for row in candidates:
            digest = hashlib.sha256(row["content"].encode()).hexdigest()
            cache_key = (id(provider), id(vector_store), GENERATION_POLICY,
                         self.store.namespace, self.store.workspace, model, dimension,
                         row["id"], row['vector_revision'], digest)
            cached = get_vector(row["id"]) if callable(get_vector) else None
            if cached is not None:
                expected = identity(row, model, dimension)
                if not compatible(cached, expected):
                    raise ValueError('legacy or incompatible persisted vector excluded')
                vectors_by_id[row['id']] = tuple(cached[0])
                continue
            memory_vector = self._embedding_cache.get(cache_key)
            if memory_vector is not None:
                vectors_by_id[row["id"]] = memory_vector
                continue
            stale.append((row, cache_key))
        if stale:
            batch = provider.embed([row["content"] for row, _ in stale])
            values = batch_vectors(batch, len(stale), model, dimension)
            for (row, cache_key), vector in zip(stale, values):
                if len(self._embedding_cache) >= 10000:
                    self._embedding_cache.pop(next(iter(self._embedding_cache)))
                self._embedding_cache[cache_key] = vector
                vectors_by_id[row["id"]] = vector
        if ((self.store.namespace, self.store.workspace) != scope
                or str(getattr(provider, 'model_id', '') or '') != configured_model
                or (getattr(provider, 'dimension', None) or getattr(provider, '_dimension', None)
                    or dimension) != dimension):
            raise ValueError('embedding configuration changed during retrieval')
        with self.store._connection() as db:
            marks = ','.join('?' for _ in candidate_ids)
            current_by_id = {row['id']: row for row in db.execute(
                f'SELECT * FROM memories WHERE id IN ({marks})', candidate_ids).fetchall()}
            # Re-read after optional provider/backend work; the initial fence is
            # not sufficient, even when a query embedding came from RAM.
            _, pending = self._candidate_vector_jobs(db, candidate_ids)
            for row in candidates:
                current = current_by_id.get(row['id'])
                if (current is None or current['status'] != 'active'
                        or row['id'] in pending
                        or identity(current, model, dimension) != identity(row, model, dimension)):
                    raise ValueError('vector source changed during retrieval')
        ranked = []
        for index, row in enumerate(candidates):
            vector = vectors_by_id[row["id"]]
            norm = math.sqrt(sum(value * value for value in vector))
            score = sum(a * b for a,b in zip(query_vector, vector)) / norm
            ranked.append((index, score, row))
        # Optional rerankers cannot invent relevance. Store already admitted
        # these evidence packets; retain its order when vectors add no signal.
        if not any(score > 0 for _, score, _ in ranked):
            return [dict(row, retrieval_method='deterministic-fallback',
                         embedding_status='no-positive-signal',
                         retrieval_metadata_version=row.get('retrieval_metadata_version','retrieval-v1'))
                    for row in candidates[:limit]]
        ranked.sort(key=lambda item: (-item[1], -item[2].get('bsc_similarity', 0.0), item[0]))
        return [dict(row, embedding_score=round(score, 8), embedding_model=model,
                     embedding_dimension=dimension, embedding_query_cache_hit=query_cache_hit,
                     retrieval_method="deterministic+vector-rerank",
                     retrieval_metadata_version=row.get("retrieval_metadata_version","retrieval-v1"))
                for _,score,row in ranked[:limit]]

    @observed_retrieval
    def hybrid_search(self, query, provider, vector_store, limit=5, candidate_limit=50, principal=None, prefetch=False, as_of=None):
        self.invalidate_forgotten()
        candidates = self.store.search(query, limit=max(1, min(int(candidate_limit), 200)),
                                       resolve=False, principal=principal, prefetch=prefetch,
                                       as_of=as_of)
        from palimpsest.domains.bsc.native_hms import score_candidates
        from palimpsest.retrieval import normalize_query_support_input
        ranking_query = normalize_query_support_input(query)
        candidates = score_candidates(ranking_query, candidates, store=self.store)
        fallback = [dict(row, retrieval_method="deterministic-fallback",
                         retrieval_metadata_version=row.get("retrieval_metadata_version","retrieval-v1")) for row in candidates[:limit]]
        try:
            rows = self._vector_rerank_candidates(ranking_query, candidates, provider, vector_store, limit)
        except Exception:
            rows = fallback
        self.invalidate_forgotten()
        return self._filter_vector_sources(rows, principal, as_of)

    def merge_agents(self,target_facts,source_facts): return {'plan':plan_merge(target_facts,source_facts),'method':'MELD'}
    def redact(self,text): return _PHONE.sub('[PHONE_REDACTED]',_EMAIL.sub('[EMAIL_REDACTED]',text))
    def set_retention(self,fact_id,expires_at,policy='delete',principal=None):
        from palimpsest.domains.lifecycle.retention import authorize, timestamp
        timestamp(expires_at)
        if policy not in {'delete', 'suppress', 'hold'}:
            raise ValueError('unsupported retention policy')
        with self.store.transaction() as db:
            row = authorize(self.store, db, fact_id, principal)
            if row['conflict_status'] == 'retention_purged':
                raise ValueError('memory not available')
            db.execute('INSERT INTO retention VALUES(?,?,?) ON CONFLICT(fact_id) DO UPDATE SET expires_at=?,policy=?',(fact_id,expires_at,policy,expires_at,policy))
        return {'fact_id':fact_id,'expires_at':expires_at,'policy':policy}
    def purge_expired(self,now=None):
        raise ValueError('purge_expired is disabled; use retention_preview then explicitly confirmed retention_execute')
    def _check_observability_scope(self):
        if (self.store._path, self.store.namespace, self.store.workspace) != self._observability_scope:
            raise ValueError('observability scope changed; create a new research layer')
        # Reset observed optional health when configured dependencies change.
        # Keep references (rather than ids) so object-id reuse cannot inherit health.
        # Retired upstream engines are refused by Service; a stray selector here
        # must not silently reconfigure retrieval either.
        from palimpsest.domains.lifecycle.retired import check_environment
        check_environment(os.environ)
        configuration = (self.vector_provider, self.vector_store)
        previous = self._observability_configuration
        if previous is None or configuration[0] is not previous[0] or configuration[1] is not previous[1]:
            self._metrics.component('vector', 'unknown' if all(x is not None for x in configuration[:2]) else 'disabled')
        self._observability_configuration = configuration

    def _observe_core_health(self):
        # Bounded schema/read probe, no inventory scan or network/provider call.
        # This does not promise write availability or database integrity.
        from contextlib import closing
        from pathlib import Path
        import sqlite3
        try:
            target = Path(self.store._path).resolve().as_uri() + '?mode=ro'
            # Store._connection may create a missing DB on a writable Store.
            # Health must not create one or join an in-flight writer transaction.
            with closing(sqlite3.connect(target, uri=True, timeout=0.1)) as db:
                db.execute('SELECT id FROM memories LIMIT 0')
        except Exception:
            self._metrics.component('core_store', 'unavailable')
        else:
            self._metrics.component('core_store', 'available')

    def observability_snapshot(self, *, principal=None, trusted_local=False):
        """Scope-admin aggregate export, not a registered public operation.

        Counts include all principals in this server-owned scope. Only a verified
        admin (or an explicit trusted-local collector) may read them. The owning
        transport must authenticate Principal objects before calling this method.
        """
        from palimpsest.domains.storage.security import CredentialRegistry, RoleError
        if principal is None:
            if trusted_local is not True:
                raise RoleError('diagnostic capability required')
        elif getattr(principal, 'role', None) != 'admin':
            raise RoleError('diagnostic capability required')
        else:
            CredentialRegistry.require(principal, 'admin', self.store.workspace)
        self._check_observability_scope()
        self._observe_core_health()
        return self._metrics.snapshot()

    def research_health(self):
        self._check_observability_scope()
        self._observe_core_health()
        components = self._metrics.health()
        return {'status': 'ok' if components['core_store'] == 'available' else 'unavailable',
                'features': ['consolidation','uncertainty','reconsolidation','graph','clarification','embeddings','meld_merge','redaction_retention'],
                'configured_memory_backend': 'deterministic', 'external_engines': [],
                'retired_backends': {'hms': 'retired in 0.6.0; native fts5+bsc+entity retrieval only'},
                'upstream_controls_authorization': False, 'components': components,
                'health_semantics': 'core_read_probe_and_last_optional_retrieval_observation'}
