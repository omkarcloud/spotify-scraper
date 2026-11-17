"""Spotify transport: plain curl_cffi with browser-impersonated TLS against
the JSON surfaces the open.spotify.com web player and its embed widget use.
No browser, no cookies, no login (validated 2026-09-19 from direct Indian
egress and a US proxy exit).

Access token: every public embed page (https://open.spotify.com/embed/
track/<id>) is a Next.js page whose __NEXT_DATA__ carries the anonymous
session the widget itself uses:
    props.pageProps.state.settings.session
        = {accessToken, accessTokenExpirationTimestampMs, isAnonymous: true}
This module reads that token (~1 h TTL), caches it per exit and re-reads the
page on a 401 or a minute before expiry. It never derives or mints tokens.

With that Bearer token (+ `app-platform: WebPlayer`):
  * PATHFINDER  https://api-partner.spotify.com/pathfinder/v1/query
    GraphQL persisted queries (ops.py): tracks with playcount, albums,
    artists with monthly listeners / followers / world rank / top cities,
    playlists with follower counts and chart positions, podcasts, episodes,
    audiobooks + chapters, search, browse, home, country hubs, concerts,
    users, 30 s previews, credits. A missing entity is 200 + a
    `NotFound` typename (parsers.require), not an HTTP error.
  * SPCLIENT    https://spclient.wg.spotify.com
    track credits (with sources), playlist popcount, seed-to-playlist radio.
    User followers / following / playlists views answer 403 "RBAC: access
    denied" to the embed token, so users are served from pathfinder.
No auth: the public charts service (3 global weekly charts) and
spotify.link short links (a 307 to the canonical URL).

Not reachable anonymously: lyrics (login), audio features / analysis (gone
from the web player), seeded recommendations (api.spotify.com answers 429
to web tokens), per-country charts on the charts service (charts login —
the country hub's chart playlists cover per-country Top Songs / Top 50).

Market: Spotify derives it from the address that ASKS (the exit of the
pathfinder call), not from the token: a token read in India answers
audiobooks through a US exit, a token read in the US is RestrictedContent
from India (2026-11-11). Only audiobooks care (RestrictedContent outside
the US), so `country` picks the lane pinned to that market
(config.spotify_exits); None = the pod's egress.

Egress since 2026-11-11 (two lanes, each with its own block state; the
numbers are in config.py's Spotify block):
  * audiobooks: the shared gateway (config.SPOTIFY_AUDIOBOOK_EXIT =
    "gateway", exit_gateway.py: US addresses, a fresh one on nearly every
    request) instead of the US residential exit every audiobook call rode
    before. That residential exit stays behind it: for
    config.SPOTIFY_BLOCK_COOLDOWN seconds after the gateway is refused
    (403 / 429 / non-JSON), for the LAST retry of a call the gateway keeps
    failing, and for a second opinion on any answer the gateway brings back
    with RestrictedContent in it (it decides; the lane does not move).
  * everything else: the pod's own IP; after a refusal the lane rides the
    gateway for the cooldown (config.SPOTIFY_FALLBACK_EXIT; before, the
    retries stayed on the refused IP). No residential exit behind it unless
    config.SPOTIFY_FALLBACK_PROXY_COUNTRY names one.

FALLBACK HOOK: if pathfinder ever starts refusing server IPs AND the
gateway (403 / 429 on every call), escalate the way g2 does: add a
patchright pool with flag "spotify" to config.CHROME_POOLS, open
https://open.spotify.com/ in it and
run the same GETs through the in-page fetch (patchright_driver.FetchResponse)
so they carry the real browser's TLS and cookies. Not built: dead code
while plain HTTP works.

Failure taxonomy (scraper_errors, mapped to HTTP by route_glue):
  SpotifyUpstreamError  transport failure / 5xx / GraphQL error  — retryable
  SpotifyBlocked        403 / 429 / non-JSON body                 — retryable
  SpotifyBadRequest     upstream rejected the variables            — never retried
  SpotifyNotFound       entity does not exist                      — never retried
"""
import base64
import json
import fastjson
import os
import re
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import egress
from scraper_errors import BadRequest, Blocked, NotFound, UpstreamError
from spotify import ops
from scraper_utils import debug, fanout, sessions as sessions_utils

