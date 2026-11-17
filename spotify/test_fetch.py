"""Spotify transport egress (2026-11-11): two lanes, each with its own exits
and block state. Everything but audiobooks: the server's own IP -> the gateway
exit after a refusal (config.SPOTIFY_FALLBACK_EXIT). Audiobooks (US
market only): the US gateway exit (config.SPOTIFY_AUDIOBOOK_EXIT) -> the
residential exit they always rode before
(config.SPOTIFY_AUDIOBOOK_COUNTRY). Offline, no network.

    python -m pytest spotify/test_fetch.py -q
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from spotify import fetch as F  # noqa: E402
from scraper_utils.testing import hosted_only

RESI = "http://resi-us:1"
EMBED = ('<script id="__NEXT_DATA__" type="application/json">{"props": {"pageProps": {"state": {"settings": {"session": '
         '{"accessToken": "tok-%s", "accessTokenExpirationTimestampMs": 99999999999999}}}}}}</script>')
BOOK = {"data": {"podcastUnionV2": {"__typename": "Audiobook", "name": "Atomic Habits"}}}
LOCKED = {"data": {"podcastUnionV2": {"__typename": "RestrictedContent"}}}
TRACK = {"data": {"trackUnion": {"__typename": "Track", "name": "One"}}}


class Resp:
    def __init__(self, status, text):
        self.status_code, self.text, self.headers = status, text, {}

    def json(self):
        return json.loads(self.text)


class Session:
    """What egress.new_session() hands out, answering per exit from `plan`
    (exit -> a status, a JSON body, a list of them, or an exception to
    raise); the embed page always hands out a token named after the exit."""

    def __init__(self, exit, plan, seen):
        self.exit, self.plan, self.seen, self.headers = exit, plan, seen, {}

    def get(self, url, params=None, headers=None, **kwargs):
        if url == F.TOKEN_EMBED_URL:
            return Resp(200, EMBED % (self.exit or "own"))
        self.seen.append((self.exit, headers.get("authorization")))
        answer = self.plan[self.exit]
        answer = answer.pop(0) if isinstance(answer, list) else answer
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):
            return Resp(200, json.dumps(answer))
        ok = BOOK if "Show" in (params or {}).get("operationName", "") else TRACK
        return Resp(answer, json.dumps(ok) if answer == 200 else "<html>refused</html>")

    def close(self):
        pass


@pytest.fixture
def ladder(monkeypatch):
    """(plan, seen): the exits' answers and the (exit, bearer) of every API request sent."""
    plan, seen = {}, []
    monkeypatch.setattr(F, "_fallback", {})
    monkeypatch.setattr(F, "_tokens", {})
    monkeypatch.setattr(F._local, "sessions", {}, raising=False)
    monkeypatch.setattr(F._local, "past_gateway", None, raising=False)
    monkeypatch.setattr(F.egress, "new_session", lambda exit=None, impersonate=None: Session(exit, plan, seen))
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    monkeypatch.setattr(config, "residential_proxy", lambda c, states=None: f"http://resi-{c}:1")
    monkeypatch.setattr(config, "MAX_RETRIES", 3)
    monkeypatch.setattr(config, "SPOTIFY_PROXY_COUNTRY", None)
    monkeypatch.setattr(config, "SPOTIFY_FALLBACK_EXIT", "gateway")
    monkeypatch.setattr(config, "SPOTIFY_FALLBACK_PROXY_COUNTRY", None)
    monkeypatch.setattr(config, "SPOTIFY_AUDIOBOOK_EXIT", "gateway")
    monkeypatch.setattr(config, "SPOTIFY_AUDIOBOOK_COUNTRY", "us")
    return plan, seen


def track():
    return F.pathfinder("getTrack", {"uri": "spotify:track:1"})["trackUnion"]["name"]


def audiobook():
    return F.pathfinder("queryShowMetadataV2", {"uri": "spotify:show:1"}, country="us")["podcastUnionV2"]["__typename"]


def exits(seen):
    return [exit for exit, _ in seen]


@hosted_only
def test_defaults():
    assert config.SPOTIFY_PROXY_COUNTRY is None
    assert config.SPOTIFY_FALLBACK_EXIT == "gateway" and config.SPOTIFY_FALLBACK_PROXY_COUNTRY is None
    assert config.SPOTIFY_AUDIOBOOK_EXIT == "gateway" and config.SPOTIFY_AUDIOBOOK_COUNTRY == "us"


