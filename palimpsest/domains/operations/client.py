"""Global and offline clients using the same Service contract."""
from __future__ import annotations
import json, uuid
from pathlib import Path
from palimpsest.domains.storage.identity import Identity, Policy

class LocalClient:
    def __init__(self, service, identity, policy=None):
        self.service=service; self.identity=identity; self.policy=policy or Policy()
    def _visible(self, rows): return [r for r in rows if self.policy.can_view(self.identity,r)]
    def search_hybrid(self, query, *, limit=5, prefetch=False, as_of=None):
        """Return the complete scoped evidence/abstention envelope."""
        return self.service.dispatch(
            'search_hybrid',
            {'query': query, 'limit': limit, 'prefetch': prefetch, 'as_of': as_of},
            principal=self.identity,
        )
    def search(self, query, limit=5):
        out=self.service.dispatch('search_hybrid',{'query':query,'limit':limit*4}, principal=self.identity)
        return self._visible(out.get('results',[]))[:limit]
    def remember(self, content, source, category='general', visibility='global', **kwargs):
        if not self.policy.authorize(self.identity,'remember',visibility): raise PermissionError('visibility policy denied')
        scoped_source=self.identity.agent+':'+source
        return self.service.dispatch('remember',{'content':content,'source':scoped_source,'category':category,'visibility':visibility,**kwargs}, principal=self.identity)
    def bsc_association_recall(self, subject, relation, *, limit=5, prefetch=False):
        """Return the complete scoped literal-association evidence envelope."""
        return self.service.dispatch(
            'bsc_association_recall',
            {'subject': subject, 'relation': relation, 'limit': limit, 'prefetch': prefetch},
            principal=self.identity,
        )
    def bsc_sequence_recall(self, episode, *, limit=32, prefetch=False, from_position=0):
        """Return explicit episode positions, citations and ambiguity metadata."""
        return self.service.dispatch(
            'bsc_sequence_recall',
            {'episode': episode, 'limit': limit, 'prefetch': prefetch,
             **({'from_position': from_position} if type(from_position) is not int or from_position != 0 else {})},
            principal=self.identity,
        )

    def bsc_put_association(self, subject, relation, value, *, role=None, memory_id=None, dimensions=8192, expires_at=None, request_id=None):
        args = {"subject": subject, "relation": relation, "value": value}
        if role is not None: args["role"] = role
        if memory_id is not None: args["memory_id"] = memory_id
        if dimensions != 8192: args["dimensions"] = dimensions
        if expires_at is not None: args["expires_at"] = expires_at
        if request_id is not None: args["request_id"] = request_id
        return self.service.dispatch("bsc_put_association", args, principal=self.identity)

    def bsc_query_association(self, subject, relation, candidates, *, role=None, dimensions=8192):
        args = {"subject": subject, "relation": relation, "candidates": candidates}
        if role is not None: args["role"] = role
        if dimensions != 8192: args["dimensions"] = dimensions
        return self.service.dispatch("bsc_query_association", args, principal=self.identity)

    def bsc_put_sequence(self, items, *, memory_id=None, dimensions=8192, expires_at=None, request_id=None):
        args = {"items": items}
        if memory_id is not None: args["memory_id"] = memory_id
        if dimensions != 8192: args["dimensions"] = dimensions
        if expires_at is not None: args["expires_at"] = expires_at
        if request_id is not None: args["request_id"] = request_id
        return self.service.dispatch("bsc_put_sequence", args, principal=self.identity)

    def bsc_query_sequence(self, sequence, *, dimensions=8192):
        args = {"sequence": sequence}
        if dimensions != 8192: args["dimensions"] = dimensions
        return self.service.dispatch("bsc_query_sequence", args, principal=self.identity)

    def bsc_invalidate_projection(self, *, projection_id=None, memory_id=None, document_name=None, request_id=None):
        args = {}
        if projection_id is not None: args["projection_id"] = projection_id
        if memory_id is not None: args["memory_id"] = memory_id
        if document_name is not None: args["document_name"] = document_name
        if request_id is not None: args["request_id"] = request_id
        return self.service.dispatch("bsc_invalidate_projection", args, principal=self.identity)

    def bsc_rebuild_projections(self, *, scope=None, request_id=None):
        args = {}
        if scope is not None: args["scope"] = scope
        if request_id is not None: args["request_id"] = request_id
        return self.service.dispatch("bsc_rebuild_projections", args, principal=self.identity)

    def bsc_purge_expired(self, *, request_id=None):
        args = {}
        if request_id is not None: args["request_id"] = request_id
        return self.service.dispatch("bsc_purge_expired", args, principal=self.identity)

    def bsc_recover_projections(self, *, projection_id=None, memory_id=None, request_id=None):
        args = {}
        if projection_id is not None: args["projection_id"] = projection_id
        if memory_id is not None: args["memory_id"] = memory_id
        if request_id is not None: args["request_id"] = request_id
        return self.service.dispatch("bsc_recover_projections", args, principal=self.identity)

    def health(self): return self.service.dispatch('health',{})