SITE = "https://open.spotify.com"
PATHFINDER = "https://api-partner.spotify.com/pathfinder/v1/query"
SPCLIENT = "https://spclient.wg.spotify.com"
CHARTS_API = "https://charts-spotify-com-service.spotify.com/public/v0/charts"
IMPERSONATE = "chrome"
TIMEOUT = 30
FANOUT_WORKERS = 6
CLIENT_VERSION = "1.3.3.52.gba294495"
TOKEN_REFRESH_MARGIN = 60          # seconds before expiry a token is re-read
DISCOVERY_INTERVAL = 3600          # rescan the chunk manifest at most hourly per op

# Any long-lived public track: its embed page is only read for the session.
TOKEN_EMBED_URL = SITE + "/embed/track/4uLU6hMCjMI75M1A2tKUQC"

PAGE_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
_MANIFEST_RE = re.compile(r'<script id="__CDN_FILE_URLS__" type="text/plain">([^<]+)</script>')


class SpotifyUpstreamError(UpstreamError):
    """Transport failure, 5xx or a GraphQL-level error — retryable."""


class SpotifyBlocked(SpotifyUpstreamError, Blocked):
    """403 / 429 or a non-JSON body where JSON was expected — retryable."""


class SpotifyBadRequest(BadRequest):
    """Upstream rejected the request (bad variables, invalid code) — never retried."""


class SpotifyNotFound(NotFound):
    """Entity does not exist — never retried."""


class _TokenRejected(SpotifyUpstreamError):
    """401: the anonymous token expired or was revoked — re-read once."""


class _HashRejected(SpotifyUpstreamError):
    """PersistedQueryNotFound: this operation's hash is stale."""


class _MarketLocked(SpotifyUpstreamError):
    """RestrictedContent in an answer the gateway exit fetched for a
    market-pinned lane: asked again on the residential exit behind it."""


# ---- sessions (one per worker thread and lane) ---------------------------------
# A lane is an exit key: "" = everything but audiobooks, "us" = the lane
# pinned to that market (audiobooks). Each lane walks its own exits
# (config.spotify_exits) and keeps its own block state: a refused lane moves
# one step down for config.SPOTIFY_BLOCK_COOLDOWN seconds, then goes back to
# its first exit.
#   ""    the pod's own IP -> the gateway exit (config.SPOTIFY_FALLBACK_EXIT)
#   "us"  the gateway exit (config.SPOTIFY_AUDIOBOOK_EXIT) -> a US residential
#         exit; before 2026-11-11 always the residential exit

_local = threading.local()
_fallback = {}                  # exit key -> {"until": time the lane goes back to its first exit, "step": the step it rides until then}
_fallback_lock = threading.Lock()


def exit_key(country=None):
    return (country or "").lower()


def _lane(key):
    return config.spotify_exits(key or None)


def _gateway_step(key, step):
    """True when step `step` of the lane is the gateway exit with another
    exit configured behind it."""
    exits = _lane(key)
    return step < len(exits) - 1 and bool(config.gateway_exit(exits[step]))


def _step(key=""):
    """The step of its lane a session built NOW rides: 0 = the lane's first
    exit, 1, 2 = the ones behind it while the lane's cooldown runs; one
    step past the gateway for the last retry of a call (_retrying)."""
    state = _fallback.get(key)
    step = state["step"] if state and time.time() < state["until"] else 0
    if getattr(_local, "past_gateway", None) == key and _gateway_step(key, step):
        step += 1
    return step


def _sessions():
    sessions = getattr(_local, "sessions", None)
    if sessions is None:
        sessions = _local.sessions = {}
    return sessions


