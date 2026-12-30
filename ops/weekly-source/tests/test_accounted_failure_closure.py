from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
from unittest.mock import patch
import pytest

from tools.content_review.accounted_failure_closure import OWNER, verified_accounted_failure
from tools.content_review.source_worker import BRANCH, WORKFLOW, digest
from tools.content_review.source_plan import available_retention
from tools.content_review.weekly_source_clock import run

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
OLD = '11111111-1111-4111-8111-111111111111'
NEW = '22222222-2222-4222-8222-222222222222'
NEXT = '33333333-3333-4333-8333-333333333333'
HEAD = 'a'*40
ORIGIN = 'b'*40

def fixture():
    start = NOW-timedelta(hours=2)
    second = NOW-timedelta(hours=1)
    def closed(run, at):
        return {'owner':OWNER,'run_id':run,'acquired_at':at.isoformat(),
                'expires_at':(at+timedelta(minutes=10)).isoformat(),
                'status':'expired','expiry_observed_at':(at+timedelta(minutes=11)).isoformat()}
    request = {'schema_version':1,'started_at':start.isoformat(),
               'work_deadline':(start+timedelta(minutes=10)).isoformat(),
               'lease_owner':OWNER,'coordinator_run_id':OLD,'source_request_limit':30,
               'records':[{'collection':'weekly','candidate_id':'synthetic','content_sha256':'c'*64}]}
    request['request_id']=digest(request)
    rid=request['request_id']
    native={'id':10,'event':'push','head_branch':BRANCH,'path':WORKFLOW,'status':'completed',
            'conclusion':'success','head_sha':ORIGIN,'run_attempt':1}
    result={'schema_version':1,'status':'complete','read_only':True,'request_id':rid,
            'requests':2,'request_log':[{},{}], 'records':[{'collection':'weekly','candidate_id':'synthetic','content_sha256':'c'*64,'status':'held'}],
            'provenance':{'GITHUB_SHA':ORIGIN,'GITHUB_RUN_ID':'10','GITHUB_RUN_ATTEMPT':'1',
                          'GITHUB_REF':'refs/heads/'+BRANCH,'GITHUB_WORKFLOW_REF':'RISEInfoSec/Alex/'+WORKFLOW+'@refs/heads/'+BRANCH}}
    receipt={'schema_version':1,'independently_verified':True,'request':request,
             'native_run':native.copy(),'result':result,'artifact_id':11,'artifact_sha256':'d'*64}
    a,b=closed(OLD,start),closed(NEW,second)
    old={'run_id':OLD,'started_at':start.isoformat(),'application_status':'deferred',
         'application_completed_at':a['expiry_observed_at'],'request_counts':{'source':0,'paid':0,'openalex':0},
         'pending_source_request':{'request_id':rid,'origin_run_id':OLD,'reserved_limit':30}}
    new={'run_id':NEW,'started_at':second.isoformat(),'application_status':'failed','failure_code':'reconciliation_hold',
         'application_completed_at':b['expiry_observed_at'],'request_counts':{'source':0,'paid':0,'openalex':0},
         'accounted_source_requests':[{'request_id':rid,'artifact_id':11,'artifact_sha256':'d'*64,'native_run_id':10,
                                     'requests':2,'origin_run_id':OLD,'charged_to_current_run':False}]}
    return {'lease':None,'run_history':[old],'current_run':new,'lease_history':[a,b]},request,receipt,native

def check(state,request,receipt,native,drift=False):
    def read(repo,head,path):
        if 'source_receipts' in path: data=receipt
        else:
            data=request
            if head==ORIGIN and drift:data={**data,'source_request_limit':29}
        return json.dumps(data,sort_keys=True).encode(),{}
    return verified_accounted_failure(None,HEAD,state,state['current_run'],read=read,lookup=lambda *a,**kw:native,now=NOW)

def test_closed_accounted_failure_and_no_mutation():
    values=fixture()
    before=deepcopy(values)
    assert check(*values)
    assert values==before

@pytest.mark.parametrize('change',['active','pending','duplicate','count','charge','closure','origin','receipt','native','log','drift'])
def test_inconsistent_accounting_never_advances(change):
    state,request,receipt,native=fixture()
    if change=='active':state['lease']={'owner':OWNER}
    elif change=='pending':state['current_run']['pending_source_request']={}
    elif change=='duplicate':state['run_history'][0]['accounted_source_requests']=deepcopy(state['current_run']['accounted_source_requests'])
    elif change=='count':state['current_run']['request_counts']['source']=2
    elif change=='charge':state['current_run']['accounted_source_requests'][0]['charged_to_current_run']=True
    elif change=='closure':state['lease_history'][1]['owner']='other'
    elif change=='origin':state['run_history'][0]['pending_source_request']['reserved_limit']=29
    elif change=='receipt':receipt['artifact_sha256']='e'*64
    elif change=='native':native['head_sha']='e'*40
    elif change=='log':receipt['result']['request_log'].pop()
    assert not check(state,request,receipt,native,drift=change=='drift')

def test_retention_only_for_live_bound_digest_and_reachable_origin():
    keys=['fresh','expired','missing','wrong_head','wrong_digest','unreachable']
    entries={k:{'artifact_id':i+1,'native_run_id':10,'artifact_sha256':'c'*64,
                'result_sha256':'c'*64,'archive_sha256':'d'*64} for i,k in enumerate(keys)}
    origins={k:ORIGIN if k!='unreachable' else HEAD for k in keys}
    def metadata(run,aid):
        if aid==3:return None
        return {'id':aid,'workflow_run':{'id':10,'head_sha':HEAD if aid==4 else ORIGIN},
                'size_in_bytes':800,'name':'content-review-source-10-1',
                'expired':aid==2,'expires_at':(NOW+timedelta(hours=1)).isoformat(),
                'digest':'sha256:'+('e' if aid==5 else 'd')*64}
    assert available_retention(entries,origins,{ORIGIN},NEXT,NOW,reader=metadata)=={'fresh':entries['fresh']}

@pytest.mark.parametrize('proof_valid',[True,False])
def test_no_journal_does_not_bypass_protected_accounting(tmp_path,proof_valid):
    (tmp_path/'.git').mkdir()
    state={'review':HEAD,'main':'c'*40,'heartbeat':'d'*40,'current_run':NEW,'current_application':'failed',
           'current_has_accounted_requests':True,'lease_run':None,'pending_request':None,
           'requested_run_observed':False,'active_source_job_runs':[]}
    proof={**state,'reconciled_accounted_failure':proof_valid}
    def inspect(repo,run_id):return proof if run_id==NEW else state
    with patch('tools.content_review.weekly_source_clock.preflight',return_value=None), \
         patch('tools.content_review.weekly_source_clock.clock_run',return_value=NEXT), \
         patch('tools.content_review.source_clock_state.inspect',side_effect=inspect), \
         patch('tools.content_review.weekly_source_clock.read_priorities',return_value=[]), \
         patch('tools.content_review.weekly_source_clock.priority_window'), \
         patch('tools.content_review.weekly_source_clock.run_source',return_value={'status':'deferred'}) as source:
        result=run(tmp_path,'test',{})
    if proof_valid:
        assert result['status']=='deferred'
        source.assert_called_once()
    else:
        assert result['reason']=='prior_accounting_closure_unverified'
        source.assert_not_called()
