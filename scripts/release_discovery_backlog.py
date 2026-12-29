"""Release an explicitly authorized, evidence-bound backlog, holding failures per item."""
from __future__ import annotations
import argparse,contextlib,csv,hashlib,io,json,os,re,signal,sys,tempfile,time,unicodedata
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
import requests
from bs4 import BeautifulSoup
from jsonschema import Draft202012Validator
from alex.editorial_exclusions import record_keys,load_keys
from alex.pipelines import classify,publish
from alex.pipelines.content_review_release import digest

GATES=('format','access','metadata','duplicates','quality','schema')
HASH_FIELDS=('title','authors','year','doi','source_url','abstract','document_type')

def require(ok,message):
    if not ok:raise ValueError(message)

def target_value(target,name,default=''):
    """Read either the classified-row shape or the supported public-paper shape."""
    aliases={'authors':'author','abstract':'summary','Category':'category',
        'Investigation_Type':'investigation_type','OSINT_Source_Types':'osint_source',
        'retrieved_at':'retrieved','Seminal_Flag':'seminal'}
    if name in target:return target[name]
    value=target.get(aliases.get(name,''),default)
    if name=='OSINT_Source_Types' and isinstance(value,list):return '; '.join(value)
    if name=='Seminal_Flag' and isinstance(value,bool):return 'TRUE' if value else 'FALSE'
    return value

def corpus_target(row):
    """Return the classified CSV shape; public payloads are never written as inputs."""
    t=row['target']
    if 'author' not in t and 'summary' not in t:
        result=dict(t)
        if row.get('authorization',{}).get('staging_receipt') is not None:
            result['review_candidate_id']=row['candidate_id']
            result['review_content_sha256']=row['content_sha256']
        if row['source_revalidation'].get('reader_verification',{}).get('use_source_url') is True:
            result['verified_public_link']=t['source_url']
        return result
    tags=row['taxonomy']['evidence']['classification'];q=row['preflight']['checks']['quality']['evidence']
    return {
        'title':t['title'],'authors':target_value(t,'authors'),'year':t['year'],
        'venue':t.get('venue',''),'Category':tags['Category'],
        'Investigation_Type':tags['Investigation_Type'],
        'OSINT_Source_Types':'; '.join(tags['OSINT_Source_Types']),
        'source_url':t['source_url'],'doi':t.get('doi',''),
        'abstract':target_value(t,'abstract'),
        'Seminal_Flag':target_value(t,'Seminal_Flag'),
        'Quality_Tier':t.get('quality_tier',''),
        'citation_count':t.get('citation_count'),
        'total_quality_score':q['quality_score'],
        'retrieved_at':row.get('schema_retrieved_at',''),
        'collection_source':t.get('collection_source',''),
        'collection_url':t.get('collection_url',''),
        'apwg_year':t.get('apwg_year',''),
        'publication_year_source':t.get('publication_year_source',''),
        'apwg_source_url':t.get('apwg_source_url',''),
        'inclusion_path':t.get('inclusion_path',''),
        'review_candidate_id':t.get('review_candidate_id',row['candidate_id']),
        'review_content_sha256':t.get('review_content_sha256',row['content_sha256']),
    }

