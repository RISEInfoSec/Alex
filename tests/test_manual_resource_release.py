import copy,csv,importlib.util,json
from pathlib import Path
import pytest
from alex.resource_types import release_record,digest
from tests.test_manual_resources import ROWS,approved

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('manual_release_runner',ROOT/'scripts/release_discovery_backlog.py')
runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)

def test_manual_decision_must_match_stored_assessment_and_submission():
    r=copy.deepcopy(ROWS[0]);d={'decision':'approved','candidate_id':r['candidate_id'],'content_sha256':r['content_sha256'],
        'submission_id':'TEST-ONLY','revision':1,'batch':34,'collection':'m3aawg','user_id':'test',
        'recommendation_snapshot':json.dumps({'resource_assessment_sha256':r['resource_assessment_sha256'],'content_sha256':r['content_sha256']})}
    s={'id':'TEST-ONLY','revision':1,'batch':34,'collection':'m3aawg','user_id':'test','payload_hash':'1'*64}
    assert release_record(r,d,s)['authorization']['route']=='human_approved'
    d['recommendation_snapshot']='{}'
    with pytest.raises(ValueError,match='assessment'):release_record(r,d,s)

def test_existing_release_path_keeps_actual_resource_type(tmp_path,monkeypatch):
    r=approved(ROWS[0]);data={'release_id':'TEST-ONLY','publication_approved':True,'approval_basis':'Synthetic test approval only',
        'source_review_commit':'test','records':[r],'records_sha256':digest([r])}
    m=tmp_path/'request.json';m.write_text(json.dumps(data));c=tmp_path/'corpus.csv';c.write_text('title,authors,doi,source_url\nOriginal,Author,,https://example.org/original\n')
    x=tmp_path/'exclusions.json';x.write_text('{"schema_version":1,"records":[]}');receipt=tmp_path/'receipt.json'
    monkeypatch.setattr(runner,'source_check',lambda *args:{'status':'passed','synthetic_test':True})
    result=runner.release(m,c,receipt,x,{},write=True)
    rows=list(csv.DictReader(c.open()))
    assert result['records_added']==1 and rows[1]['document_type']=='best_practice_guide'
    assert rows[1]['total_quality_score']=='' and rows[0]['title']=='Original'
    assert runner.release(m,c,receipt,x,{},write=True)['already_applied']

def test_policy_approval_alone_writes_nothing(tmp_path):
    r=copy.deepcopy(ROWS[0]);data={'release_id':'TEST-ONLY','publication_approved':True,'approval_basis':'Policy only',
        'source_review_commit':'test','records':[r],'records_sha256':digest([r])}
    m=tmp_path/'request.json';m.write_text(json.dumps(data));c=tmp_path/'corpus.csv';c.write_text('title,authors\nOriginal,Author\n');before=c.read_bytes()
    with pytest.raises(ValueError,match='human approval'):runner.release(m,c,tmp_path/'receipt.json',tmp_path/'unused.json',{},write=True)
    assert c.read_bytes()==before and not (tmp_path/'receipt.json').exists()


@pytest.mark.parametrize('drift', [False, True])
def test_guide_edition_replaces_only_its_verified_predecessor(tmp_path, monkeypatch, drift):
    from alex.resource_types import HASH_FIELDS, corpus_value, dry_run

    config = tmp_path/'config'
    manifests = config/'content_review_releases'
    manifests.mkdir(parents=True)
    (config/'quality_weights.json').write_text('{}')
    (config/'corpus_exclusions.json').write_text('{"schema_version":1,"records":[]}')
    corpus = tmp_path/'data/accepted_classified.csv'
    corpus.parent.mkdir()
    corpus.write_text('title,authors,source_url\nPeer,Author,https://example.org/peer\n')

    def manifest(name, row):
        value = {'release_id':name,'source_review_commit':'TEST','approval_basis':'Synthetic test vote',
                 'publication_approved':True,'records':[row],'records_sha256':digest([row])}
        (manifests/(name+'.json')).write_text(json.dumps(value))

    def fake_source(row, *_):
        return {'source_url':row['source_url'],'resource_sha256':row['source_revalidation']['expected_sha256']}

    monkeypatch.setattr(runner, 'source_check', fake_source)
    old = approved(ROWS[0])
    manifest('approved-01', old)
    runner.release_pending(tmp_path, write=True)
    before = list(csv.DictReader(corpus.open()))
    prior = before[1]
    new = copy.deepcopy(old)
    new.update(candidate_id='new-edition', source_url='https://example.org/edition-2.pdf',
               publication_date='2026-11-20', publication_version='2')
    new['content_sha256'] = digest({key:new.get(key,'') for key in HASH_FIELDS})
    assessment = new['resource_assessment']
    assessment.update(content_sha256=new['content_sha256'], publication_date=new['publication_date'],
                      publication_version=new['publication_version'], source_sha256='2'*64,
                      replacement={'operation':'replace_one_published_edition','predecessor_release_id':'approved-01',
                          'predecessor_candidate_id':old['candidate_id'],'predecessor_content_sha256':old['content_sha256'],
                          'predecessor_assessment_sha256':old['resource_assessment_sha256'],
                          'predecessor_corpus_row_sha256':digest(prior),'predecessor_source_url':old['source_url'],
                          'predecessor_edition':old['publication_date'],'replacement_edition':new['publication_date']})
    new['resource_assessment_sha256'] = digest(assessment)
    h = new['content_sha256']
    a = new['resource_assessment_sha256']
    new['preflight']['content_sha256'] = h
    for check in new['preflight']['checks'].values():
        check['content_sha256'] = h
    new['preflight']['checks']['quality']['evidence']['resource_assessment_sha256'] = a
    new['taxonomy']['content_sha256'] = h
    new['taxonomy']['evidence']['resource_assessment_sha256'] = a
    new['target'] = corpus_value(new)
    new['target_schema']['content_sha256'] = h
    new['target_schema']['evidence']['target_record_sha256'] = digest(dry_run(new))
    manifest('approved-02', approved(new))
    if drift:
        prior['publication_version']='changed after review'
        with corpus.open('w',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=list(prior))
            writer.writeheader()
            writer.writerows(before)
        snapshot=corpus.read_bytes()
        result=runner.release_pending(tmp_path, write=True)[1]
        assert 'predecessor differs' in result['held'][0]['reason']
        assert result['existing_records_modified']==0 and corpus.read_bytes()==snapshot
        return
    result=runner.release_pending(tmp_path, write=True)[1]
    assert result['records_added']==0 and result['existing_records_modified']==1 and not result['held']
    after=list(csv.DictReader(corpus.open()))
    assert len(after)==len(before) and all(after[0][key]==value for key,value in before[0].items())
    assert after[1]['review_candidate_id']=='new-edition'
    assert after[1]['source_url']==new['source_url']
    replay=runner.release_pending(tmp_path, write=True)
    assert all(r['already_applied'] for r in replay)
    assert list(csv.DictReader(corpus.open()))==after