class OfflineClient(LocalClient):
    def __init__(self, service, identity, policy, outbox):
        super().__init__(service,identity,policy); self.outbox=Path(outbox); self.outbox.parent.mkdir(parents=True,exist_ok=True)
    def queue_remember(self, content, source, category='general', visibility='global', **kwargs):
        if not self.policy.authorize(self.identity,'remember',visibility): raise PermissionError('visibility policy denied')
        row={'op':'remember','content':content,'source':self.identity.agent+':'+source,'category':category,'visibility':visibility,'owner_agent':self.identity.agent,'owner_deployment':self.identity.deployment,'args':kwargs,'request_id':str(uuid.uuid4())}
        with self.outbox.open('a',encoding='utf-8') as f: f.write(json.dumps(row)+'\n')
    def pending(self): return len(self.outbox.read_text(encoding='utf-8').splitlines()) if self.outbox.exists() else 0
    def sync(self):
        if not self.outbox.exists(): return {'applied':0,'failed':0}
        applied=failed=0; remain=[]
        for line in self.outbox.read_text(encoding='utf-8').splitlines():
            try:
                row=json.loads(line)
                if row.get('owner_agent', self.identity.agent) != self.identity.agent or row.get('owner_deployment', self.identity.deployment) != self.identity.deployment:
                    raise PermissionError('offline principal mismatch')
                args={'content':row['content'],'source':row['source'],'category':row['category'],'visibility':row['visibility'],'owner_agent':self.identity.agent,'owner_deployment':self.identity.deployment,'request_id':row['request_id'],**row.get('args',{})}
                self.service.dispatch('remember',args, principal=self.identity); applied+=1
            except Exception: failed+=1; remain.append(line)
        self.outbox.write_text(('\n'.join(remain)+'\n') if remain else '',encoding='utf-8')
        return {'applied':applied,'failed':failed}


