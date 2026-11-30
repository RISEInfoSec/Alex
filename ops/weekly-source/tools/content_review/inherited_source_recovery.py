"""Recognize the reviewed, acquisition-only checkpoint for the five-paper recovery."""
from datetime import datetime, timezone

from tools.content_review.github_read_objects import api
from tools.content_review.lifecycle import instant

# This checkpoint, its parent and heartbeat were independently restored before
# approval. A different acquisition requires fresh evidence and review.
REVIEW = '13f54d5c3acac944472153237316e48722a3d725'
HEARTBEAT = '0830f94acbf7d84516016441571a70206af5bfb9'
REQUEST = '0c6fd329c54890f578761ca56a7e2c326f8ee4dd1993de6ac2991566dcbde140'
SOURCE_COMMIT = '3c37e536d73604bdeaca4a72a138f52d80146fc6'
RUN = 45951492607
ARTIFACT = 15177067227
ARCHIVE_DIGEST = 'sha256:69530e051b95d4ca4ae36344c210a34189b54212c25b89f763f7abe4408f703f'


def approved_handover(observation, prior, *, lookup=api, now=None):
    if (observation['review'] != REVIEW or observation['heartbeat'] != HEARTBEAT
            or observation['requested_run_observed'] or observation['active_source_job_runs']
            or observation['pending_request'] != REQUEST
            or observation['lease_owner'] != 'weekly-source-processing'
            or observation['current_application'] != 'running'
            or observation['current_run'] != observation['lease_run']
            or observation['pending_origin'] == observation['lease_run']):
        return False
    if (prior['review'] != REVIEW or prior['heartbeat'] != HEARTBEAT
            or prior['main'] != observation['main'] or prior['receipt'] is not None
            or not prior['requested_run_observed'] or prior['requested_application_status'] != 'running'
            or prior['active_source_job_runs'] or prior['lease_run'] != observation['lease_run']):
        return False
    if (now or datetime.now(timezone.utc)) <= instant('2026-11-29T13:51:04.245285+00:00'):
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