@hosted_only
def test_lanes(ladder, monkeypatch):
    assert config.spotify_exits() == ["direct", "gateway"] and config.spotify_exits("US") == ["gateway", "us"]
    assert [config.spotify_proxy(None, step) for step in (0, 1, 2)] == [None, "gateway", "gateway"]
    assert [config.spotify_proxy("us", step) for step in (0, 1, 2)] == ["gateway", RESI, RESI]
    assert config.spotify_exits("de") == ["de"]                         # the US gateway is no German exit
    monkeypatch.setattr(config, "SPOTIFY_AUDIOBOOK_EXIT", "gateway:de")
    assert config.spotify_exits("de") == ["gateway:de", "de"] and config.spotify_exits("us") == ["us"]
    monkeypatch.setattr(config, "SPOTIFY_AUDIOBOOK_EXIT", None)         # audiobooks as before the gateway
    assert config.spotify_exits("us") == ["us"] and config.spotify_proxy("us") == RESI
    monkeypatch.setattr(config, "SPOTIFY_FALLBACK_EXIT", None)          # no block fallback, as before
    assert config.spotify_exits() == ["direct"] and config.spotify_proxy() is None
    monkeypatch.setattr(config, "SPOTIFY_FALLBACK_PROXY_COUNTRY", "us")
    monkeypatch.setattr(config, "SPOTIFY_FALLBACK_EXIT", "gateway")
    assert [config.spotify_proxy(None, step) for step in (0, 1, 2)] == [None, "gateway", RESI]
    monkeypatch.setattr(config, "SPOTIFY_PROXY_COUNTRY", "gateway")         # the main knob pins its lane alone
    assert config.spotify_exits() == ["gateway"] and config.spotify_proxy() == "gateway"


@hosted_only
def test_audiobooks_ride_the_gateway_and_everything_else_the_own_ip(ladder):
    plan, seen = ladder
    plan.update({None: 200, "gateway": 200})
    assert track() == "One" and audiobook() == "Audiobook"
    assert seen == [(None, "Bearer tok-own"), ("gateway", "Bearer tok-gateway")]     # one token per lane, read on its exit


@hosted_only
def test_a_refused_gateway_moves_audiobooks_to_residential_for_the_cooldown(ladder):
    plan, seen = ladder
    plan.update({None: 200, "gateway": 403, RESI: 200})
    assert audiobook() == "Audiobook"
    assert seen == [("gateway", "Bearer tok-gateway"), (RESI, "Bearer tok-" + RESI)]  # the token read again on the new exit
    audiobook()
    assert exits(seen) == ["gateway", RESI, RESI] and F._step("us") == 1
    assert track() == "One" and seen[-1][0] is None                           # the main lane did not move
    F._fallback["us"]["until"] = time.time() - 1                              # cooldown over: the gateway again
    plan["gateway"] = 200
    audiobook()
    assert seen[-1][0] == "gateway"


@hosted_only
def test_last_retry_of_an_audiobook_call_the_gateway_keeps_failing_rides_residential(ladder):
    plan, seen = ladder
    plan.update({"gateway": [RuntimeError("GatewayError: gateway 504"), 502, 200], RESI: 200})
    assert audiobook() == "Audiobook"
    assert exits(seen) == ["gateway", "gateway", RESI]
    audiobook()                                             # for that call only: the lane stays on the gateway
    assert exits(seen) == ["gateway", "gateway", RESI, "gateway"] and F._step("us") == 0


@hosted_only
def test_restricted_content_through_the_gateway_is_asked_again_on_residential(ladder):
    plan, seen = ladder
    plan.update({"gateway": LOCKED, RESI: BOOK})                # the gateway's address did not count as the US
    assert audiobook() == "Audiobook"
    assert exits(seen) == ["gateway", RESI] and F._step("us") == 0
    plan[RESI] = LOCKED                                     # locked in the US too: the residential answer stands
    assert audiobook() == "RestrictedContent"
    assert exits(seen) == ["gateway", RESI, "gateway", RESI]


@hosted_only
def test_a_refused_own_ip_moves_the_main_lane_to_the_gateway(ladder):
    plan, seen = ladder
    plan.update({None: 429, "gateway": 200})
    assert track() == "One"
    assert seen == [(None, "Bearer tok-own"), ("gateway", "Bearer tok-gateway")]
    track()
    assert exits(seen) == [None, "gateway", "gateway"] and F._step("") == 1
    plan["gateway"] = [403, 200]                                # no exit behind the gateway: a fresh gateway session
    track()
    assert exits(seen)[-2:] == ["gateway", "gateway"] and F._step("") == 1
    F._fallback[""]["until"] = time.time() - 1              # cooldown over: the own IP again
    plan[None] = 200
    track()
    assert seen[-1][0] is None


@hosted_only
def test_without_the_gateway_knobs_nothing_changed(ladder, monkeypatch):
    plan, seen = ladder
    monkeypatch.setattr(config, "SPOTIFY_FALLBACK_EXIT", None)
    monkeypatch.setattr(config, "SPOTIFY_AUDIOBOOK_EXIT", None)
    plan.update({None: [403, 200], RESI: [403, LOCKED]})
    assert track() == "One" and audiobook() == "RestrictedContent"
    assert exits(seen) == [None, None, RESI, RESI] and F._fallback == {}
