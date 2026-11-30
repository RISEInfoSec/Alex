import json
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest
from tools.content_review import accounted_source_recovery as recovery


def observation():
    return dict(
        review=recovery.ACCOUNTED_HEAD, main=recovery.MAIN, heartbeat=recovery.ACCOUNTED_HEARTBEAT,
        requested_run_observed=False, active_source_job_runs=[], pending_request=None, lease_owner=recovery.OWNER,
        lease_run=recovery.ACCOUNTING_OWNER, current_run=recovery.ACCOUNTING_OWNER, current_application='running',
    )


def state_and_prior():
    state = observation()
    prior = dict(state, requested_run_observed=True, requested_application_status='running', receipt=None)
    return state, prior


@pytest.mark.parametrize('source,field,value', [
    (0,'review','another'), (0,'heartbeat','new'), (0,'main','another'), (0,'lease_owner','different'),
    (0,'lease_run','different'), (0,'current_run','different'), (0,'current_application','complete'),
    (0,'requested_run_observed',True), (0,'active_source_job_runs',[99]), (0,'pending_request','another'),
    (1,'main','another'), (1,'review','another'), (1,'heartbeat','new'), (1,'requested_application_status','failed'),
    (1,'receipt',{'status':'complete'}), (1,'active_source_job_runs',[8]), (1,'requested_run_observed',False),
])
def test_changed_proof_cannot_arm_recovery(source,field,value):
    args = state_and_prior()
    args[source][field] = value
    with patch.object(recovery, '_path_blob') as git:
        assert not recovery.accounted_handover(None,'token',*args)
        git.assert_not_called()


def test_recovery_cannot_take_an_unexpired_lease():
    state = dict(lease=dict(run_id=recovery.ACCOUNTING_OWNER,owner=recovery.OWNER,
                            expires_at='2026-11-30T10:51:17.927762Z'), current_run={})
    with patch.object(recovery, '_path_blob', return_value=(json.dumps(state).encode(),{})):
        assert not recovery.accounted_handover(None,'token',*state_and_prior(),
                                               now=datetime(2026,11,30,10,45,tzinfo=timezone.utc))


def test_retention_stage_rejects_other_parent_before_retention():
    retain = Mock()
    with patch.object(recovery, '_git', return_value=b'child other'):
        with pytest.raises(ValueError,match='acquisition changed'):
            recovery.retain_accounted(None,'token',{},'child',recovery.MAIN,recovery.OWNER,'new',retain_one=retain)
    retain.assert_not_called()


def test_only_bound_candidate_is_sent_once_and_released():
    parent = ('child ' + recovery.ACCOUNTED_HEAD).encode()
    retained=Mock(return_value=dict(status='source_retained',heartbeat_rebound=True,
                                    receipt_path=recovery.CHECKPOINT,commit_sha='after'))
    finished=Mock(return_value={'status':'application_complete'})
    with patch.object(recovery,'_git',return_value=parent):
        assert recovery.retain_accounted(None,'token',{},'child',recovery.MAIN,recovery.OWNER,'new',
                                         retain_one=retained,finish=finished)=={'status':'application_complete'}
    assert retained.call_count==finished.call_count==1
    assert retained.call_args.args[6:]==(recovery.RUN,recovery.ARTIFACT,'weekly',recovery.CANDIDATE)
    assert finished.call_args.args[-1]==recovery.CHECKPOINT


@pytest.mark.parametrize('replace', [dict(status='blocked'),dict(heartbeat_rebound=False),dict(receipt_path='other')])
def test_uncertain_or_mismatched_retention_never_attempts_completion(replace):
    parent=('child '+recovery.ACCOUNTED_HEAD).encode()
    r=dict(status='source_retained',heartbeat_rebound=True,receipt_path=recovery.CHECKPOINT,commit_sha='after')
    r.update(replace)
    finish=Mock()
    with patch.object(recovery,'_git',return_value=parent):
        result=recovery.retain_accounted(None,'token',{},'child',recovery.MAIN,recovery.OWNER,'new',
                                         retain_one=Mock(return_value=r),finish=finish)
    assert result['status']=='blocked'
    finish.assert_not_called()
