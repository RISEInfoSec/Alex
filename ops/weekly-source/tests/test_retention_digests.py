"""Regression for distinct GitHub ZIP and accounted result.json digests."""
import hashlib
import io
import zipfile
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from tools.content_review.coordinator_source_retention import verify_extraction, retain
from tools.content_review.coordinator_source_cycle import source_pass
from tools.content_review.coordinator_heartbeat_transport import MAIN, REVIEW, HEARTBEAT
from tools.content_review.site_worker_client import post
from tools.content_review.source_plan import available_retention
from tools.content_review.weekly_source_gates import OWNER


NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)
HEAD = "a" * 40


@pytest.fixture
def sample():
    raw = b'{"status":"complete","read_only":true}\n'
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("result.json", raw)
    result_sha = hashlib.sha256(raw).hexdigest()
    zip_sha = hashlib.sha256(data.getvalue()).hexdigest()
    assert result_sha != zip_sha
    meta = {"id": 27, "workflow_run": {"id": 11, "head_sha": HEAD},
            "expired": False, "expires_at": (NOW + timedelta(hours=1)).isoformat(),
            "name": "content-review-source-11-2", "size_in_bytes": len(data.getvalue()),
            "digest": "sha256:" + zip_sha}
    entry = {"artifact_id": 27, "native_run_id": 11, "artifact_sha256": result_sha,
             "result_sha256": result_sha}
    extraction = {"native_run": {"id": 11, "head_sha": HEAD, "run_attempt": 2},
                  "artifact": {"id": 27, "run_id": 11, "sha256": result_sha,
                               "archive_sha256": zip_sha}, "result_bytes": raw}
    return meta, entry, extraction


def plan(meta, entry):
    return available_retention({"key": entry}, {"key": HEAD}, {HEAD}, "slot", NOW,
                               reader=lambda slot, aid: meta)


def test_verified_zip_with_distinct_accounted_payload(sample):
    meta, entry, extraction = sample
    assert plan(meta, entry) == {"key": entry}
    verify_extraction(extraction, meta, 11, 27, NOW)
    assert entry["artifact_sha256"] == extraction["artifact"]["sha256"]
    assert entry["artifact_sha256"] != extraction["artifact"]["archive_sha256"]


@pytest.mark.parametrize("bad", [
    {"id": 99}, {"expired": True}, {"expires_at": (NOW + timedelta(seconds=180)).isoformat()},
    {"expires_at": None}, {"digest": "sha256:0"}, {"digest": 10},
    {"workflow_run": {"id": 11, "head_sha": "b" * 40}},
    {"workflow_run": {"id": 12, "head_sha": HEAD}}, {"name": "unrelated"},
    {"size_in_bytes": 0}, {"size_in_bytes": 8388609}
])
def test_unavailable_artifact_cannot_be_selected(sample, bad):
    meta, entry, _ = sample
    assert not plan({**meta, **bad}, entry)


def test_account_required_even_with_valid_archive(sample):
    meta, entry, _ = sample
    assert not plan(meta, {**entry, "artifact_sha256": None})
    assert not plan(meta, {**entry, "artifact_sha256": "f" * 64})
    assert not plan(meta, {**entry, "result_sha256": "f" * 64})
    assert not plan(meta, {**entry, "archive_sha256": "f" * 64})


@pytest.mark.parametrize("bad", ["archive", "result", "attempt", "run", "head", "bytes", "digest"])
def test_changed_evidence_never_reaches_retention_write(monkeypatch, sample, bad):
    meta, _, evidence = sample
    if bad == "archive":
        evidence["artifact"]["archive_sha256"] = "e" * 64
    if bad == "result":
        evidence["artifact"]["sha256"] = "e" * 64
    if bad == "attempt":
        evidence["native_run"]["run_attempt"] = 3
    if bad == "run":
        evidence["artifact"]["run_id"] = 21
    if bad == "head":
        evidence["native_run"]["head_sha"] = "b" * 40
    if bad == "bytes":
        evidence["result_bytes"] += b" "
    if bad == "digest":
        meta["digest"] = "sha256:" + "f" * 64
    monkeypatch.setattr("tools.content_review.weekly_source_gates.artifact_metadata",
                        lambda slot, aid: meta)
    calls = []
    with pytest.raises(ValueError, match="archive or extracted result binding"):
        retain(".", "test", HEAD, "c" * 40, OWNER, "slot", 11, 27, "weekly", "item",
               artifact_reader=lambda *args: evidence, clock=lambda: NOW,
               pulse_factory=lambda *args: lambda: {"status": "committed_and_read_back",
                                                     "commit_sha": "b" * 40},
               send=lambda *args: calls.append(args))
    assert calls == []


@pytest.mark.parametrize('site_reason,visible', [
    ('proposal_expired_on_arrival', 'proposal_expired_on_arrival'),
    ('unrecognized_private_condition', None),
])
def test_one_retention_attempt_preserves_only_known_site_reason(monkeypatch, sample, site_reason, visible):
    meta, _, evidence = sample
    evidence['request_id'] = 'a' * 64
    monkeypatch.setattr('tools.content_review.weekly_source_gates.artifact_metadata', lambda *_: meta)
    head_reader = lambda *_: {REVIEW: HEAD, MAIN: 'c' * 40, HEARTBEAT: 'b' * 40}
    attempts = MagicMock(return_value={'status': 'outcome_unknown', 'reason': site_reason, 'http_status': 409})
    completion = MagicMock()

    def retain_once(*args):
        return retain(*args, heads=head_reader, fetch=lambda *_: None, artifact_reader=lambda *_: evidence,
                      snapshot_reader=lambda *_: ({}, {}), clock=lambda: NOW,
                      pulse_factory=lambda *_: lambda: {'status': 'committed_and_read_back', 'commit_sha': 'b' * 40},
                      keeper_factory=MagicMock(), preparer=lambda *a, **k: {},
                      checkpoint=lambda *a, **k: {'bundle': {'status': 'prepared', 'writes': 0, 'files': {}}},
                      send=attempts)

    result = source_pass('.', 'test', {}, HEAD, 'c' * 40, OWNER, 'slot', heads=head_reader,
                         fetch=lambda *_: None, state_reader=lambda *_: {'current_run': {}},
                         reserver=lambda *_: {'status': 'source_retention_required', 'items': [
                             {'native_run_id': 11, 'artifact_id': 27, 'collection': 'weekly',
                              'candidate_id': 'item', 'result_status': 'retrieved'}]},
                         retention=retain_once, retention_finish=completion)
    assert result['reason'] == 'source_retention_unconfirmed'
    assert result['stage'] == 'site_retention_write'
    assert result['site_reason'] == visible
    assert result['site_http_status'] == 409
    assert result['reconcile_before_retry'] is True and result['lease_release_confirmed'] is False
    attempts.assert_called_once()
    completion.assert_not_called()


@pytest.mark.parametrize('body', [b'<html>gateway response</html>', b'[]'])
def test_retention_preserves_http_metadata_without_response_body(body):
    opener = MagicMock()
    response = opener.open.return_value.__enter__.return_value
    response.status = 502
    response.read.return_value = body
    result = post('source_retention', {}, 'test', opener=opener)
    assert result == {'status': 'outcome_unknown', 'action': 'source_retention', 'http_status': 502,
                      'reason': 'site_response_unavailable', 'reconcile_before_retry': True}
    opener.open.assert_called_once()
