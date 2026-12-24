"""Repository-local lexical postings; deterministic candidates before source reads."""
import hashlib,json,math,re
from pathlib import Path
from palimpsest.domains.operations.storage import execute_schema_script
STOP={'the','a','an','and','or','to','for','with','in','of','fix','change','code','service','function','method','class','return','def','self','this','is','it','on','from'}
POLICY='coding-rank-v3'

def terms(text):
    out=set()
    # Output is set-valued; normalize each exact spelling once per call.
    # Keep case-sensitive spellings distinct until camel/acronym splitting.
    for token in dict.fromkeys(re.findall(r'[A-Za-z_][A-Za-z_0-9]*',text)):
        out.add(token.casefold())
        split=re.sub(r'([a-z0-9])([A-Z])',r'\1 \2',token)
        split=re.sub(r'([A-Z])([A-Z][a-z])',r'\1 \2',split)
        out.update(t.casefold() for t in re.split(r'[_\s]+',split) if t)
    return out-STOP

def identifiers(text):
    out=set()
    # Identifier output is set-valued; repeated exact spellings add no evidence.
    for token in dict.fromkeys(re.findall(r'[A-Za-z_][A-Za-z_0-9]*',text)):
        folded=token.casefold()
        if folded not in STOP:
            out.add(re.sub(r'[^a-z0-9]','',folded))
    return out

def schema(db):
    execute_schema_script(db, """
    CREATE TABLE IF NOT EXISTS code_context_documents (
      symbol_id INTEGER PRIMARY KEY, repository_id INTEGER NOT NULL,
      fingerprint TEXT NOT NULL, names TEXT NOT NULL, path_terms TEXT NOT NULL,
      body_terms TEXT NOT NULL, identifiers TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS code_context_postings (
      repository_id INTEGER NOT NULL, symbol_id INTEGER NOT NULL, term TEXT NOT NULL,
      field TEXT NOT NULL, PRIMARY KEY(repository_id,symbol_id,term,field)
    );
    CREATE INDEX IF NOT EXISTS context_posting_lookup ON code_context_postings(repository_id,term);
    """)

def refresh_documents(index,db,rid,budget=None):
    db.execute('DELETE FROM code_context_postings WHERE repository_id=? AND symbol_id NOT IN (SELECT id FROM code_symbols WHERE repository_id=?)',(rid,rid))
    db.execute('DELETE FROM code_context_documents WHERE repository_id=? AND symbol_id NOT IN (SELECT id FROM code_symbols WHERE repository_id=?)',(rid,rid))
    rows=db.execute("SELECT s.*,f.path,f.hash,d.fingerprint FROM code_symbols s JOIN code_files f ON f.id=s.file_id LEFT JOIN code_context_documents d ON d.symbol_id=s.id WHERE s.repository_id=? ORDER BY f.path,s.line",(rid,)).fetchall()
    root=Path(index._repo_root(rid,db));cache={};path_tokens={}
    for row in rows:
        if budget is not None: budget.check('sql_or_validation')
        fingerprint=POLICY+':'+row['hash']+':'+str(row['line'])+':'+row['qualified_name']
        if row['fingerprint']==fingerprint: continue
        if row['path'] not in cache:
            text=None
            data=index._read_source(root,row['path'])
            if budget is not None: budget.check('source_read')
            if data is not None and hashlib.sha256(data).hexdigest()==row['hash']:
                text=index._safe_text(data)
            cache[row['path']]=text.splitlines() if text is not None else None
        lines=cache[row['path']]
        if lines is None: continue
        body='\n'.join(lines[row['line']-1:min(row['end_line'],row['line']+29)])
        if row['path'] not in path_tokens:
            paths=terms(row['path'])
            path_tokens[row['path']]=(paths,json.dumps(sorted(paths)))
        paths,path_json=path_tokens[row['path']]
        names=terms(row['name']);body_tokens=terms(body)
        ids=identifiers(row['name'])
        db.execute('INSERT OR REPLACE INTO code_context_documents VALUES(?,?,?,?,?,?,?)',(row['id'],rid,fingerprint,json.dumps(sorted(names)),path_json,json.dumps(sorted(body_tokens)),json.dumps(sorted(ids))))
        db.execute('DELETE FROM code_context_postings WHERE repository_id=? AND symbol_id=?',(rid,row['id']))
        for field,values in [('name',names),('path',paths),('body',body_tokens)]:
            if budget is not None: budget.check('sql_or_validation')
            db.executemany('INSERT INTO code_context_postings VALUES(?,?,?,?)',[(rid,row['id'],t,field) for t in sorted(values)])

