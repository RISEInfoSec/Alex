"""Retain one independently verified result after the accounting owner's lease expired."""
from datetime import datetime, timezone
from functools import partial
import json

from tools.content_review.coordinator_source_retention import retain
from tools.content_review.coordinator_source_retention_completion import complete
from tools.content_review.d1_reconcile import reconcile
from tools.content_review.github_read_objects import api
from tools.content_review.heartbeat_evidence import verify as verify_heartbeat
from tools.content_review.inherited_source_recovery import (
    ARCHIVE_DIGEST, ARTIFACT, MAIN, ORIGIN, OWNER, REQUEST, RUN, SOURCE_COMMIT,
)
from tools.content_review.lease_transition import WORKER
from tools.content_review.lifecycle import instant
from tools.content_review.manifest_integrity import reviewed_digest
from tools.content_review.site_reconcile_client import read_snapshot
from tools.content_review.source_handoff import verify
from tools.content_review.verified_inputs import _git, _path_blob, load_inputs
from tools.content_review.weekly_source_checks import editorial_guard

ACCOUNTED_HEAD = '5ba402881ffc939e6c1fb5cf47e19f099752197d'
ACCOUNTED_HEARTBEAT = '4b172229cf558d18fc2f597e9dd3f1dde9b188bb'
ACCOUNTING_OWNER = '836a9166-33f8-8331-80e8-f0e51a3f3613'
RECEIPT_BLOB = '180c96a43f7f7e08eb8ebe8c1604d356287ea9ef'
RESULT_DIGEST = '9d16309847024a5f4b736f0dba0cec84ae529ee9082f916eefd019d4b409c0cb'
CANDIDATE = 'weekly-f41dbd92cfe71f5ca7b98146'
CONTENT = '1f8bcddf27e5e0f8800f7cf4e802afcb9c174e3e27eafbc99ee67a9cfc475006'
CHECKPOINT = 'config/content_review_source_checkpoints/2a370780b0b46f26983c6e81f5d747213b4973153a26aeedab33fdc0a44aece2.json'
RECEIPT = 'config/content_review_source_receipts/' + REQUEST + '.json'


def candidate_eligible(inputs, snapshot, confirmed):
    manifest = inputs['manifests']['weekly']
    rows = [row for row in manifest['records'] + manifest['preflight_records'] if row['candidate_id'] == CANDIDATE]
    if len(rows) != 1:
        return False
    row = rows[0]
    if (row.get('decision', 'pending') not in ('pending', 'unreviewed') or
            row['content_sha256'] != CONTENT or reviewed_digest(row) != CONTENT or
            (row.get('source_processing') or {}).get('receipt') == RECEIPT):
        return False
    matches = reconcile(snapshot, confirmed, {
        name: value['records'] for name, value in inputs['reconciliation_manifests'].items()
    })
    guard = editorial_guard(snapshot, confirmed, inputs['public'], inputs['exclusion_keys'])
    return not guard(row) and not any(
        x['collection'] == 'weekly' and x['candidate_id'] == CANDIDATE
        for x in matches['matched_decisions'] + matches['held']
    )


def checked_snapshot(repo, head, token):
    snapshot, confirmed = read_snapshot(token, include_drafts=True)
    inputs = load_inputs(repo, head, MAIN)
    if not candidate_eligible(inputs, snapshot, confirmed):
        raise ValueError('Accounted recovery candidate is no longer eligible')
    return snapshot, confirmed


