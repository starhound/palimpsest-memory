"""Dashboard browse is inspection, not an empty semantic search."""
import unittest
import hashlib
from adapters import local_ui
Inventory = getattr(local_ui, 'Inventory', None)

class Source:
    def __init__(self):self.calls=[]
    def read(self,operation,args):
        self.calls.append((operation,args))
        if operation=='list_facts':return {'results':[
            {'id':'b','content':'second record','category':'project','provenance_status':'imported','visibility':'workspace','created_at':'2026-02-01','status':'active','source':'PRIVATE_RAW_SOURCE'},
            {'id':'a','content':'first record','category':'general','provenance_status':'verified','visibility':'global','created_at':'2026-01-01','status':'active','owner_agent':'PRIVATE_OWNER'}]}
        if operation=='inspect':return {'id':args['id'],'content':'first record','source':'PRIVATE_RAW_SOURCE','status':'active'}
        if operation=='provenance_inspect':return {'id':args['id'],'provenance_status':'verified'}
        if operation=='correction_history':return {'fact_id':args['id'],'events':[]}
        if operation=='memory_representations':return {'version':'atlas-representations-v1','encoding':'bsc-encode-text-v1','dimensions':8192,
            'basis':'derived_from_current_authorized_content','retrieval_used':False,'items':[
                {'memory_id':ident,'content_sha256':hashlib.sha256(next(r['content'] for r in self.read('list_facts',{})['results'] if r['id']==ident).encode()).hexdigest(),
                 'status':'encoded','vector_hex':'0'*2048} for ident in args['fact_ids']]}
        if operation=='health':return {'active_facts':3,'status':'ok','entities':5}
        if operation=='lifecycle_summary':return {'counts':{'active':2,'all':4},'provenance':{'verified':2,'legacy':2}}
        if operation=='maintenance_report':return {'automatic_mutation':False,'healthy':False,'actions':[{'kind':'provenance','count':2}]}
        if operation=='research_health':return {'configured_memory_backend':'deterministic','components':{'core_store':'available','vector':'disabled'}}
        raise AssertionError(operation)