def _session(country=None):
    key = exit_key(country)
    sess = _sessions().get(key)
    step = _step(key)
    if sess is not None and getattr(sess, "_sp_step", 0) != step:
        _drop_session(country)          # a session follows its lane's step
        sess = None
    if sess is None:
        proxy = config.spotify_proxy(key or None, step)
        # None (direct), a proxy URL, or the gateway exit ("gateway")
        sess = egress.new_session(proxy, impersonate=IMPERSONATE)
        sess.headers["accept-language"] = egress.accept_language(proxy)   # the exit's language
        sess._sp_step = step
        _sessions()[key] = sess
    return sess


def _drop_session(country=None):
    sess = _sessions().pop(exit_key(country), None)
    sessions_utils.close_quietly(sess)


def _note_block(country=None):
    """The exit this thread's session of the lane rides was refused (403 /
    429 / a non-JSON body): the lane's new sessions move one step down for
    a cooldown (on the last step they stay there, each on a fresh exit), and
    its token is read again on the new exit. No-op for a one-exit lane."""
    key = exit_key(country)
    last = len(_lane(key)) - 1
    if last < 1:
        return
    own = getattr(_sessions().get(key), "_sp_step", _step(key))
    state = _fallback.get(key)
    if getattr(_local, "past_gateway", None) == key and own > (
            state["step"] if state and time.time() < state["until"] else 0):
        # the exit borrowed behind the gateway for this call's last retry
        # (_retrying) was refused: no verdict on the gateway, the lane's step stays
        return
    step = min(own + 1, last)
    with _fallback_lock:
        state = _fallback.setdefault(key, {"until": 0.0, "step": 0})
        if time.time() >= state["until"] or step > state["step"]:
            state["step"] = step
        state["until"] = time.time() + config.SPOTIFY_BLOCK_COOLDOWN
        step = state["step"]
    # how often each step is refused is the number to watch
    print(f"spotify: exit refused, {key or 'main'} sessions on step {step} ({_lane(key)[step]}) "
          f"for {config.SPOTIFY_BLOCK_COOLDOWN} s")
    with _token_lock:
        _tokens.pop(key, None)


def dump_debug(name, text):
    """Write a raw response to $SPOTIFY_DEBUG_DIR/<name>.txt."""
    debug.dump("SPOTIFY_DEBUG_DIR", name, text)


# ---- anonymous access token (read from an embed page) -----------------------------

def next_data(html):
    """The __NEXT_DATA__ JSON of a Next.js page, {} when absent."""
    match = _NEXT_DATA_RE.search(html or "")
    if not match:
        return {}
    try:
        return fastjson.loads(match.group(1))
    except ValueError:
        return {}


def embed_session(html):
    """(token, expiry epoch seconds) from an embed page, (None, None) if absent."""
    state = ((next_data(html).get("props") or {}).get("pageProps") or {}).get("state") or {}
    session = (state.get("settings") or {}).get("session") or {}
    token = session.get("accessToken")
    exp_ms = session.get("accessTokenExpirationTimestampMs")
    if not token:
        return None, None
    return token, (int(exp_ms) / 1000 if exp_ms else time.time() + 1800)


_token_lock = threading.Lock()
_tokens = {}          # exit key -> {"value", "exp"}


def _read_token(country):
    sess = _session(country)
    try:
        page = sess.get(TOKEN_EMBED_URL, headers=PAGE_HEADERS, timeout=TIMEOUT)
    except Exception as e:
        raise SpotifyUpstreamError(f"embed page request failed: {type(e).__name__}: {e}")
    if page.status_code in (403, 429):
        dump_debug("embed_blocked", page.text)
        raise SpotifyBlocked(f"HTTP {page.status_code} on the embed page")
    token, exp = embed_session(page.text or "")
    if not token:
        dump_debug("embed", page.text)
        raise SpotifyUpstreamError(f"no session in the embed page (HTTP {page.status_code}; layout changed?)")
    return token, exp


def access_token(country=None, force=False):
    """Cached anonymous token for this exit; re-read when forced (after a
    401) or within a minute of its expiry."""
    key = exit_key(country)
    with _token_lock:
        entry = _tokens.get(key)
        if force or not entry or entry["exp"] - TOKEN_REFRESH_MARGIN < time.time():
            token, exp = _read_token(country)
            entry = _tokens[key] = {"value": token, "exp": exp}
        return entry["value"]


