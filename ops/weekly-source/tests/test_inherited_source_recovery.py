from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from tools.content_review import inherited_source_recovery as recovery
from tools.content_review.coordinator_lifecycle import start


def evidence():
    observation = dict(review=recovery.REVIEW, heartbeat=recovery.HEARTBEAT, main='a'*40,
                       requested_run_observed=False, active_source_job_runs=[], pending_request=recovery.REQUEST,
                       lease_owner='weekly-source-processing', lease_run='old', current_run='old',
                       current_application='running', pending_origin='original')
    prior = dict(observation, requested_run_observed=True, requested_application_status='running', receipt=None)
    run = dict(id=recovery.RUN, run_attempt=1, status='completed', conclusion='success', event='push',
               head_branch='codex/soups-corpus-review', path='.github/workflows/content_review_sources.yml',
               head_sha=recovery.SOURCE_COMMIT)
    artifact = dict(id=recovery.ARTIFACT, expired=False, size_in_bytes=50823, digest=recovery.ARCHIVE_DIGEST,
                    workflow_run=dict(id=recovery.RUN, head_sha=recovery.SOURCE_COMMIT))
    return observation, prior, run, artifact


def accepted(obs, prior, run, artifact):
    return recovery.approved_handover(obs, prior, lookup=Mock(side_effect=[run,artifact]),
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