def check_retained_staging(row):
    """Promotion of an observed owner decision and its private evidence, not a new vote."""
    t=row['target']; a=row['authorization']; receipt=a['staging_receipt']
    require(a['route']=='human_approved' and a['decision']=='approved' and row['document_type']=='research_paper',
            'Retained staging approval required')
    for name in ('candidate_id','evidence_hash','document_hash'):
        require(bool(re.fullmatch(r'[0-9a-f]{64}',receipt[name])), 'Invalid staging receipt '+name)
    require(row['candidate_id']==receipt['candidate_id'] and
            re.fullmatch(r'alex-[0-9a-f]{24}',receipt['export_id']) and
            receipt['review_url']=='https://alex-research-review.neil-schwartzm917549.chatgpt.site/discovery-review/'+row['candidate_id'],
            'Staging receipt identity mismatch')
    require(datetime.fromisoformat(receipt['decided_at']).tzinfo is not None, 'Staging decision has no time zone')
    require(receipt['checks']==dict.fromkeys(('access','format','metadata','quality','relevance'),'pass'),
            'Unresolved retained-source staging checks')
    require(digest(t)==row['content_sha256'] and
            all(str(t.get(k,'')).strip() for k in ('title','authors','year','venue','source_url')),
            'Retained catalogue projection changed or is incomplete')
    reader=row['source_revalidation']
    require(reader['kind']=='verified_reader_link' and reader['expected_sha256']==receipt['document_hash'],
            'Retained document evidence mismatch')
    source=receipt['original_source_url']
    require(source==t['source_url'] or
            (str(t.get('doi','')).startswith('10.') and t.get('publication_date_source')==t['source_url']
             and urlsplit(source).hostname==urlsplit(t['source_url']).hostname
             and urlsplit(source).path.endswith('/'+t['doi']+'.pdf')),
            'Retained source does not match the canonical listing')
    tags=row['taxonomy']['evidence']['classification']
    Draft202012Validator(classify.CLASSIFICATION_SCHEMA).validate(tags)
    require(t['Category']==tags['Category'] and t['Investigation_Type']==tags['Investigation_Type'] and
            t['OSINT_Source_Types']=='; '.join(tags['OSINT_Source_Types']), 'Catalogue taxonomy mismatch')


def check_record(row,weights):
    if row.get('authorization',{}).get('staging_receipt') is not None:
        check_retained_staging(row)
        return
    from alex.resource_types import TYPES, validate_release
    if row.get('document_type') in TYPES:
        validate_release(row)
        return
    h=row['content_sha256'];t=row['target']
    require(row['document_type']=='research_paper','Unsupported resource type')
    reviewed={k:row['document_type'] if k=='document_type' else target_value(t,k) for k in HASH_FIELDS}
    require(digest(reviewed)==h,'Reviewed content changed')
    pf=row['preflight'];require(pf['status']=='passed' and pf['content_sha256']==h,'Preflight held or stale')
    for name in GATES:
        c=pf['checks'][name]
        require(c['status']=='passed' and c['content_sha256']==h and c.get('checked_at') and c.get('evidence'),'Missing/stale gate '+name)
    tax=row['taxonomy'];require(tax['status']=='passed' and tax['content_sha256']==h,'Taxonomy held')
    tags=tax['evidence']['classification'];Draft202012Validator(classify.CLASSIFICATION_SCHEMA).validate(tags)
    require(target_value(t,'Category')==tags['Category'] and target_value(t,'Investigation_Type')==tags['Investigation_Type'] and target_value(t,'OSINT_Source_Types')=='; '.join(tags['OSINT_Source_Types']),'Target taxonomy changed')
    a=row['authorization'];q=pf['checks']['quality']['evidence']
    require(q['quality_core_term_gate']=='pass' and q['quality_relevance_gate']=='pass','Quality hard gate')
    if a['route']=='human_approved':
        require(a['decision']=='approved' and a['submission'].get('payload_hash') and a['submission'].get('id'),'Missing completed approval')
        require(float(q['quality_score'])>=float(q['quality_review_threshold']),'Below existing review threshold')
    elif a['route']=='existing_regular_automatic_acceptance':
        require(a['manual_vote_required'] is False and len(a['request_id'])==64,'Invalid automatic handoff')
        threshold=float(weights['preprint_auto_include_threshold'])
        require(float(q['quality_auto_threshold'])==threshold and float(q['quality_score'])>=threshold,'Below existing automatic threshold')
        require('arxiv.org/' in t['source_url'],'Unsupported automatic route')
    else:raise ValueError('Unknown authorization route')
    if t.get('total_quality_score') not in (None,''):
        require(float(t['total_quality_score'])==float(q['quality_score']),'Target score changed')
    require(row['target_schema']['status']=='passed' and row['target_schema']['content_sha256']==h,'Missing target proof')