def candidates(index,rid,task,maximum=300):
    query=terms(task); ids=identifiers(task)
    if not query: return []
    ordered=sorted(query)[:64];marks=','.join('?' for _ in ordered)
    with index._conn(write=False) as db:
        total=db.execute('SELECT COUNT(*) FROM code_context_documents WHERE repository_id=?',(rid,)).fetchone()[0]
        frequencies={r['term']:r['n'] for r in db.execute(f'SELECT term,COUNT(DISTINCT symbol_id) n FROM code_context_postings WHERE repository_id=? AND term IN ({marks}) GROUP BY term',[rid,*ordered])}
        rows=db.execute(f"""SELECT s.*,f.path,f.hash,f.revision,d.names,d.path_terms,d.body_terms,d.identifiers,
            SUM(CASE p.field WHEN 'name' THEN 8 WHEN 'path' THEN 3 ELSE 1 END) preliminary
            FROM code_context_postings p JOIN code_symbols s ON s.id=p.symbol_id
            JOIN code_files f ON f.id=s.file_id JOIN code_context_documents d ON d.symbol_id=s.id
            WHERE p.repository_id=? AND p.term IN ({marks})
            GROUP BY s.id ORDER BY preliminary DESC,f.path,s.line LIMIT ?""",[rid,*ordered,max(1,min(maximum,1000))]).fetchall()
    # The full task is invariant within this admitted candidate snapshot.
    folded_task=task.casefold()
    # Only query matches can affect this request; release all other decoded tokens.
    ranked=[];weights={};path_sets={};test_paths={};body_sets={};name_sets={};identifier_sets={}
    def weight(term):
        if term not in weights:
            weights[term]=1+math.log((total+1)/(frequencies.get(term,0)+1))
        return weights[term]
    for row in rows:
        item=dict(row);name_json=item.pop('names')
        # Identical symbol metadata shares immutable tokens within this request only.
        if name_json not in name_sets:
            name_sets[name_json]=frozenset(query.intersection(json.loads(name_json)))
        names=name_sets[name_json]
        path_json=item.pop('path_terms')
        # Immutable token sets are shared only within this admitted candidate snapshot.
        if path_json not in path_sets:
            path_sets[path_json]=frozenset(query.intersection(json.loads(path_json)))
        paths=path_sets[path_json]
        body_json=item.pop('body_terms')
        # Identical stored bodies share immutable tokens only within this request.
        if body_json not in body_sets:
            body_sets[body_json]=frozenset(query.intersection(json.loads(body_json)))
        body=body_sets[body_json];identifier_json=item.pop('identifiers')
        if identifier_json not in identifier_sets:
            identifier_sets[identifier_json]=frozenset(ids.intersection(json.loads(identifier_json)))
        name_ids=identifier_sets[identifier_json]
        nm=query&names;pm=query&paths;bm=query&body;matched=nm|pm|bm
        exact=bool(ids&name_ids); qualified=row['qualified_name'].casefold() in folded_task
        # Single common body mentions are insufficient; exact identifier/path is strong support.
        if not nm and not pm and (len(matched)<2 or len(matched)/len(query)<.3):continue
        score=sum(8*weight(t) for t in nm)+sum(2*weight(t) for t in pm)+sum(.6*weight(t) for t in bm)
        if exact:score+=16
        if qualified:score+=8
        if row['kind']=='module':score*=.03
        if row['kind']=='class' and '.' not in row['qualified_name']:score*=.2
        # Path classification is invariant within this admitted candidate snapshot.
        if row['path'] not in test_paths:
            test_paths[row['path']]=bool(re.search(r'(^|/)(test[^/]*|tests?)(/|\.|$)',row['path']))
        if test_paths[row['path']] and not exact:score*=.2
        item['score']=round(score,4);item['reasons']=(['exact_identifier'] if exact else [])+(['qualified_symbol'] if qualified else [])+['name:'+t for t in sorted(nm)]+['path:'+t for t in sorted(pm)]+['body:'+t for t in sorted(bm)]
        item['ranking_policy']=POLICY
        ranked.append(item)
    ranked=sorted(ranked,key=lambda x:(-x['score'],x['path'],x['line']))
    floor=ranked[0]['score']*.5 if ranked else 0
    return [row for row in ranked if row['score']>=floor]