class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(Inventory, 'dashboard inspection surface is missing')
    def test_browse_without_query_and_filters_have_exact_totals(self):
        s=Source();inventory=Inventory(s)
        page=inventory.browse({'page':1,'page_size':1})
        self.assertEqual(page['total'],2);self.assertEqual(page['pages'],2);self.assertEqual(page['items'][0]['id'],'b')
        self.assertNotIn('source',page['items'][0]);self.assertEqual(inventory.browse({'page':2,'page_size':1})['items'][0]['id'],'a')
        self.assertEqual(inventory.browse({'category':'project'})['total'],1)
        self.assertEqual(inventory.browse({'provenance':'verified'})['total'],1)
        self.assertEqual(inventory.browse({'query':'first'})['total'],1)
        self.assertEqual(inventory.browse({'query':'unmatched'})['items'],[])
        self.assertEqual([x[0] for x in s.calls],['list_facts'])
        for args in [{'page':True},{'page':0},{'page_size':101},{'workspace':'foreign'},{'query':[]},{'page':100001}]:
            with self.subTest(args=args),self.assertRaises(ValueError):inventory.browse(args)
    def test_text_filter_is_trimmed_casefolded_literal_substring_before_pagination(self):
        class TextSource(Source):
            def read(self,operation,args):
                if operation=='list_facts':return {'results':[
                    {'id':'phrase','content':'Rotation guard restores the lease','status':'active'},
                    {'id':'quoted','content':'The label says "rotation guard" exactly','status':'active'},
                    {'id':'operator','content':'route AND retry is the literal text','status':'active'},
                    {'id':'symbol','content':'wildcard * and percent % are characters','status':'active'},
                    {'id':'casefold','content':'Straße policy','status':'active'},
                    {'id':'source-only','content':'No matching phrase in this content','source':'hidden-source-marker','status':'active'},
                ]}
                return super().read(operation,args)
        inventory=Inventory(TextSource())
        self.assertEqual({row['id'] for row in inventory.browse({'query':'  rotation guard  '})['items']},{'phrase','quoted'})
        self.assertEqual([row['id'] for row in inventory.browse({'query':'"rotation guard"'})['items']],['quoted'],
                         'quote characters are searched literally')
        self.assertEqual([row['id'] for row in inventory.browse({'query':'ROUTE AND RETRY'})['items']],['operator'],
                         'AND does not introduce operator behavior')
        self.assertEqual(inventory.browse({'query':'route OR retry'})['items'],[])
        self.assertEqual([row['id'] for row in inventory.browse({'query':'*'})['items']],['symbol'],
                         'asterisk is a literal character, not a wildcard')
        self.assertEqual([row['id'] for row in inventory.browse({'query':'%'})['items']],['symbol'])
        self.assertEqual([row['id'] for row in inventory.browse({'query':'STRASSE'})['items']],['casefold'],
                         'Unicode casefolding applies to stored content and the query')
        self.assertEqual(inventory.browse({'query':'hidden-source-marker'})['items'],[],
                         'text matching does not search source metadata')
        self.assertEqual(inventory.browse({'query':'   '})['total'],6,'whitespace-only text adds no constraint')
        second=inventory.browse({'query':'rotation guard','page':2,'page_size':1})
        self.assertEqual(second['total'],2);self.assertEqual(second['pages'],2);self.assertEqual(second['items'][0]['id'],'phrase')
    def test_active_lifecycle_facets_filter_exact_values_and_count_unknowns(self):
        class FacetSource(Source):
            def read(self,operation,args):
                if operation=='list_facts':
                    return {'results':[
                        {'id':'verified','content':'verified active','status':'active',
                         'provenance_status':'verified','stale_status':'current','conflict_status':'none'},
                        {'id':'legacy','content':'legacy active','status':'active',
                         'provenance_status':'legacy','stale_status':'unverifiable','conflict_status':'unresolved'},
                        {'id':'unknown','content':'missing metadata','status':'active'}]}
                return super().read(operation,args)
        source=FacetSource();inventory=Inventory(source)
        self.assertEqual([row['id'] for row in inventory.browse({'provenance_status':'legacy'})['items']],['legacy'])
        self.assertEqual([row['id'] for row in inventory.browse({'stale_status':'unverifiable'})['items']],['legacy'])
        self.assertEqual([row['id'] for row in inventory.browse({'conflict_status':'unresolved'})['items']],['legacy'])
        self.assertEqual({row['id'] for row in inventory.browse({'lifecycle_status':'active'})['items']},
                         {'unknown','legacy','verified'})
        self.assertEqual(inventory.browse({'provenance_status':'not-a-facet'})['items'],[])
        overview=inventory.overview()['inventory']['by_lifecycle']
        self.assertEqual(overview,{
            'lifecycle_status':{'active':3},
            'provenance_status':{'legacy':1,'unknown':1,'verified':1},
            'stale_status':{'current':1,'unknown':1,'unverifiable':1},
            'conflict_status':{'none':1,'unknown':1,'unresolved':1}})
        for name,counts in overview.items():
            self.assertEqual(sum(counts.values()),3,name)
    def test_overview_distinguishes_global_health_and_scope_counts(self):
        s=Source();i=Inventory(s);d=i.overview()
        self.assertEqual(d['health']['active_facts'],3);self.assertEqual(d['inventory']['total_active'],2)
        self.assertEqual(d['inventory']['lifecycle_filter_contract'],'active-inventory-exact-v1')
        self.assertEqual(d['lifecycle']['counts']['all'],4);self.assertEqual(sum(d['inventory']['by_category'].values()),2)
        self.assertEqual(d['backend']['components']['vector'],'disabled');self.assertTrue(d['limitations'])
    def test_overview_exposes_only_bounded_native_hybrid_metadata(self):
        class NativeSource(Source):
            def read(self,operation,args):
                if operation=='health':
                    return {'status':'ok','native_hms':{'default_hybrid':'lexical+bsc+entity',
                        'private_endpoint':'PRIVATE_PROVIDER_DETAIL'}}
                return super().read(operation,args)
        health=Inventory(NativeSource()).overview()['health']
        self.assertEqual(health['native_hms'],{'default_hybrid':'lexical+bsc+entity'})
        for invalid in (None,[],{'default_hybrid':[]},{'default_hybrid':'x'*129}):
            source=NativeSource();original=source.read
            source.read=lambda operation,args,value=invalid: {'status':'ok','native_hms':value} if operation=='health' else original(operation,args)
            self.assertNotIn('native_hms',Inventory(source).overview()['health'])

    def test_creation_month_counts_current_survivors_not_history(self):
        s=Source();d=Inventory(s).overview()['inventory']
        self.assertEqual(d['by_creation_month'],{'2026-01':1,'2026-02':1})
        for field in ('by_creation_month','by_category','by_provenance'):
            self.assertEqual(sum(d[field].values()),d['total_active'])
        self.assertEqual([x[0] for x in s.calls].count('list_facts'),1)

    def test_creation_month_handles_offsets_missing_invalid_and_sparse_months(self):
        dates=['2025-12-31T23:30:00-02:00','2026-03-01T00:30:00+02:00',
               '2026-05-15',None,'','not-a-date','2026-02-30',123,True,
               '9999-12-31T23:59:59-12:00']
        class DatedSource(Source):
            def read(self,operation,args):
                if operation=='list_facts':
                    return {'results':[{'id':str(n),'content':'survivor','status':'active',
                        'created_at':stamp} for n,stamp in enumerate(dates)]}
                return super().read(operation,args)
        d=Inventory(DatedSource()).overview()['inventory']
        self.assertEqual(d['by_creation_month'],{'2026-01':1,'2026-02':1,'2026-05':1,'unknown':7})
        self.assertEqual(d['by_category'],{'unknown':10})
        self.assertEqual(d['by_provenance'],{'unknown':10})
        self.assertEqual(sum(d['by_creation_month'].values()),10)

    def test_empty_insights_do_not_invent_months(self):
        class EmptySource(Source):
            def read(self,operation,args):
                return {'results':[]} if operation=='list_facts' else super().read(operation,args)
        d=Inventory(EmptySource()).overview()['inventory']
        self.assertEqual(d['total_active'],0)
        for field in ('by_creation_month','by_category','by_provenance'):
            self.assertEqual(d[field],{})

    def test_detail_only_for_current_listed_ids_and_no_raw_owner_source(self):
        s=Source();i=Inventory(s);d=i.detail({'id':'a'})
        self.assertEqual(d['record']['id'],'a');self.assertNotIn('source',d['record'])
        n=len(s.calls)
        with self.assertRaises(ValueError):i.detail({'id':'not-listed'})
        self.assertEqual(len(s.calls),n)
    def test_detail_sections_are_separate_bounded_reads_for_exact_active_id(self):
        s=Source();i=Inventory(s)
        record=i.detail({'id':'a','section':'record'})
        self.assertEqual(record['id'],'a');self.assertEqual(record['section'],'record')
        self.assertEqual(record['record']['id'],'a');self.assertNotIn('source',record['record'])
        self.assertEqual([op for op,_ in s.calls if op!='list_facts'],['inspect'])
        provenance=i.detail({'id':'a','section':'provenance'})
        self.assertEqual(provenance['id'],'a');self.assertEqual(provenance['section'],'provenance')
        self.assertEqual(provenance['provenance'],{'id':'a','provenance_status':'verified'})
        history=i.detail({'id':'a','section':'history'})
        self.assertEqual(history['id'],'a');self.assertEqual(history['section'],'history')
        self.assertEqual(history['history'],{'events':[],'event_count':None,'truncated':None,'content_redacted':True})
        self.assertEqual([op for op,_ in s.calls if op!='list_facts'],['inspect','provenance_inspect','correction_history'])
        before=len(s.calls)
        for args in ({'id':'a','section':'other'},{'id':'a','section':[]},{'id':'not-listed','section':'record'}):
            with self.subTest(args=args),self.assertRaises(ValueError):i.detail(args)
        self.assertEqual(len(s.calls),before,'invalid identity or section makes no extra provider reads')
    def test_detail_preserves_only_bounded_authorized_correction_diff_and_truncation_state(self):
        class DiffSource(Source):
            def read(self,operation,args):
                if operation=='correction_history':return {'fact_id':args['id'],'event_count':3,'truncated':True,'events':[
                    {'event_id':'evt','old_fact_id':'old','new_fact_id':'new','created_at':'2026-02-01T00:00:00Z',
                     'field_diff':{'version':'correction-field-diff-v1','basis':'current-stored-revisions','status':'available',
                         'fields':{'content':{'old':'before','new':'after','truncated':False},
                                   'private_actor_name':'do not expose'}}} ]}
                return super().read(operation,args)
        detail=Inventory(DiffSource()).detail({'id':'a'})
        self.assertEqual(detail['history']['event_count'],3)
        self.assertTrue(detail['history']['truncated'])
        event=detail['history']['events'][0]
        self.assertEqual(event['field_diff']['fields'],{'content':{'old':'before','new':'after','truncated':False}})
        self.assertNotIn('private_actor_name',event['field_diff']['fields'])
        class InvalidDiffSource(DiffSource):
            def read(self,operation,args):
                result=super().read(operation,args)
                if operation=='correction_history':
                    result['events'][0]['field_diff']={'version':'future','status':'available','fields':{'content':{'old':'secret'}}}
                return result
        invalid=Inventory(InvalidDiffSource()).detail({'id':'a'})['history']['events'][0]
        self.assertIsNone(invalid['field_diff'])
    def test_history_rejects_missing_or_mismatched_requested_fact_identity(self):
        class WrongHistorySource(Source):
            def __init__(self,history):super().__init__();self.history=history
            def read(self,operation,args):
                if operation=='correction_history':return self.history
                return super().read(operation,args)
        for label,history in (
            ('missing identity',{'events':[{'event_id':'private-event'}]}),
            ('mismatched identity',{'fact_id':'other-record','events':[{'event_id':'private-event'}]}),
        ):
            with self.subTest(label=label),self.assertRaisesRegex(ValueError,'invalid history identity or shape'):
                Inventory(WrongHistorySource(history)).detail({'id':'a','section':'history'})
    def test_explicit_overview_refresh_replaces_a_recent_inventory_cache(self):
        class ChangingSource(Source):
            changed=False
            def read(self,operation,args):
                if operation=='list_facts' and self.changed:
                    return {'results':[{'id':'new','content':'current source','status':'active'}]}
                return super().read(operation,args)
        source=ChangingSource();inventory=Inventory(source)
        first=inventory._load()[1]
        source.changed=True
        cached=inventory.overview()['inventory']
        self.assertEqual(cached['snapshot'],first,'default overview preserves the short cache')
        refreshed=inventory.overview(refresh=True)['inventory']
        self.assertNotEqual(refreshed['snapshot'],first)
        self.assertEqual(refreshed['total_active'],1)
    def test_unknown_list_shape_and_oversized_inventory_fail_not_empty(self):
        for result in [{}, {'results':[{'id':'x','status':'deleted'}]}, {'results':[],'has_more':True}]:
            s=Source();s.read=lambda *a:result
            with self.subTest(result=result),self.assertRaises(ValueError):Inventory(s).browse({})