def check_target(row):
    # The staging promotion's complete bibliographic projection and taxonomy
    # are digest-checked in check_retained_staging, not a legacy paid fixture.
    if row.get('authorization',{}).get('staging_receipt') is not None:
        return
    from alex.resource_types import TYPES, validate_release
    if row.get('document_type') in TYPES:
        validate_release(row)
        return
    t=dict(row['target']);h=row['content_sha256'];tags=row['taxonomy']['evidence']['classification']
    # Rebuild the current publisher input from either the classified-row shape
    # used by earlier requests or the publisher's supported public-paper shape.
    value={k:target_value(t,k) for k in ('title','authors','year','doi','source_url','abstract','venue','collection_source','collection_url')}
    value['retrieved_at']=row['schema_retrieved_at'];value.update(tags)
    value['OSINT_Source_Types']='; '.join(tags['OSINT_Source_Types']);value['citation_count']=t.get('citation_count')
    q=row['preflight']['checks']['quality']['evidence']
    value['total_quality_score']=t.get('total_quality_score',q['quality_score'])
    value['Seminal_Flag']=target_value(t,'Seminal_Flag')
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp);(root/'data').mkdir()
        with (root/'data/accepted_classified.csv').open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=list(value));w.writeheader();w.writerow(value)
        with patch.object(publish,'root_file',lambda *parts:root.joinpath(*parts)),patch.object(publish,'generate',lambda *args:None),contextlib.redirect_stdout(io.StringIO()):publish.run()
        result=json.loads((root/'data/papers.json').read_text())
    require(len(result)==1 and digest(result[0])==row['target_schema']['evidence']['target_record_sha256'],'Current publisher target differs')
    if 'author' in t or 'summary' in t:
        provenance={'inclusion_path','review_candidate_id','review_content_sha256'}
        require(result[0]=={k:v for k,v in t.items() if k not in provenance},'Public target payload changed')
    json.dumps(result,allow_nan=False)

@contextlib.contextmanager
def deadline():
    def expired(*args):raise TimeoutError('Source request exceeded 20 seconds')
    old=signal.signal(signal.SIGALRM,expired);signal.alarm(20)
    try:yield
    finally:signal.alarm(0);signal.signal(signal.SIGALRM,old)

def reader_link_receipt(row):
    """Accept a fresh, operator-observed public link for an already verified paper."""
    t=row['target'];src=row['source_revalidation'];proof=src['reader_verification']
    use_source=proof.get('use_source_url') is True
    approved_url=t['source_url'] if use_source or not t.get('doi') else 'https://doi.org/'+t['doi']
    require(row['authorization']['route']=='human_approved','Reader verification requires a human-approved paper')
    require(src['url']==approved_url and proof['content_sha256']==row['content_sha256'],
            'Reader verification does not match the approved paper and link')
    format_evidence=row['preflight']['checks']['format']['evidence']
    prior=format_evidence.get('document_sha256') or format_evidence.get('retrieved_text_evidence_sha256','')
    require(re.fullmatch(r'[0-9a-f]{64}',prior) and prior==src['expected_sha256'],
            'Previously verified full paper evidence missing')
    require(proof['title']==t['title'] and proof['document_type']=='text/html',
            'Reader verification does not identify the reviewed paper')
    final=urlsplit(proof['resolved_url'])
    require(final.scheme=='https' and final.hostname and not final.username and not final.password,
            'Invalid observed publisher URL')
    if use_source:
        require(final.hostname==urlsplit(approved_url).hostname,'Observed source redirect changed host')
    checked=datetime.fromisoformat(proof['checked_at'])
    require(checked.tzinfo and 0 <= (datetime.now(timezone.utc)-checked).total_seconds() <= 86400,
            'Reader link verification is more than 24 hours old')
    return {'source_url':approved_url,'resolved_url':proof['resolved_url'],
            'kind':'operator_verified_public_reader_link','checked_at':proof['checked_at'],
            'retained_document_sha256':prior}


