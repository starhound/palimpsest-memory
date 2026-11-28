"""Fixed-scope read-only inventory for the local operator UI.

Uses established authenticated Service operations, never raw SQL. An inventory
is an inspection surface, not a retrieval-eligibility or current-truth claim.
"""
import hashlib
import hmac
import json
import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone

class InvalidRequest(ValueError):
    pass


RECORD_FIELDS = frozenset({'id','content','category','status','created_at','t_valid',
    't_invalid','provenance_status','stale_status','visibility','confidence','trust',
    'parent_id','superseded_by','conflict_status','memory_type','vector_revision',
    'provenance_complete','provenance_version','filtered_reason','source_revision_state'})

LIFECYCLE_FACETS = ('status', 'provenance_status', 'stale_status', 'conflict_status')


def lifecycle_facet_value(row, field):
    # The service's lifecycle vocabulary treats an explicit null conflict
    # marker as "none". Missing and other null labels remain unavailable.
    if field == 'conflict_status' and field in row and row[field] is None:
        return 'none'
    value = row.get(field)
    return str(value) if isinstance(value, str) and value else 'unknown'


def creation_month(value):
    """UTC month of a stored ISO creation date, never a sampled growth series."""
    if not isinstance(value,str) or not value.strip():
        return 'unknown'
    try:
        stamp=datetime.fromisoformat(value.replace('Z','+00:00'))
        if stamp.tzinfo is None:
            stamp=stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).strftime('%Y-%m')
    except (ValueError,OverflowError):
        return 'unknown'


def safe_record(row):
    result={k:v for k,v in row.items() if k in RECORD_FIELDS}
    entities=row.get('entities',[])
    if isinstance(entities,list):
        result['entities']=[{k:x[k] for k in ('name','type') if k in x}
                            if isinstance(x,dict) else str(x)[:200] for x in entities[:100]]
    return result


def safe_field_diff(value):
    """Keep only the bounded, backend-authorized correction diff contract."""
    if (not isinstance(value, dict) or value.get('version') != 'correction-field-diff-v1'
            or value.get('basis') != 'current-stored-revisions'
            or value.get('status') not in {'available', 'unavailable'}
            or not isinstance(value.get('fields'), dict)):
        return None
    fields={}
    for name,change in list(value['fields'].items())[:8]:
        if name not in {'content','category','visibility','t_valid','t_invalid'} or not isinstance(change,dict):
            continue
        item={}
        for side in ('old','new'):
            side_value=change.get(side)
            if side_value is None or isinstance(side_value,str) and len(side_value)<=512:
                item[side]=side_value
        for key in ('old_omitted_bytes','new_omitted_bytes','prefix_chars','suffix_chars'):
            number=change.get(key)
            if type(number) is int and 0<=number<=10_000_000:
                item[key]=number
        if type(change.get('truncated')) is bool:
            item['truncated']=change['truncated']
        if 'old' in item or 'new' in item:
            fields[name]=item
    return {'version':'correction-field-diff-v1','basis':'current-stored-revisions',
        'status':value['status'],'fields':fields}


