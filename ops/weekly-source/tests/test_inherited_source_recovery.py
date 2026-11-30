from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest
from tools.content_review import inherited_source_recovery as recovery
from tools.content_review.coordinator_lifecycle import start


def evidence():
    observation = dict(review=recovery.REVIEW, heartbeat=recovery.HEARTBEAT, main=recovery.MAIN,
                       requested_run_observed=False, active_source_job_runs=[], pending_request=recovery.REQUEST,
                       lease_owner='weekly-source-processing', lease_run='old', current_run='old',
                       current_application='running', pending_origin=recovery.ORIGIN)
    prior = dict(observation, requested_run_observed=True, requested_application_status='running', receipt=None)
    run = dict(id=recovery.RUN, run_attempt=1, status='completed', conclusion='success', event='push',
               head_branch='codex/soups-corpus-review', path='.github/workflows/content_review_sources.yml',
               head_sha=recovery.SOURCE_COMMIT)
    artifact = dict(id=recovery.ARTIFACT, expired=False, size_in_bytes=50823, digest=recovery.ARCHIVE_DIGEST,
                    workflow_run=dict(id=recovery.RUN, head_sha=recovery.SOURCE_COMMIT))
    return observation, prior, run, artifact


def accepted(obs, prior, run, artifact):
    with patch.object(recovery, "acquisition_only", return_value=True):
        return recovery.approved_handover(None, obs, prior, lookup=Mock(side_effect=[run,artifact]),
                                      now=datetime(2026,11,30,tzinfo=timezone.utc))


def test_verified_inherited_result():
    assert accepted(*evidence())


@pytest.mark.parametrize('idx,key,value', [
    (0,'review','changed'), (0,'heartbeat','changed'), (0,'requested_run_observed',True),
    (0,'pending_origin','old'), (0,'active_source_job_runs',[123]), (0,'pending_request','other'),
    (1,'receipt',{'status':'complete'}), (1,'main','changed'), (2,'run_attempt',2),
    (2,'conclusion','failure'), (2,'head_sha','changed'), (3,'expired',True), (3,'digest','changed'),
    (3,'workflow_run',{'id':123,'head_sha':recovery.SOURCE_COMMIT})])
def test_mismatched_evidence_rejects_handover(idx,key,value):
    rows=evidence()
    rows[idx][key]=value
    assert not accepted(*rows)


def test_ref_movement_prevents_lease_write(tmp_path):
    from tools.content_review.coordinator_heartbeat_transport import REFS
    before={ref:'a'*40 for ref in REFS}
    after=dict(before);after[REFS[0]]='b'*40
    send=Mock()
    with pytest.raises(ValueError,match='heads changed'):
        start(tmp_path,'test',{},'weekly-source-processing','test-run',heads=lambda repo:after,
              expected_heads=before,send=send)
    send.assert_not_called()


def test_acquisition_requires_single_parent_and_only_worker_blob():
    with patch.object(recovery, '_git', return_value=b'head parent merge') as git:
        assert recovery.acquisition_parent(None, 'head') is None
        assert git.call_count == 1
    with patch.object(recovery, '_git', side_effect=[b'head parent', b'config/content_review_worker_status.json\nother.file\n']):
        assert recovery.acquisition_parent(None, 'head') is None


def test_acquisition_rebuild_checks_entire_historical_blob():
    import json
    state = {
        'lease': {'acquired_at': '2026-11-30T04:21:46+00:00'},
        'current_run': {'run_id': 'run', 'scheduler': {
            'id': 'clock', 'schedule': 'schedule', 'is_enabled': True, 'last_run': {'id': 'run'}}}}
    blob = (json.dumps(state) + '\n').encode()
    def check(built):
        with patch.object(recovery, '_git', side_effect=[b'head parent', recovery.WORKER.encode()]), \
             patch.object(recovery, '_path_blob', return_value=(blob, {})), \
             patch.object(recovery, 'prepare', return_value={'content': built}) as prep:
            parent = recovery.acquisition_parent(None, 'head')
            args, kwargs = prep.call_args
            assert args[1] == 'parent' and args[3:] == (recovery.OWNER, 'run', 'start')
            assert kwargs['at'].isoformat() == state['lease']['acquired_at']
            return parent
    assert check(blob.decode()) == 'parent'
    assert check(json.dumps({**state, 'changed': True}) + '\n') is None


@pytest.mark.parametrize('reason', ['live', 'wrong_owner', 'different_run', 'accounted', 'charged', 'receipt'])
def test_active_or_accounted_work_cannot_be_reclaimed(reason):
    import json
    state = {'lease': {'owner': recovery.OWNER, 'run_id': 'old', 'expires_at': '2026-11-30T00:00:00Z'},
             'current_run': {'request_counts': {'source': 0, 'openalex': 0, 'paid': 0}}}
    if reason == 'live':
        state['lease']['expires_at'] = '2026-12-01T00:00:00Z'
    elif reason == 'wrong_owner':
        state['lease']['owner'] = 'other'
    elif reason == 'different_run':
        state['lease']['run_id'] = 'other'
    elif reason == 'accounted':
        state['current_run']['accounted_source_requests'] = ['recorded']
    elif reason == 'charged':
        state['current_run']['request_counts']['source'] = 1
    obs = dict(review='head', lease_run='old', heartbeat='heartbeat')
    with patch.object(recovery, '_path_blob', return_value=(json.dumps(state).encode(), {})), \
         patch.object(recovery, '_git', return_value=b'exists' if reason == 'receipt' else b''):
        assert not recovery.acquisition_only(None, obs, datetime(2026,11,30,1,tzinfo=timezone.utc))