def source_check(row,get,origins):
    if row['source_revalidation'].get('kind')=='verified_reader_link':
        return reader_link_receipt(row)
    src=row['source_revalidation'];url=src['url'];u=urlsplit(url)
    require(u.scheme=='https' and u.hostname and not u.username and not u.password,'Invalid source URL')
    time.sleep(max(0,2-(time.monotonic()-origins.get(u.netloc,0))))
    try:
        with deadline():r=get(url,timeout=20,allow_redirects=False,headers={'User-Agent':'ALEX-ContentReview/1.0 (+https://github.com/RISEInfoSec/Alex)'})
    finally:origins[u.netloc]=time.monotonic()
    r.raise_for_status();body=r.content
    require(r.status_code==200,'Source unavailable')
    actual=hashlib.sha256(body).hexdigest()
    if src.get('kind','exact_pdf')=='exact_pdf':
        require(body.startswith(b'%PDF') and actual==src['expected_sha256'],'Approved PDF unavailable or changed')
    elif src['kind']=='exact_resource_html':
        require(actual==src['expected_sha256'],'Assessed resource changed; reconcile a new version before release')
        require(len(BeautifulSoup(body,'html.parser').get_text(' ',strip=True))>=200,'Substantive resource text unavailable')
    elif src['kind']=='verified_fulltext_html':
        text=BeautifulSoup(body,'html.parser').get_text(' ',strip=True)
        def normal(s):return re.sub(r'[^a-z0-9]+','',unicodedata.normalize('NFKC',s).casefold())
        normalized=normal(text)
        require(all(normal(s) in normalized for s in src['required_markers']),'Verified full-text identity markers missing')
        require(normal(row['target']['abstract']) in normalized,'Complete reviewed abstract missing or changed')
        require(len(text)>10000,'Full article text unavailable')
    else:raise ValueError('Unknown source validation kind')
    return {'source_url':url,'http_status':r.status_code,'resource_sha256':actual,'kind':src.get('kind','exact_pdf'),'bytes':len(body),'checked_at':datetime.now(timezone.utc).isoformat()}

def edition_replacement(row):
    replacement = row.get('resource_assessment', {}).get('replacement')
    if replacement is None:
        return None
    require(row['document_type'] == 'best_practice_guide'
            and replacement.get('operation') == 'replace_one_published_edition'
            and row['authorization']['route'] == 'human_approved', 'Invalid guide edition replacement')
    release_id = replacement.get('predecessor_release_id', '')
    require(re.fullmatch(r'approved-[a-z0-9-]+', release_id), 'Invalid predecessor release ID')
    require(row['publication_date'] == replacement['replacement_edition']
            and row['publication_date'] > replacement['predecessor_edition']
            and row['source_url'] != replacement['predecessor_source_url']
            and row['candidate_id'] != replacement['predecessor_candidate_id'], 'Guide revision must identify a new edition')
    return replacement


def predecessor_key(replacement):
    return (replacement['predecessor_release_id'], replacement['predecessor_candidate_id'],
            replacement['predecessor_content_sha256'])


def replacement_position(row, replacement, existing, receipt_dir):
    release_id, candidate_id, content_hash = predecessor_key(replacement)
    proof_path = receipt_dir / (release_id + '.json')
    require(proof_path.is_file(), 'Predecessor publication receipt missing')
    proof = json.loads(proof_path.read_text())
    require(proof['release_id'] == release_id and sum(
        item['candidate_id'] == candidate_id and item['content_sha256'] == content_hash
        for item in proof['released']) == 1, 'Predecessor publication proof changed')
    positions = [i for i, entry in enumerate(existing) if entry.get('review_candidate_id') == candidate_id]
    require(len(positions) == 1, 'Expected one published predecessor')
    index = positions[0]
    old = existing[index]
    require(digest(old) == replacement['predecessor_corpus_row_sha256']
            and old.get('review_content_sha256') == content_hash
            and old.get('resource_assessment_sha256') == replacement['predecessor_assessment_sha256']
            and old['source_url'] == replacement['predecessor_source_url']
            and old['publication_date'] == replacement['predecessor_edition']
            and all(old.get(field) == str(row['target'].get(field, ''))
                    for field in ('title', 'authors', 'doi', 'document_type', 'collection_source')),
            'Published predecessor differs from the reviewed edition')
    return index