class Inventory:
    """Bounded short-lived snapshot, with explicit filtering and pagination."""
    def __init__(self, backend):
        self.backend=backend
        self.lock=threading.RLock()
        self.rows=None
        self.loaded=0
        self.snapshot=None
        self.sampled_at=None

    def _load(self, *, force=False):
        with self.lock:
            if not force and self.rows is not None and time.monotonic()-self.loaded<10:
                return self.rows,self.snapshot,self.sampled_at
            result=self.backend.read('list_facts',{})
            if (not isinstance(result,dict) or result.get('has_more') or
                not isinstance(result.get('results'),list) or len(result['results'])>10000):
                raise ValueError('inventory unavailable or incomplete')
            rows=[];ids=set()
            for row in result['results']:
                if (not isinstance(row,dict) or not isinstance(row.get('id'),str)
                    or not 0<len(row['id'])<=128 or row['id'] in ids
                    or row.get('status')!='active' or not isinstance(row.get('content'),str)):
                    raise ValueError('invalid inventory')
                ids.add(row['id']);rows.append(safe_record(row))
            if 'total' in result and result['total']!=len(rows):
                raise ValueError('incomplete inventory')
            rows.sort(key=lambda r:(str(r.get('created_at','')),r['id']),reverse=True)
            self.snapshot=hashlib.sha256(json.dumps(rows,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            self.rows=rows;self.loaded=time.monotonic()
            self.sampled_at=datetime.now(timezone.utc).isoformat()
            return rows,self.snapshot,self.sampled_at

    def representations(self, snapshot, fact_ids):
        """Return verified service-generated vectors for this exact UI snapshot."""
        with self.lock:
            rows,current_snapshot,_=self._load(force=True)
            if not hmac.compare_digest(snapshot,current_snapshot):
                raise InvalidRequest('inventory changed')
            by_id={row['id']:row for row in rows}
            if any(ident not in by_id for ident in fact_ids):
                raise InvalidRequest('record unavailable')
            requested=[by_id[ident] for ident in fact_ids]
            response=self.backend.read('memory_representations',{'fact_ids':fact_ids})
            # Verify after potentially expensive encoding with a fresh inventory
            # request. This catches content edits, visibility changes, deletion,
            # and ordinary session revocation before releasing vectors.
            latest,latest_snapshot,_=self._load(force=True)
            latest_by_id={row['id']:row for row in latest}
            if not hmac.compare_digest(snapshot,latest_snapshot):
                self.rows=None
                self.loaded=0
                raise InvalidRequest('inventory changed')
            expected={'version':'atlas-representations-v1','encoding':'bsc-encode-text-v1',
                'dimensions':8192,'basis':'derived_from_current_authorized_content',
                'retrieval_used':False}
            if (not isinstance(response,dict)
                    or any(response.get(k)!=v for k,v in expected.items())
                    or set(response)!=(set(expected)|{'items'})
                    or not isinstance(response.get('items'),list)
                    or len(response['items'])!=len(requested)):
                raise ValueError('invalid representation response')
            verified=[]
            for old,item in zip(requested,response['items'],strict=True):
                if (not isinstance(item,dict) or item.get('memory_id')!=old['id']
                        or item.get('memory_id') not in latest_by_id
                        or not hmac.compare_digest(item.get('content_sha256',''),
                            hashlib.sha256(old['content'].encode('utf-8')).hexdigest())
                        or not hmac.compare_digest(hashlib.sha256(old['content'].encode('utf-8')).hexdigest(),
                            hashlib.sha256(latest_by_id[item['memory_id']]['content'].encode('utf-8')).hexdigest())):
                    self.rows=None
                    self.loaded=0
                    raise ValueError('representation source changed')
                status=item.get('status')
                if status=='encoded':
                    if (set(item)!={'memory_id','content_sha256','status','vector_hex'}
                            or not isinstance(item.get('vector_hex'),str)
                            or not re.fullmatch(r'[0-9a-f]{2048}',item['vector_hex'])):
                        raise ValueError('invalid representation vector')
                elif status in {'source_limit','empty','batch_limit','unavailable'}:
                    if set(item)!={'memory_id','content_sha256','status'}:
                        raise ValueError('invalid representation status')
                else:
                    raise ValueError('invalid representation status')
                verified.append(item)
            result=dict(response,items=verified)
            if len(json.dumps(result,separators=(',',':')).encode('utf-8'))>80*1024:
                raise ValueError('representation response exceeds limit')
            return result

    def browse(self, args):
        if set(args)-{'page','page_size','query','category','provenance',
                      'lifecycle_status','provenance_status','stale_status','conflict_status'}:
            raise InvalidRequest('unsupported inventory filter')
        page=args.get('page',1);size=args.get('page_size',25)
        if type(page) is not int or not 1<=page<=100000 or type(size) is not int or not 1<=size<=100:
            raise InvalidRequest('invalid inventory page')
        filters={k:args.get(k,'') for k in ('query','category','provenance',
            'lifecycle_status','provenance_status','stale_status','conflict_status')}
        if any(not isinstance(v,str) or len(v)>200 for v in filters.values()):
            raise InvalidRequest('invalid inventory filter')
        rows,snapshot,sampled=self._load()
        query=filters['query'].strip().casefold()
        found=[r for r in rows if (not query or query in r['content'].casefold())
            and (not filters['category'] or r.get('category')==filters['category'])
            and (not filters['provenance'] or r.get('provenance_status')==filters['provenance'])
            and all(not filters[f'{key}_status'] or
                    lifecycle_facet_value(r,f'{key}_status')==filters[f'{key}_status']
                    for key in ('provenance','stale','conflict'))
            and (not filters['lifecycle_status'] or
                 str(r.get('status') or 'unknown')==filters['lifecycle_status'])]
        start=(page-1)*size
        return {'items':found[start:start+size],'total':len(found),'page':page,'page_size':size,
            'pages':(len(found)+size-1)//size,'snapshot':snapshot,'sampled_at':sampled,
            'scope_semantics':'active scoped inventory; excludes canaries, not context eligibility'}

    def overview(self, *, refresh=False):
        """Read summary; refresh=True bypasses the 10-second inventory cache."""
        if type(refresh) is not bool:
            raise InvalidRequest('refresh must be a boolean')
        health=self.backend.read('health',{})
        lifecycle=self.backend.read('lifecycle_summary',{})
        maintenance=self.backend.read('maintenance_report',{})
        backend=self.backend.read('research_health',{})
        rows,snapshot,sampled=self._load(force=refresh)
        def counts(field):return dict(sorted(Counter(str(r.get(field) or 'unknown') for r in rows).items()))
        lifecycle_facets={('lifecycle_status' if field=='status' else field):dict(sorted(Counter(
            lifecycle_facet_value(row,field) for row in rows).items()))
            for field in LIFECYCLE_FACETS}
        health_keys={'status','version','commit','active_facts','namespace','workspace','integrity_check','collection_activity_enabled',
            'entities','episodes','database_identity','native_engine','journal_mode','schema_version'}
        native_hms=health.get('native_hms')
        health={k:v for k,v in health.items() if k in health_keys}
        hybrid=native_hms.get('default_hybrid') if isinstance(native_hms,dict) else None
        if isinstance(hybrid,str) and 0<len(hybrid)<=128:
            health['native_hms']={'default_hybrid':hybrid}
        # Lifecycle and maintenance are aggregate read contracts, never source text.
        if not isinstance(lifecycle,dict) or not isinstance(lifecycle.get('counts'),dict):
            raise ValueError('invalid lifecycle summary')
        return {'health':health,'lifecycle':lifecycle,'maintenance':maintenance,
            'backend':{k:backend[k] for k in ('configured_memory_backend','components','health_semantics') if k in backend},
            'inventory':{'total_active':len(rows),'lifecycle_filter_contract':'active-inventory-exact-v1',
                'by_category':counts('category'),
                'by_provenance':counts('provenance_status'),'by_visibility':counts('visibility'),
                'by_lifecycle':lifecycle_facets,
                'by_creation_month':dict(sorted(Counter(creation_month(r.get('created_at')) for r in rows).items())),
                'newest_created_at':rows[0].get('created_at') if rows else None,
                'oldest_created_at':rows[-1].get('created_at') if rows else None,
                'snapshot':snapshot,'sampled_at':sampled},
            'limitations':['Health active_facts/entities/episodes are database-wide; inventory and lifecycle are current credential scope.',
                'Inventory lists active stored records, including records excluded from context; canaries are excluded.',
                'Lifecycle provenance/stale/conflict aggregates include historical scoped records, not only this active inventory.',
                'Sources, deleted content, raw audit payloads, provider credentials and other scopes are not exposed.',
                'Read operations are sampled separately, not one atomic cross-operation snapshot; inventory cache TTL is 10 seconds.',
                'An imported/current label is not independent verification of present truth; UI never repairs or promotes records.']}

    def observe_graph(self, graph):
        # Expire only after a successful scoped graph read. This is not admission:
        # detail must still load the ordinary scoped inventory. Arbitrary detail
        # IDs never force provider reads merely by missing the cached allowlist.
        if not isinstance(graph,dict) or not isinstance(graph.get('nodes'),list):
            return
        nodes=graph['nodes'][:120]
        ids={n['memory_id'] for n in nodes if isinstance(n,dict)
            and n.get('type')=='memory' and isinstance(n.get('memory_id'),str)
            and 0<len(n['memory_id'])<=128}
        overview=graph.get('overview',{})
        omitted=overview.get('omitted_records',[]) if isinstance(overview,dict) else []
        if isinstance(omitted,list):
            ids.update(n['memory_id'] for n in omitted[:20] if isinstance(n,dict)
                and isinstance(n.get('memory_id'),str) and 0<len(n['memory_id'])<=128)
        with self.lock:
            if self.rows is not None and ids-{r['id'] for r in self.rows}:
                self.rows=None
                self.loaded=0

    def detail(self,args):
        ident=args.get('id')
        section=args.get('section')
        if (set(args) not in ({'id'},{'id','section'})
                or ('section' in args and (not isinstance(section,str) or section not in {'record','provenance','history'}))
                or not isinstance(ident,str) or not 0<len(ident)<=128):
            raise InvalidRequest('invalid record identifier')
        rows,_,_=self._load()
        if ident not in {r['id'] for r in rows}:raise InvalidRequest('record unavailable in active inventory')
        if section is not None:
            value=self._detail_section(section,ident)
            return {'id':ident,'section':section,section:value}
        record=self._detail_record(ident)
        provenance=self._detail_provenance(ident)
        history=self._detail_history(ident)
        return {'record':record,'provenance':provenance,'history':history}

    def _detail_section(self,section,ident):
        if section=='record':return self._detail_record(ident)
        if section=='provenance':return self._detail_provenance(ident)
        if section=='history':return self._detail_history(ident)
        raise InvalidRequest('unsupported record section')

    def _detail_record(self,ident):
        record=self.backend.read('inspect',{'id':ident})
        if not isinstance(record,dict) or record.get('id')!=ident or record.get('status')!='active':
            raise ValueError('record no longer active')
        return safe_record(record)

    def _detail_provenance(self,ident):
        provenance=self.backend.read('provenance_inspect',{'id':ident})
        if not isinstance(provenance,dict) or provenance.get('id',ident)!=ident:
            raise ValueError('provenance identity mismatch')
        prov_fields={'id','status','provenance_status','classification','policy_version','provenance_complete',
            'provenance_hash','provenance_version','eligible','reason','repairable','repair_reason'}
        return {k:v for k,v in provenance.items() if k in prov_fields}

    def _detail_history(self,ident):
        history=self.backend.read('correction_history',{'id':ident,'limit':100})
        if (not isinstance(history,dict) or history.get('fact_id')!=ident
                or not isinstance(history.get('events'),list)):
            raise ValueError('invalid history identity or shape')
        event_fields={'event_id','old_fact_id','new_fact_id','parent_id','successor_id','request_id',
            'created_at','t_valid','new_content_sha256','old_content_sha256','content_sha256'}
        safe_events=[]
        for event in history['events'][:100]:
            if not isinstance(event,dict):continue
            item={k:v for k,v in event.items() if k in event_fields}
            if 'field_diff' in event:
                item['field_diff']=safe_field_diff(event['field_diff'])
            safe_events.append(item)
        return {'events':safe_events,'event_count':history.get('event_count') if type(history.get('event_count')) is int and history['event_count']>=0 else None,
            'truncated':history.get('truncated') if type(history.get('truncated')) is bool else None,
            'content_redacted':True}