def accounted_handover(repo, token, state, prior, *, now=None, lookup=api):
    if (state['review'] != ACCOUNTED_HEAD or state['main'] != MAIN or state['heartbeat'] != ACCOUNTED_HEARTBEAT
            or state['requested_run_observed'] or state['active_source_job_runs'] or state['pending_request']
            or state['lease_owner'] != OWNER or state['lease_run'] != ACCOUNTING_OWNER
            or state['current_run'] != ACCOUNTING_OWNER or state['current_application'] != 'running'):
        return False
    if (any(prior[key] != state[key] for key in ('review', 'main', 'heartbeat', 'current_run', 'lease_run', 'pending_request'))
            or not prior['requested_run_observed'] or prior['requested_application_status'] != 'running'
            or prior['receipt'] is not None or prior['active_source_job_runs']):
        return False
    worker = json.loads(_path_blob(repo, ACCOUNTED_HEAD, WORKER)[0])
    owner = worker['current_run']
    instant_now = now or datetime.now(timezone.utc)
    counts = {'paid': 0, 'openalex': 0, 'source': 0}
    expected = {'request_id': REQUEST, 'origin_run_id': ORIGIN, 'artifact_id': ARTIFACT, 'artifact_sha256': RESULT_DIGEST,
                'native_run_id': RUN, 'requests': 21, 'charged_to_current_run': False}
    if (worker['lease']['run_id'] != ACCOUNTING_OWNER or worker['lease']['owner'] != OWNER
            or instant(worker['lease']['expires_at']) >= instant_now or owner['run_id'] != ACCOUNTING_OWNER
            or owner['application_status'] != 'running' or owner.get('pending_source_request') is not None
            or owner.get('accounted_source_requests') != [expected] or owner['request_counts'] != counts
            or _git(repo, 'ls-tree', '-z', ACCOUNTED_HEAD, '--', CHECKPOINT)
            or _git(repo, 'ls-tree', '-z', ACCOUNTED_HEAD, '--', 'config/content_review_run_receipts/' + ACCOUNTING_OWNER + '.json')):
        return False
    beat = json.loads(_path_blob(repo, ACCOUNTED_HEARTBEAT, 'config/content_review_detached_heartbeat.json')[0])
    # The old owner's recorded heartbeat proves its historical identity only.
    verify_heartbeat(beat, worker, ACCOUNTED_HEAD, OWNER, ACCOUNTING_OWNER, at=instant(beat['observed_at']))
    raw, meta = _path_blob(repo, ACCOUNTED_HEAD, RECEIPT)
    receipt = json.loads(raw)
    if (meta['blob_sha'] != RECEIPT_BLOB or not receipt['independently_verified']
            or receipt['request']['coordinator_run_id'] != ORIGIN or receipt['request']['request_id'] != REQUEST
            or receipt['artifact_sha256'] != RESULT_DIGEST or receipt['artifact_id'] != ARTIFACT):
        return False
    run = lookup('/actions/runs/' + str(RUN))
    artifact = lookup('/actions/artifacts/' + str(ARTIFACT))
    if (run['id'] != RUN or run['head_sha'] != SOURCE_COMMIT or run['run_attempt'] != 1
            or run['status'] != 'completed' or run['conclusion'] != 'success'
            or artifact['id'] != ARTIFACT or artifact['expired'] is not False or artifact['digest'] != ARCHIVE_DIGEST
            or artifact['size_in_bytes'] != 50823 or artifact['workflow_run']['id'] != RUN
            or artifact['workflow_run']['head_sha'] != SOURCE_COMMIT):
        return False
    verify(receipt['request'], receipt['result'], run)
    checked_snapshot(repo, ACCOUNTED_HEAD, token)
    return True


def retain_accounted(repo, token, native, review, main, owner, run_id, *, retain_one=retain, finish=complete):
    if (main != MAIN or owner != OWNER or run_id == ACCOUNTING_OWNER
            or _git(repo, 'rev-list', '--parents', '-n', '1', review).decode().split() != [review, ACCOUNTED_HEAD]):
        raise ValueError('Accounted recovery acquisition changed')
    read = partial(checked_snapshot, repo, ACCOUNTED_HEAD)
    result = retain_one(repo, token, review, main, owner, run_id, RUN, ARTIFACT, 'weekly', CANDIDATE,
                        snapshot_reader=read)
    if result.get('status') != 'source_retained' or result.get('heartbeat_rebound') is not True or result.get('receipt_path') != CHECKPOINT:
        return {'status': 'blocked', 'reason': 'accounted_retention_requires_readback', 'reconcile_before_retry': True,
                'stage_result': result, 'lease_release_confirmed': False}
    return finish(repo, token, native, result['commit_sha'], main, owner, run_id, CHECKPOINT, snapshot_reader=read)