def _auth_headers(country=None):
    return {
        "accept": "application/json",
        "authorization": f"Bearer {access_token(country)}",
        "app-platform": "WebPlayer",
        "spotify-app-version": CLIENT_VERSION,
        "origin": SITE,
        "referer": SITE + "/",
    }


# ---- persisted-query hashes ------------------------------------------------------

_hash_lock = threading.Lock()
_hashes = {name: list(values) for name, values in ops.HASHES.items()}
_discovered_at = {}


def hashes_for(operation):
    with _hash_lock:
        return list(_hashes.get(operation) or [])


def find_hash(js_text, operation):
    """sha256 of `operation` in one web-player chunk, None if absent."""
    match = re.search(r'"%s","query","([0-9a-f]{64})"' % re.escape(operation), js_text or "")
    return match.group(1) if match else None


def discover_hash(operation, country=None):
    """Rescan the web player's chunk manifest for a fresh hash of
    `operation` (at most hourly per op). Returns the new hash or None."""
    now = time.time()
    with _hash_lock:
        if now - _discovered_at.get(operation, 0) < DISCOVERY_INTERVAL:
            return None
        _discovered_at[operation] = now
    # A hash is the same in every market: the shell and its chunks are read
    # on the main lane (the pod's own IP), never through a market lane's
    # gateway exit (the chunks sit on a CDN host of their own).
    country = None
    sess = _session(country)
    try:
        shell = sess.get(SITE + "/", headers=PAGE_HEADERS, timeout=TIMEOUT).text or ""
        match = _MANIFEST_RE.search(shell)
        manifest = fastjson.loads(base64.b64decode(match.group(1))) if match else {}
    except Exception:
        return None
    urls = [u for u in manifest.values() if isinstance(u, str) and u.endswith(".js")]

    def scan(url):
        # runs on a fan-out worker: that thread's own session, never the
        # caller's (a curl handle must not be shared across threads)
        try:
            return find_hash(_session(country).get(url, headers={"accept": "*/*"}, timeout=TIMEOUT).text,
                             operation)
        except Exception:
            return None

    known = set(hashes_for(operation))
    for sha in run_parallel([lambda u=u: scan(u) for u in urls]):
        if sha and sha not in known:
            with _hash_lock:
                _hashes.setdefault(operation, []).insert(0, sha)
            return sha
    return None


# ---- requests ---------------------------------------------------------------------

def _classify(resp, label):
    status = resp.status_code
    if status == 200:
        return
    if status == 401:
        raise _TokenRejected(f"HTTP 401 on {label}")
    if status == 404:
        raise SpotifyNotFound(f"{label} not found")
    if status == 400:
        raise SpotifyBadRequest(f"upstream rejected {label}: {(resp.text or '')[:200]}")
    if status in (403, 429):
        dump_debug("blocked", resp.text)
        raise SpotifyBlocked(f"HTTP {status} on {label}")
    raise SpotifyUpstreamError(f"HTTP {status} on {label}")


def _json(resp, label):
    body = resp.text or ""
    if not body.lstrip().startswith(("{", "[")):
        dump_debug("nonjson", body)
        raise SpotifyBlocked(f"{label} returned a non-JSON body")
    try:
        return resp.json()
    except ValueError:
        raise SpotifyBlocked(f"{label} returned malformed JSON")