def confirmed_replacements(plans, receipt_dir):
    """Read edition lineage only from an applied, content-bound release receipt."""
    successors = {}
    for _, request in plans:
        receipt = receipt_dir / (request['release_id'] + '.json')
        for row in request['records']:
            if not row.get('resource_assessment', {}).get('replacement') or not receipt.exists():
                continue
            proof = json.loads(receipt.read_text())
            applied = next((r for r in proof['released'] if r['candidate_id'] == row['candidate_id']), None)
            if applied is None:
                continue
            check_record(row, {})
            replacement = edition_replacement(row)
            require(request.get('publication_approved') is True
                    and proof['release_id'] == request['release_id']
                    and digest(request['records']) == request['records_sha256'] == proof['records_sha256']
                    and applied['content_sha256'] == row['content_sha256']
                    and applied.get('supersedes') == replacement
                    and applied['authorization'] == row['authorization']
                    and applied['fresh_source_proof']['source_url'] == row['source_url']
                    and applied['fresh_source_proof']['resource_sha256'] == row['source_revalidation']['expected_sha256'],
                    'Applied edition replacement receipt changed')
            key = predecessor_key(replacement)
            require(key not in successors, 'Two releases replace the same edition')
            successors[key] = (request['release_id'], row)
    return successors


def replacement_still_published(key, successors, present):
    visited = set()
    while key in successors:
        require(key not in visited, 'Cyclic edition replacement history')
        visited.add(key)
        release_id, row = successors[key]
        current = present.get(row['candidate_id'])
        if current is not None:
            require(current.get('review_content_sha256') == row['content_sha256']
                    and current.get('resource_assessment_sha256') == row['resource_assessment_sha256']
                    and current['source_url'] == row['source_url'], 'Published successor edition changed')
            return True
        key = (release_id, row['candidate_id'], row['content_sha256'])
    return False


