"""Recognize the reviewed, acquisition-only checkpoint for the five-paper recovery."""
import json
from datetime import datetime, timezone

from tools.content_review.github_read_objects import api
from tools.content_review.heartbeat_evidence import verify as verify_heartbeat
from tools.content_review.lease_transition import WORKER, prepare
from tools.content_review.lifecycle import instant
from tools.content_review.verified_inputs import _git, _path_blob

# All accepted descendants must reproduce only a genuine native acquisition from
# the reviewed baseline. The shared Site writer still authenticates the live run.
MAIN = '173bb3a8da1b16fa505ff7efd8921f92d2207e0d'
ORIGIN = '40481472-8018-8333-b219-0d3ed509472f'
OWNER = 'weekly-source-processing'
HEARTBEAT_FILE = 'config/content_review_detached_heartbeat.json'
# The Site independently permits at most 20 commits back to the reservation.
MAX_ACQUISITIONS = 12
REVIEW = '13f54d5c3acac944472153237316e48722a3d725'
HEARTBEAT = '0830f94acbf7d84516016441571a70206af5bfb9'
REQUEST = '0c6fd329c54890f578761ca56a7e2c326f8ee4dd1993de6ac2991566dcbde140'
SOURCE_COMMIT = '3c37e536d73604bdeaca4a72a138f52d80146fc6'
RUN = 45951492607
ARTIFACT = 15177067227
ARCHIVE_DIGEST = 'sha256:69530e051b95d4ca4ae36344c210a34189b54212c25b89f763f7abe4408f703f'


def acquisition_parent(repo, head):
    parents = _git(repo, 'rev-list', '--parents', '-n', '1', head).decode().split()
    if len(parents) != 2 or parents[0] != head:
        return None
    parent = parents[1]
    changed = _git(repo, 'diff-tree', '--no-commit-id', '--no-renames', '--name-only', '-r', parent, head)
    if changed.decode().splitlines() != [WORKER]:
        return None
    raw, _ = _path_blob(repo, head, WORKER)
    state = json.loads(raw)
    current = state['current_run']
    scheduler = current['scheduler']
    # Rebuild the historical transition at its recorded instant. The reconstructed
    # observation is used only for an immutable byte comparison, never for a POST.
    native = {'id': scheduler['id'], 'schedule': scheduler['schedule'],
              'is_enabled': scheduler['is_enabled'], 'run_details': {'last_run': scheduler['last_run']}}
    proposal = prepare(repo, parent, native, OWNER, current['run_id'], 'start',
                       at=instant(state['lease']['acquired_at']))
    if proposal['content'].encode() != raw:
        return None
    return parent


def acquisition_only(repo, observation, now):
    head = observation['review']
    state = json.loads(_path_blob(repo, head, WORKER)[0])
    lease = state['lease']
    current = state['current_run']
    if (lease['owner'] != OWNER or lease['run_id'] != observation['lease_run']
            or instant(lease['expires_at']) >= now or current.get('accounted_source_requests')
            or current['request_counts'] != {'source': 0, 'openalex': 0, 'paid': 0}
            or _git(repo, 'ls-tree', '-z', head, '--', 'config/content_review_source_receipts/' + REQUEST + '.json')):
        return False
    if head == REVIEW:
        return observation['heartbeat'] == HEARTBEAT
    beat = json.loads(_path_blob(repo, observation['heartbeat'], HEARTBEAT_FILE)[0])
    # Authenticate the historical heartbeat against its precise lease at observation.
    verify_heartbeat(beat, state, head, OWNER, lease['run_id'], at=instant(beat['observed_at']))
    for _ in range(MAX_ACQUISITIONS):
        head = acquisition_parent(repo, head)
        if not head:
            return False
        if head == REVIEW:
            return True
    return False


def approved_handover(repo, observation, prior, *, lookup=api, now=None):
    if (observation['main'] != MAIN or observation['pending_origin'] != ORIGIN
            or observation['requested_run_observed'] or observation['active_source_job_runs']
            or observation['pending_request'] != REQUEST or observation['lease_owner'] != OWNER
            or observation['current_application'] != 'running'
            or observation['current_run'] != observation['lease_run']
            or observation['pending_origin'] == observation['lease_run']):
        return False
    if (prior['review'] != observation['review'] or prior['heartbeat'] != observation['heartbeat']
            or prior['main'] != observation['main'] or prior['receipt'] is not None
            or not prior['requested_run_observed'] or prior['requested_application_status'] != 'running'
            or prior['active_source_job_runs'] or prior['lease_run'] != observation['lease_run']):
        return False
    if not acquisition_only(repo, observation, now or datetime.now(timezone.utc)):
        return False
    run = lookup(f'/actions/runs/{RUN}')
    artifact = lookup(f'/actions/artifacts/{ARTIFACT}')
    return (run['id'] == RUN and run['run_attempt'] == 1 and run['status'] == 'completed'
            and run['conclusion'] == 'success' and run['event'] == 'push'
            and run['head_branch'] == 'codex/soups-corpus-review'
            and run['path'] == '.github/workflows/content_review_sources.yml'
            and run['head_sha'] == SOURCE_COMMIT and artifact['id'] == ARTIFACT
            and artifact['expired'] is False and artifact['size_in_bytes'] == 50823
            and artifact['digest'] == ARCHIVE_DIGEST
            and artifact['workflow_run']['id'] == RUN
            and artifact['workflow_run']['head_sha'] == SOURCE_COMMIT)