class DashboardHTTPTests(unittest.TestCase):
    def test_authenticated_inspection_routes_and_arbitrary_dispatch_refusal(self):
        import http.cookiejar,json,tempfile,threading,urllib.request,urllib.error
        from pathlib import Path
        from adapters.local_ui import Viewer
        with tempfile.TemporaryDirectory() as d:
            source=Source()
            with Viewer(0,source,Path(d)/'login-code') as server:
                thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                client=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                def call(path,args):
                    q=urllib.request.Request('http://127.0.0.1:'+str(server.server_port)+path,data=json.dumps(args).encode(),headers={'Content-Type':'application/json','X-Palimpsest-UI':'1'})
                    try:r=client.open(q,timeout=3)
                    except urllib.error.HTTPError as exc:r=exc
                    with r:return r.status,json.load(r)
                try:
                    self.assertEqual(call('/api/memories',{})[0],401)
                    self.assertEqual(call('/api/overview',{})[0],401)
                    self.assertEqual(source.calls,[])
                    self.assertEqual(call('/api/login',{'code':server.code})[0],200)
                    self.assertEqual(call('/api/overview',{'refresh':'yes'})[0],400)
                    self.assertEqual(call('/api/overview',{'refresh':True})[0],200)
                    code,rows=call('/api/memories',{'page':1,'page_size':1})
                    self.assertEqual(code,200);self.assertEqual(rows['total'],2);self.assertEqual(len(rows['items']),1)
                    overview=call('/api/overview',{})[1]['inventory']
                    self.assertEqual(overview['total_active'],2)
                    self.assertEqual(overview['by_creation_month'],{'2026-01':1,'2026-02':1})
                    self.assertEqual(call('/api/memory',{'id':'a'})[1]['record']['id'],'a')
                    section_status,section=call('/api/memory',{'id':'a','section':'record'})
                    self.assertEqual((section_status,section['id'],section['section'],section['record']['id']),(200,'a','record','a'))
                    self.assertEqual(call('/api/memory',{'id':'a','section':'unknown'})[0],400)
                    inventory=call('/api/memories',{})[1]
                    status,representations=call('/api/atlas-representations',{'snapshot':inventory['snapshot'],'fact_ids':['a']})
                    self.assertEqual(status,200);self.assertEqual(representations['items'][0]['memory_id'],'a')
                    self.assertEqual(call('/api/atlas-representations',{'snapshot':'0'*64,'fact_ids':['a']})[0],409)
                    self.assertEqual(call('/api/atlas-representations',{'snapshot':inventory['snapshot'],'fact_ids':['not-listed']})[0],409)
                    n=len(source.calls)
                    self.assertEqual(call('/api/memories',{'workspace':'other'})[0],400)
                    self.assertEqual(call('/api/memory',{'id':'unlisted'})[0],400)
                    self.assertEqual(call('/api/overview',{'operation':'forget'})[0],400)
                    self.assertEqual(call('/api/dispatch',{'operation':'remember'})[0],400)
                    self.assertEqual(len(source.calls),n)
                finally:server.shutdown();thread.join(3)

if __name__=='__main__':unittest.main()