def _retrying(do, country, label):
    """Run do(headers) under the retry policy: transport errors / 5xx /
    blocks retry with backoff on a fresh session; a 401 re-reads the token
    once (not counted as an attempt); 400/404 raise immediately. A block
    moves the lane one exit down (_note_block); while the lane rides the
    gateway exit the LAST retry of a call rides the exit behind it (the
    residential one), for that call only: a gateway failure then costs
    latency, not the call."""
    token_refreshed = False
    last = None
    attempt = 0
    _local.past_gateway = None
    try:
        while attempt < config.MAX_RETRIES:
            attempt += 1
            try:
                return do(_auth_headers(country))
            except _TokenRejected as e:
                last = e
                if token_refreshed:
                    break
                token_refreshed = True
                access_token(country, force=True)
                attempt -= 1
                continue
            except _HashRejected:
                raise
            except _MarketLocked as e:
                # the gateway's address may not have counted as the lane's
                # market: this call again on the exit behind it (which
                # decides), without moving the lane
                last = e
                _local.past_gateway = exit_key(country)
                _drop_session(country)
                continue
            except SpotifyUpstreamError as e:
                last = e
                if isinstance(e, SpotifyBlocked):
                    _note_block(country)
                _drop_session(country)
            except Exception as e:  # curl transport errors
                if isinstance(e, (SpotifyBadRequest, SpotifyNotFound)):
                    raise
                last = SpotifyUpstreamError(f"{label} request failed: {type(e).__name__}: {e}")
                _drop_session(country)
            if attempt < config.MAX_RETRIES:
                # read by _step() for the session built next
                _local.past_gateway = exit_key(country) if attempt + 1 == config.MAX_RETRIES else None
                time.sleep(config.RETRY_BACKOFF * attempt)
        raise last
    finally:
        _local.past_gateway = None      # _session() rebuilds on the lane's own step for the next call


def _graphql_errors(body, operation):
    """Map a GraphQL `errors` array (with no usable data) onto the taxonomy."""
    errors = body.get("errors") or []
    messages = [str((e or {}).get("message") or "") for e in errors if isinstance(e, dict)]
    text = "; ".join(m for m in messages if m) or "unknown error"
    if any("PersistedQueryNotFound" in m for m in messages):
        raise _HashRejected(f"{operation}: persisted query hash is stale")
    lowered = text.lower()
    if "not found" in lowered:
        raise SpotifyNotFound(text[:300])
    if "invalid" in lowered or "is not of type" in lowered or "variable" in lowered:
        raise SpotifyBadRequest(f"{operation}: {text[:300]}")
    raise SpotifyUpstreamError(f"{operation}: {text[:300]}")


def pathfinder(operation, variables, country=None):
    """Run one persisted query; returns the `data` object. Tries each known
    hash for the operation, then one manifest rescan, before giving up."""
    params = {"operationName": operation,
              "variables": json.dumps(variables, separators=(",", ":"))}

    def attempt_with(sha):
        def do(headers):
            query = dict(params, extensions=json.dumps(
                {"persistedQuery": {"version": 1, "sha256Hash": sha}}, separators=(",", ":")))
            sess = _session(country)
            resp = sess.get(PATHFINDER, params=query, headers=headers, timeout=TIMEOUT)
            _classify(resp, operation)
            body = _json(resp, operation)
            if country and '"RestrictedContent"' in (resp.text or "") \
                    and _gateway_step(exit_key(country), getattr(sess, "_sp_step", 0)):
                raise _MarketLocked(f"{operation}: market-restricted content through the gateway exit")
            data = body.get("data") if isinstance(body, dict) else None
            if data is None:
                _graphql_errors(body if isinstance(body, dict) else {}, operation)
            return data
        return _retrying(do, country, operation)

    tried = []
    for sha in hashes_for(operation):
        tried.append(sha)
        try:
            return attempt_with(sha)
        except _HashRejected:
            continue
    fresh = discover_hash(operation, country)
    if fresh and fresh not in tried:
        return attempt_with(fresh)
    raise SpotifyUpstreamError(f"{operation}: no working persisted-query hash "
                               "(Spotify rotated it; update spotify/ops.py)")


def spclient(path, params=None, country=None):
    """GET one spclient REST path (JSON)."""
    label = path.split("?")[0]

    def do(headers):
        resp = _session(country).get(SPCLIENT + path, params=params or None, headers=headers,
                                     timeout=TIMEOUT)
        _classify(resp, label)
        return _json(resp, label)

    return _retrying(do, country, label)


