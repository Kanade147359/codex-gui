import time

import pytest

from app.provider_usage import ClaudeUsage, claude_limits, display_limits


def event(bucket='five_hour', utilization=.4, status='allowed', **kw):
    return dict(type='rate_limit_event', rate_limit_info=dict(rateLimitType=bucket, utilization=utilization,
                status=status, resetsAt=time.time()+3600, **kw))


def test_limit_unknown_expiry_colors_and_no_guessed_tokens():
    for used, color in [(0, 'ok'), (.5, 'ok'), (.501, 'warm'), (.8, 'warm'), (.801, 'hot'), (1, 'hot'), (None, 'unknown'), (float('nan'), 'unknown'), (True, 'unknown')]:
        parsed = claude_limits(event(utilization=used))
        view = display_limits('claude', parsed)
        assert view['windows'][0]['color'] == color
    missing = event(); missing['rate_limit_info'].pop('utilization')
    assert claude_limits(missing)['windows'][0]['used_percent'] is None
    parsed = claude_limits(event()); parsed['windows'][0]['resets_at'] = time.time()-1
    assert display_limits('claude', parsed)['windows'][0]['remaining_percent'] is None
    parsed['fetched_at'] = '2000-01-01T00:00:00+00:00'
    assert display_limits('claude', parsed)['stale']
    assert not display_limits('claude', None)['available']
    assert not display_limits('claude', claude_limits(event()), error='unavailable')['available']
    assert claude_limits(dict(type='assistant', rate_limit_info=event()['rate_limit_info'])) is None


def test_bucket_cache_survives_restart_and_does_not_refresh_other_buckets(db):
    cache = ClaudeUsage(db)
    cache.update(event('seven_day', .8)); cache.update(event('seven_day_opus', .9))
    cache.snapshot['windows'][0]['fetched_at'] = '2000-01-01T00:00:00+00:00'
    cache.update(event())
    restored = ClaudeUsage(db).view(dict(state='ready'))
    weekly = next(w for w in restored['windows'] if w['kind'] == 'weekly')
    assert weekly['remaining_percent'] is None
    assert next(w for w in restored['windows'] if w['kind'] == 'weekly_opus')['remaining_percent'] == pytest.approx(10)
    assert len(restored['windows']) == 3


def test_corrupt_claude_cache_is_unknown_and_untyped_bucket_is_not_guessed(db):
    db.set_setting('usage.claude', '[]')
    cache = ClaudeUsage(db)
    assert not cache.view(dict(state='ready'))['available']
    malformed = event(); malformed['rate_limit_info']['rateLimitType'] = {}
    cache.update(malformed)
    assert cache.snapshot['windows'][0]['kind'] == 'other'


def test_common_limits_accept_codex_utc_z_timestamp():
    from app.models import now_iso
    result = display_limits('codex', dict(fetched_at=now_iso(), windows=[
        dict(kind='weekly', label='Weekly', used_percent=37, resets_at=time.time()+3600)]))
    assert result['available'] and not result['stale']
    assert result['windows'][0]['remaining_percent'] == 63


def test_overage_and_future_clock_do_not_claim_subscription_capacity():
    assert not display_limits('claude', claude_limits(event(isUsingOverage=True)))['available']
    parsed = claude_limits(event())
    parsed['fetched_at'] = '2099-01-01T00:00:00Z'
    assert not display_limits('claude', parsed)['available']
