"""Polite Kalshi backoff. The documented host is not changed."""
from datetime import datetime, timedelta, timezone
import json
import os
import httpx
import pytest
from btc15.domain import Market, official_label
from btc15.feeds import Kalshi
from btc15.kalshi_health import (
    DOCUMENTED_BASE, FORBIDDEN_CAP, KalshiUnavailable, RETRY_AFTER_CAP, backoff_seconds, reset_health, write_status,
)

def _steady():
    return lambda: 0.5

def test_403_backoff_caps_at_fifteen_minutes_and_honors_retry_after():
    assert DOCUMENTED_BASE == 'https://external-api.kalshi.com/trade-api/v2'
    assert backoff_seconds(403, 1, rng=_steady()) == 60
    assert backoff_seconds(403, 4, rng=_steady()) == 480
    assert backoff_seconds(403, 5, rng=_steady()) == FORBIDDEN_CAP
    assert backoff_seconds(403, 12, rng=_steady()) == 900
    assert backoff_seconds(429, 1, '120', rng=_steady()) == 120
    assert backoff_seconds(429, 9, '99999', rng=_steady()) == RETRY_AFTER_CAP
    assert backoff_seconds(503, 1, rng=_steady()) == 15

def test_shared_file_skips_the_other_process_until_the_probe_and_then_recovers(tmp_path):
    clock = {'t': datetime(2026, 11, 9, 16, 0, tzinfo=timezone.utc)}
    path = tmp_path / 'kalshi-health.json'
    paper = reset_health(path, now=lambda: clock['t'], rng=_steady())
    from btc15.kalshi_health import Health
    depth = Health(path, now=lambda: clock['t'], rng=_steady())
    os.environ['KALSHI_OUTAGE_STARTED_AT'] = '2026-11-07T21:49:37Z'
    try:
        assert paper.admission() == 'allow'
        paper.observe(403, error='http_403')
        state = paper.snapshot()
        assert state['healthy'] is False
        assert state['last_status_code'] == 403
        assert state['consecutive_failures'] == 1
        assert state['first_failure_at'].startswith('2026-11-07T21:49:37')
        assert depth.admission() == 'skip'
        clock['t'] += timedelta(seconds=1000)
        assert depth.admission() == 'allow'
        depth.observe(200)
        recovered = paper.snapshot()
        assert recovered['healthy'] is True
        assert recovered['consecutive_failures'] == 0
        assert recovered['last_success_at'] is not None
        assert recovered['last_outage_started_at'].startswith('2026-11-07T21:49:37')
        assert paper.admission() == 'allow'
    finally:
        os.environ.pop('KALSHI_OUTAGE_STARTED_AT', None)
        paper.close()
        depth.close()
        reset_health()

def test_403_does_not_hot_retry_and_status_records_the_fields(tmp_path):
    path = tmp_path / 'health.json'
    reset_health(path, rng=_steady())
    calls = {'n': 0}
    def handler(request):
        calls['n'] += 1
        return httpx.Response(403, text='forbidden')
    client = Kalshi(DOCUMENTED_BASE)
    client.client.close()
    client.client = httpx.Client(base_url=DOCUMENTED_BASE, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(KalshiUnavailable):
            client.get('/markets')
        with pytest.raises(KalshiUnavailable):
            client.get('/markets')
        assert calls['n'] == 1
        state = reset_health(path, rng=_steady()).snapshot()
        # reset replaced the singleton; read the file directly
    finally:
        client.close()
    state = json.loads(path.read_text())
    assert state['consecutive_failures'] == 1
    assert state['last_status_code'] == 403
    assert state['healthy'] is False
    written = write_status(tmp_path / 'status.json', state, error='blocked')
    text = json.loads((tmp_path / 'status.json').read_text())
    assert text['kalshi_base'] == DOCUMENTED_BASE
    assert text['kalshi_healthy'] is False
    assert text['first_failure_at'] == state['first_failure_at']
    assert text['last_status_code'] == 403
    assert text['consecutive_failures'] == 1
    assert 'last_success_at' in text
    assert written['kalshi_error'] == 'blocked'
    reset_health()

def test_official_result_is_required_before_a_payout():
    raw = {
        'ticker': 'KXBTC15M-26NOV071700-00',
        'open_time': '2026-11-07T21:45:00Z',
        'close_time': '2026-11-07T22:00:00Z',
        'status': 'active',
        'result': 'yes',
    }
    assert official_label(Market.model_validate(raw)) is None
    raw['status'] = 'finalized'
    raw['result'] = ''
    assert official_label(Market.model_validate(raw)) is None
    raw['result'] = 'no'
    assert official_label(Market.model_validate(raw)) == 0
    raw['result'] = 'yes'
    assert official_label(Market.model_validate(raw)) == 1
