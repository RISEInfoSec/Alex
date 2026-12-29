"""Read-only recognition of a protected failed run with already-accounted evidence.

This is not a completion receipt and cannot authorize retention. The normal
planner still checks prior immutable requests, candidate holds and the Site's
independent artifact/provenance guards before any subsequent write.
"""
from datetime import datetime, timezone
import json
import re

from tools.content_review.github_read_objects import api
from tools.content_review.lifecycle import instant
from tools.content_review.source_handoff import verify
from tools.content_review.source_worker import digest
from tools.content_review.verified_inputs import _path_blob

OWNER = 'weekly-source-processing'
HEX = re.compile(r'^[0-9a-f]{64}$')
ACCOUNT = {'request_id','artifact_id','artifact_sha256','native_run_id',
           'requests','origin_run_id','charged_to_current_run'}
NATIVE = ('id','event','head_branch','path','status','conclusion','head_sha','run_attempt')


def _closed(state, run_id, completed, *, now):
    leases = state.get('lease_history')
    if not isinstance(leases, list) or any(not isinstance(h,dict) for h in leases):
        return False
    rows = [h for h in leases if h.get('run_id') == run_id]
    if len(rows) != 1 or rows[0].get('owner') != OWNER:
        return False
    row = rows[0]
    acquired, expiry = instant(row.get('acquired_at')), instant(row.get('expires_at'))
    if not acquired or not expiry or not completed or not acquired < expiry or not acquired <= completed <= now:
        return False
    if row.get('status') == 'expired':
        return expiry <= completed and instant(row.get('expiry_observed_at')) == completed
    if row.get('status') == 'released':
        return completed < expiry and instant(row.get('released_at')) == completed
    return False


def verified_accounted_failure(repo, head, state, run, *, read=_path_blob, lookup=api, now=None):
    """Accept only a closed, failed, fully accounted run; never infer success.

    Proof relies on independently read immutable request/receipt blobs, the
    protected recorded closure, unique accounting, and actual native GitHub
    source-job identity. Artifact expiry does not erase durable accounting:
    the normal retention path separately requires a live artifact.
    """
    now = now or datetime.now(timezone.utc)
    if (not isinstance(state,dict) or not isinstance(run,dict) or state.get('lease') is not None
            or run.get('application_status') != 'failed' or run.get('failure_code') != 'reconciliation_hold'
            or run.get('pending_source_request') is not None or run.get('receipt')):
        return False
    current = state.get('current_run') or {}
    if current.get('application_status') == 'running' or current.get('pending_source_request') is not None:
        return False
    run_id = run.get('run_id')
    completed = instant(run.get('application_completed_at'))
    if not isinstance(run_id,str) or not _closed(state,run_id,completed,now=now):
        return False
    counts = run.get('request_counts')
    if (not isinstance(counts,dict) or set(counts) != {'source','paid','openalex'}
            or any(type(v) is not int for v in counts.values())
            or counts['paid'] != 0 or counts['openalex'] != 0 or not 0 <= counts['source'] <= 30):
        return False
    history = state.get('run_history')
    if not isinstance(history,list) or any(not isinstance(r,dict) for r in history):
        return False
    runs = [current,*history]
    matches = [r for r in runs if r.get('run_id') == run_id]
    if len(matches) != 1 or matches[0] != run:
        return False
    accounts = run.get('accounted_source_requests')
    # A normal bounded coordinator dispatches at most one source job in a slot.
    if not isinstance(accounts,list) or len(accounts) != 1:
        return False
    all_accounts = []
    for r in runs:
        values = r.get('accounted_source_requests',[])
        if not isinstance(values,list) or any(not isinstance(v,dict) for v in values):
            return False
        all_accounts.extend(values)
    if len(all_accounts) > 100:
        return False
    entry = accounts[0]
    if (not isinstance(entry,dict) or set(entry) != ACCOUNT
            or type(entry['artifact_id']) is not int or entry['artifact_id'] < 1
            or type(entry['native_run_id']) is not int or entry['native_run_id'] < 1
            or not isinstance(entry['request_id'],str) or not HEX.fullmatch(entry['request_id'])
            or not isinstance(entry['artifact_sha256'],str) or not HEX.fullmatch(entry['artifact_sha256'])
            or type(entry['requests']) is not int or not 0 <= entry['requests'] <= 30
            or type(entry['charged_to_current_run']) is not bool
            or not isinstance(entry['origin_run_id'],str)
            or sum(e.get('request_id') == entry['request_id'] for e in all_accounts) != 1):
        return False
    same = entry['origin_run_id'] == run_id
    if entry['charged_to_current_run'] is not same or counts['source'] != (entry['requests'] if same else 0):
        return False
    rid = entry['request_id']
    try:
        raw,_ = read(repo,head,'config/content_review_source_requests/'+rid+'.json')
        receipt_raw,_ = read(repo,head,'config/content_review_source_receipts/'+rid+'.json')
        if len(raw) > 1024*1024 or len(receipt_raw) > 12*1024*1024:
            return False
        request,receipt = json.loads(raw),json.loads(receipt_raw)
        if (request.get('request_id') != rid or digest({k:v for k,v in request.items() if k != 'request_id'}) != rid
                or request.get('coordinator_run_id') != entry['origin_run_id'] or request.get('lease_owner') != OWNER
                or receipt.get('schema_version') != 1 or receipt.get('independently_verified') is not True
                or receipt.get('request') != request or receipt.get('artifact_id') != entry['artifact_id']
                or receipt.get('artifact_sha256') != entry['artifact_sha256']):
            return False
        origin_rows = [r for r in runs if r.get('run_id') == entry['origin_run_id']]
        if len(origin_rows) != 1:
            return False
        origin = origin_rows[0]
        if instant(origin.get('started_at')) != instant(request.get('started_at')):
            return False
        limit = request.get('source_request_limit')
        if type(limit) is not int or not entry['requests'] <= limit <= 30:
            return False
        if not same:
            pending = origin.get('pending_source_request')
            original_counts = origin.get('request_counts') or {}
            if (not isinstance(pending,dict) or pending.get('request_id') != rid
                    or pending.get('origin_run_id') != entry['origin_run_id'] or pending.get('reserved_limit') != limit
                    or type(original_counts.get('source')) is not int or limit != 30-original_counts['source']
                    or origin.get('application_status') not in ('deferred','failed')
                    or not _closed(state,entry['origin_run_id'],instant(origin.get('application_completed_at')),now=now)):
                return False
        result = receipt.get('result')
        stored_native = receipt.get('native_run')
        if (not isinstance(result,dict) or result.get('schema_version') != 1
                or result.get('status') != 'complete' or result.get('read_only') is not True
                or result.get('requests') != entry['requests'] or not isinstance(stored_native,dict)
                or stored_native.get('id') != entry['native_run_id']):
            return False
        native = lookup('/actions/runs/'+str(entry['native_run_id']),timeout=5)
        if not isinstance(native,dict) or any(native.get(k) != stored_native.get(k) for k in NATIVE):
            return False
        # The current protected request bytes must match those at the original
        # genuine run's commit, not merely a self-reported receipt.
        original,_ = read(repo,native['head_sha'],'config/content_review_source_requests/'+rid+'.json')
        if original != raw:
            return False
        return verify(request,result,native) is True
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return False