class RemoteClient:
    """Small dependency-free client for the authenticated global HTTP API."""
    def __init__(self, endpoint, token, identity):
        self.endpoint=endpoint.rstrip('/'); self.token=token; self.identity=identity
    def _request(self, operation, args):
        import urllib.request
        body=json.dumps({'operation':operation,'args':args}).encode()
        headers={'Authorization':'Bearer '+self.token,'Content-Type':'application/json','X-Palimpsest-Agent':self.identity.agent,'X-Palimpsest-Deployment':self.identity.deployment,'X-Palimpsest-Workspace':self.identity.workspace}
        req=urllib.request.Request(self.endpoint+'/v1/dispatch',data=body,headers=headers,method='POST')
        from urllib.error import HTTPError
        from palimpsest.domains.retrieval.read_overload import READ_OPERATIONS, raise_read_overload
        try:
            with urllib.request.urlopen(req,timeout=5) as r: return json.loads(r.read())['result']
        except HTTPError as error:
            if operation in READ_OPERATIONS:
                raise_read_overload(error)
            raise
    def search_hybrid(self, query, *, limit=5, prefetch=False, as_of=None):
        """Return the complete authenticated evidence/abstention envelope."""
        return self._request('search_hybrid', {
            'query': query, 'limit': limit, 'prefetch': prefetch, 'as_of': as_of,
        })
    def search(self,query,limit=5):
        response = self._request('search_hybrid',{'query':query,'limit':limit})
        return response.get('results', []) if isinstance(response, dict) else response
    def bsc_association_recall(self, subject, relation, *, limit=5, prefetch=False):
        """Return the complete authenticated literal-association envelope."""
        return self._request('bsc_association_recall', {
            'subject': subject, 'relation': relation, 'limit': limit, 'prefetch': prefetch,
        })
    def bsc_sequence_recall(self, episode, *, limit=32, prefetch=False, from_position=0):
        """Return authenticated explicit positions and ambiguity, not chronology."""
        return self._request('bsc_sequence_recall', {
            'episode': episode, 'limit': limit, 'prefetch': prefetch,
            **({'from_position': from_position} if type(from_position) is not int or from_position != 0 else {}),
        })

    def bsc_put_association(self, subject, relation, value, *, role=None, memory_id=None, dimensions=8192, expires_at=None, request_id=None):
        args = {"subject": subject, "relation": relation, "value": value}
        if role is not None: args["role"] = role
        if memory_id is not None: args["memory_id"] = memory_id
        if dimensions != 8192: args["dimensions"] = dimensions
        if expires_at is not None: args["expires_at"] = expires_at
        if request_id is not None: args["request_id"] = request_id
        return self._request("bsc_put_association", args)

    def bsc_query_association(self, subject, relation, candidates, *, role=None, dimensions=8192):
        args = {"subject": subject, "relation": relation, "candidates": candidates}
        if role is not None: args["role"] = role
        if dimensions != 8192: args["dimensions"] = dimensions
        return self._request("bsc_query_association", args)

    def bsc_put_sequence(self, items, *, memory_id=None, dimensions=8192, expires_at=None, request_id=None):
        args = {"items": items}
        if memory_id is not None: args["memory_id"] = memory_id
        if dimensions != 8192: args["dimensions"] = dimensions
        if expires_at is not None: args["expires_at"] = expires_at
        if request_id is not None: args["request_id"] = request_id
        return self._request("bsc_put_sequence", args)

    def bsc_query_sequence(self, sequence, *, dimensions=8192):
        args = {"sequence": sequence}
        if dimensions != 8192: args["dimensions"] = dimensions
        return self._request("bsc_query_sequence", args)

    def bsc_invalidate_projection(self, *, projection_id=None, memory_id=None, document_name=None, request_id=None):
        args = {}
        if projection_id is not None: args["projection_id"] = projection_id
        if memory_id is not None: args["memory_id"] = memory_id
        if document_name is not None: args["document_name"] = document_name
        if request_id is not None: args["request_id"] = request_id
        return self._request("bsc_invalidate_projection", args)

    def bsc_rebuild_projections(self, *, scope=None, request_id=None):
        args = {}
        if scope is not None: args["scope"] = scope
        if request_id is not None: args["request_id"] = request_id
        return self._request("bsc_rebuild_projections", args)

    def bsc_purge_expired(self, *, request_id=None):
        args = {}
        if request_id is not None: args["request_id"] = request_id
        return self._request("bsc_purge_expired", args)

    def bsc_recover_projections(self, *, projection_id=None, memory_id=None, request_id=None):
        args = {}
        if projection_id is not None: args["projection_id"] = projection_id
        if memory_id is not None: args["memory_id"] = memory_id
        if request_id is not None: args["request_id"] = request_id
        return self._request("bsc_recover_projections", args)

    def context_packet(self, query, budget=2000, negative=None):
        args = {'query': query, 'budget': budget, 'negative': negative or []}
        return self._request('context_packet', args)
    def remember(self,content,source,category='general',visibility='global',**kwargs): return self._request('remember',{'content':content,'source':source,'category':category,'visibility':visibility,**kwargs})
    def health(self):
        import urllib.request
        req=urllib.request.Request(self.endpoint+'/v1/health',headers={'Authorization':'Bearer '+self.token})
        from urllib.error import HTTPError
        from palimpsest.domains.retrieval.read_overload import raise_read_overload
        try:
            with urllib.request.urlopen(req,timeout=5) as r: return json.loads(r.read())
        except HTTPError as error:
            raise_read_overload(error)
