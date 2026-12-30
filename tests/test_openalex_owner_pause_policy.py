"""The owner-directed provider hold is explicit and cannot expire by time."""
import json
from pathlib import Path
from unittest.mock import MagicMock

from alex.utils import http


def test_owner_pause_and_429_hold_block_all_openalex_requests(tmp_path, monkeypatch):
    policy = json.loads((Path(__file__).resolve().parents[1] / 'config/openalex_request_policy.json').read_text())
    assert policy['requests_enabled'] is False
    assert policy['owner_pause']['automatic_release'] is False
    assert policy['owner_pause']['earliest_review_at'] == '2026-11-07T08:00:00-05:00'
    assert policy['reconciliation_hold']['http_status'] == 429
    assert policy['reconciliation_hold']['minimum_is_not_verified_provider_deadline'] is True
    assert policy['owner_pause_history']
    assert policy['reconciliation_hold_history'][0]['hold']['http_status'] == 429
    monkeypatch.setattr(http, 'CACHE', tmp_path / 'cache.json')
    monkeypatch.setattr(http, '_shared_coordinator_unavailable', lambda: False)
    monkeypatch.setattr(http, '_openalex_policy', lambda: policy)
    client = http.HttpClient()
    client.session.get = MagicMock(side_effect=AssertionError('provider send forbidden'))
    assert client.get_json('https://api.openalex.org/works', params={'search': 'fixture'}) is None
    assert client.get_json('https://api.openalex.org/works/https://doi.org/10.1234/fixture') is None
    client.session.get.assert_not_called()