def charts_overview():
    """The public charts service: the 3 global weekly charts (no auth)."""
    label = "charts overview"
    last = None
    for attempt in range(1, config.MAX_RETRIES + 1):
        try:
            resp = _session().get(CHARTS_API, headers={"accept": "application/json"}, timeout=TIMEOUT)
            _classify(resp, label)
            return _json(resp, label)
        except (SpotifyBadRequest, SpotifyNotFound):
            raise
        except Exception as e:
            last = e if isinstance(e, SpotifyUpstreamError) else \
                SpotifyUpstreamError(f"{label} failed: {type(e).__name__}: {e}")
            if isinstance(last, SpotifyBlocked):
                _note_block()            # the retry rides the lane's next exit
            _drop_session()
        if attempt < config.MAX_RETRIES:
            time.sleep(config.RETRY_BACKOFF * attempt)
    raise last


def embed_entity(kind, rid):
    """The public embed widget's entity for one item (no auth): title,
    artists, release date, duration, 30 s audioPreview, playability. Used
    as the preview fallback when pathfinder has none for a track."""
    label = f"embed {kind}"
    try:
        resp = _session().get(f"{SITE}/embed/{kind}/{rid}", headers=PAGE_HEADERS, timeout=TIMEOUT)
    except Exception as e:
        raise SpotifyUpstreamError(f"{label} request failed: {type(e).__name__}: {e}")
    _classify(resp, label)
    state = ((next_data(resp.text).get("props") or {}).get("pageProps") or {}).get("state") or {}
    return ((state.get("data") or {}).get("entity")) or {}


def expand_short_link(link):
    """spotify.link / spotify.app.link short link -> the open.spotify.com
    URL it redirects to (one hop, no body). Unknown codes redirect to the
    home page, which is reported as not found."""
    try:
        resp = _session().get(link, headers=PAGE_HEADERS, allow_redirects=False, timeout=TIMEOUT)
    except Exception as e:
        raise SpotifyUpstreamError(f"short link request failed: {type(e).__name__}: {e}")
    target = resp.headers.get("location") or ""
    if resp.status_code not in (301, 302, 303, 307, 308) or not target:
        raise SpotifyNotFound(f"short link {link} did not redirect (HTTP {resp.status_code})")
    if "open.spotify.com/" not in target or target.rstrip("/").endswith("open.spotify.com"):
        raise SpotifyNotFound(f"short link {link} does not point at a Spotify item")
    return target


# Long-lived pools (2026-10-23): their threads keep their thread-local curl
# sessions — and the sticky exits behind them — between requests. The
# per-call executor they replace opened fresh sessions/exits for every
# fan-out and threw them away when the call returned. Two levels: a fan-out
# running inside a fan-out goes to the second pool, so it neither waits on
# the workers it occupies (deadlock) nor loses its parallelism; a third
# level runs inline.
_pools = (ThreadPoolExecutor(max_workers=FANOUT_WORKERS * 4, thread_name_prefix="spotify-fanout-0"),
          ThreadPoolExecutor(max_workers=FANOUT_WORKERS * 4, thread_name_prefix="spotify-fanout-1"))


def _windowed(fns, workers):
    """Run `fns` on the pool for this nesting level, at most `workers` at a
    time; results align with `fns`. The first failure (in `fns` order)
    propagates once the callables already started have finished."""
    return fanout.windowed(_pools, "spotify-fanout", fns, workers)


def run_parallel(fns, workers=FANOUT_WORKERS):
    """Run zero-arg callables in parallel; results align with `fns`.
    Exceptions propagate from the first failing call."""
    if not fns:
        return []
    if len(fns) == 1:
        return [fns[0]()]
    return _windowed(fns, workers)


if __name__ == "__main__":
    # Smoke test: python spotify/fetch.py [track id]
    target = sys.argv[1] if len(sys.argv) > 1 else "11dFghVXANMlKmJXsNCbNl"
    data = pathfinder("getTrack", {"uri": f"spotify:track:{target}"})
    track = data.get("trackUnion") or {}
    print(track.get("name"), "- playcount", track.get("playcount"))