def release(manifest,corpus,receipt,exclusions,weights,get=requests.get,write=False,superseded=None):
    data=json.loads(Path(manifest).read_text());rows=data['records'];receipt=Path(receipt);corpus=Path(corpus)
    require(data.get('publication_approved') is True and data.get('approval_basis') and digest(rows)==data['records_sha256'],'Authorization/digest mismatch')
    require(len({r['candidate_id'] for r in rows})==len(rows),'Duplicate request identity')
    for r in rows:check_record(r,weights);check_target(r);edition_replacement(r)
    csv.field_size_limit(100000000)
    with corpus.open(newline='') as f:reader=csv.DictReader(f);fields=list(reader.fieldnames);existing=list(reader)
    if receipt.exists():
        prior=json.loads(receipt.read_text());require(prior['records_sha256']==data['records_sha256'],'Receipt changed')
        present={r.get('review_candidate_id'):r for r in existing}
        deleted=load_keys(Path(exclusions))
        requested={r['candidate_id']:r for r in rows};repaired=0
        for released in prior['released']:
            current=present.get(released['candidate_id'])
            if current is not None:
                require(current.get('review_content_sha256')==released['content_sha256'],'Released row changed')
                request=requested[released['candidate_id']]
                if 'author' in request['target'] or 'summary' in request['target']:
                    canonical=corpus_target(request)
                    changed=False
                    for key,value in canonical.items():
                        expected='' if value is None else str(value)
                        if current.get(key,'')!=expected:
                            current[key]=value;changed=True
                    repaired+=int(changed)
                continue
            target=requested[released['candidate_id']]['target']
            key=(data['release_id'],released['candidate_id'],released['content_sha256'])
            if replacement_still_published(key,superseded or {},present):
                continue
            require(bool(record_keys(target)&deleted),'Released row missing without a published deletion receipt')
        if write and repaired:
            fields=list(dict.fromkeys(fields+[k for current in existing for k in current]))
            temp=corpus.with_suffix('.release.tmp')
            with temp.open('w',newline='') as f:
                w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(existing)
            temp.replace(corpus)
        return {**prior,'already_applied':True,'records_repaired':repaired}
    keys=set().union(*(record_keys(r) for r in existing));excluded=load_keys(Path(exclusions));origins={};added=[];held=[]
    before = len(existing)
    replaced = 0
    for r in rows:
        try:
            k=record_keys(r['target']);require(not k&excluded,'Explicit human exclusion')
            replacement = edition_replacement(r)
            position = None
            if replacement is None:
                require(not k&keys,'Current corpus/release duplicate')
            else:
                position = replacement_position(r,replacement,existing,receipt.parent)
                require(not any(k & record_keys(old) or old.get('review_candidate_id') == r['candidate_id']
                                for i, old in enumerate(existing) if i != position), 'Additional edition duplicate')
            proof=source_check(r,get,origins)
        except (ValueError,requests.RequestException,TimeoutError) as exc:
            status=getattr(getattr(exc,'response',None),'status_code',None)
            held.append({'candidate_id':r['candidate_id'],'content_sha256':r['content_sha256'],'title':r['target']['title'],'source_url':r['source_revalidation']['url'],'reason':str(exc),'http_status':status,'approval_preserved':True})
            print('HELD',r['candidate_id'],type(exc).__name__,status,flush=True);continue
        target = corpus_target(r)
        item = {k:r[k] for k in ('candidate_id','content_sha256','authorization')}
        item['fresh_source_proof'] = proof
        if position is None:
            existing.append(target)
            keys.update(k)
        else:
            existing[position] = target
            keys = set().union(*(record_keys(old) for old in existing))
            item['supersedes'] = replacement
            replaced += 1
        added.append(item)
        fields = list(dict.fromkeys(fields + list(target)))
        print('VALIDATED',r['candidate_id'],flush=True)
    result={'release_id':data['release_id'],'records_sha256':data['records_sha256'],'approval_basis':data['approval_basis'],'source_review_commit':data['source_review_commit'],'records_before':before,'records_added':len(added)-replaced,'records_after':len(existing),'existing_records_modified':replaced,'checked_at':datetime.now(timezone.utc).isoformat(),'released':added,'held':held}
    if write:
        temp=corpus.with_suffix('.release.tmp')
        with temp.open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(existing)
        temp.replace(corpus);receipt.parent.mkdir(parents=True,exist_ok=True);receipt.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    return result

def release_pending(root=Path('.'),write=False):
    """Consume immutable approved-* requests; retain one receipt per request."""
    root=Path(root);weights=json.loads((root/'config/quality_weights.json').read_text())
    plans=[]
    for manifest in sorted((root/'config/content_review_releases').glob('approved-*.json')):
        request=json.loads(manifest.read_text())
        require(request['release_id']==manifest.stem,'Release identity/path mismatch')
        plans.append((manifest,request))
    receipts=root/'data/content_review_release_receipts'
    successors=confirmed_replacements(plans,receipts)
    return [release(manifest,root/'data/accepted_classified.csv',receipts/manifest.name,
                    root/'config/corpus_exclusions.json',weights,write=write,superseded=successors)
            for manifest,_ in plans]

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pending-approved',action='store_true')
    args=parser.parse_args()
    if args.pending_approved:
        result=release_pending(write=True)
    else:
        result=release('config/content_review_releases/2026-11-01-discovery-backlog.json','data/accepted_classified.csv','data/content_review_release_receipts/2026-11-01-discovery-backlog.json','config/corpus_exclusions.json',json.loads(Path('config/quality_weights.json').read_text()),write=True)
    print(json.dumps(result,ensure_ascii=False,indent=2))

