#!/usr/bin/env python3
"""reddit_reader: a small read-only reader for one person's private news digest.

What it does, once a day:
  1. asks Reddit for an application-only OAuth token (no user login);
  2. reads the day's most active posts in a short list of named subreddits
     (one request per subreddit);
  3. reads the comments of a few chosen threads (one request per thread);
  4. prints what it read as JSON on standard output and exits.

What it cannot do, by construction (see check_allowed):
  - it can only send a token request and two kinds of GET request;
  - it has no code path that posts, comments, votes, messages or edits anything.

It keeps nothing it reads. The only files it writes are a daily request counter
and a list of thread IDs already reported, pruned after 48 hours.

Standard library only. Python 3.9 or newer.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

VERSION = "0.1.0"
APP_ID = "personal-news-digest-reader"
PLATFORM = "windows"

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API_BASE = "https://oauth.reddit.com"
SITE_BASE = "https://www.reddit.com"

# Hard limits. They mirror the data access request and are deliberately not
# settings: raising one means editing this file and telling Reddit first.
MAX_REQUESTS_PER_DAY = 49          # "under 50 API requests per day in total"
MAX_THREADS_PER_DAY = 10           # "at most 10 thread requests"
MAX_COMMENTS_PER_THREAD = 100      # "up to 100 per thread"
MAX_SUBREDDITS = 8                 # a short, named list
LISTING_LIMIT = 25                 # posts asked for per subreddit listing
REPORTED_TTL_HOURS = 48            # thread IDs already reported are forgotten after this
MIN_SECONDS_BETWEEN_REQUESTS = 2.0
RATE_LIMIT_FLOOR = 2.0             # stop when Reddit says fewer than this many requests remain
MAX_RESPONSE_BYTES = 8_000_000
HTTP_TIMEOUT_SECONDS = 30

_SUBREDDIT_RE = re.compile(r"^[A-Za-z0-9_]{2,21}$")
_THREAD_ID_RE = re.compile(r"^[a-z0-9]{1,10}$")
_LISTING_URL_RE = re.compile(
    r"^https://oauth\.reddit\.com/r/[A-Za-z0-9_]{2,21}/top\?t=day&limit=\d{1,3}&raw_json=1$"
)
_COMMENTS_URL_RE = re.compile(
    r"^https://oauth\.reddit\.com/comments/[a-z0-9]{1,10}\?sort=top&limit=\d{1,3}&raw_json=1$"
)


class ReaderError(Exception):
    """Base class for everything this reader raises on purpose."""


class SettingsError(ReaderError):
    pass


class BudgetExceeded(ReaderError):
    pass


class ForbiddenRequest(ReaderError):
    pass


class RateLimited(ReaderError):
    pass


class AuthError(ReaderError):
    pass


# --------------------------------------------------------------------------
# Small file helpers
# --------------------------------------------------------------------------

def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


def write_json_atomic(path, data):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def utc_today():
    return utc_now().strftime("%Y-%m-%d")


def iso_utc(epoch_seconds):
    try:
        return dt.datetime.fromtimestamp(float(epoch_seconds), dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except (TypeError, ValueError, OverflowError, OSError):
        return None


# --------------------------------------------------------------------------
# Validation and the request whitelist
# --------------------------------------------------------------------------

def validate_subreddit(name):
    if not isinstance(name, str) or not _SUBREDDIT_RE.match(name):
        raise SettingsError("not a valid subreddit name: %r" % (name,))
    return name


def validate_thread_id(thread_id):
    if not isinstance(thread_id, str) or not _THREAD_ID_RE.match(thread_id):
        raise SettingsError("not a valid thread id: %r" % (thread_id,))
    return thread_id


def check_allowed(method, url):
    """The complete list of requests this program may send. Everything else is refused."""
    if method == "POST" and url == TOKEN_URL:
        return
    if method == "GET" and (_LISTING_URL_RE.match(url) or _COMMENTS_URL_RE.match(url)):
        return
    raise ForbiddenRequest("refused: %s %s is not a request this reader makes" % (method, url))


def build_user_agent(username):
    """Reddit's required form: <platform>:<app ID>:<version string> (by /u/<reddit username>)."""
    if not isinstance(username, str):
        raise SettingsError("reddit_username is missing from the settings file")
    name = username.strip()
    if name.lower().startswith("/u/"):
        name = name[3:]
    elif name.lower().startswith("u/"):
        name = name[2:]
    if not re.match(r"^[A-Za-z0-9_-]{3,20}$", name):
        raise SettingsError("reddit_username is missing or not a valid Reddit username")
    return "%s:%s:v%s (by /u/%s)" % (PLATFORM, APP_ID, VERSION, name)


# --------------------------------------------------------------------------
# Daily budget (persisted, so two runs in one day share one allowance)
# --------------------------------------------------------------------------

class Budget:
    def __init__(self, state_dir, today_fn=utc_today):
        self.path = os.path.join(state_dir, "usage.json")
        self.today_fn = today_fn

    def _load(self):
        today = self.today_fn()
        data = read_json(self.path, {})
        if not isinstance(data, dict) or data.get("date") != today:
            data = {"date": today, "requests": 0, "threads": 0}
        data["requests"] = int(data.get("requests", 0))
        data["threads"] = int(data.get("threads", 0))
        return data

    def usage(self):
        return self._load()

    def spend_request(self):
        data = self._load()
        if data["requests"] >= MAX_REQUESTS_PER_DAY:
            raise BudgetExceeded(
                "daily request cap reached (%d of %d); nothing was sent"
                % (data["requests"], MAX_REQUESTS_PER_DAY)
            )
        data["requests"] += 1
        write_json_atomic(self.path, data)

    def spend_thread(self):
        data = self._load()
        if data["threads"] >= MAX_THREADS_PER_DAY:
            raise BudgetExceeded(
                "daily thread cap reached (%d of %d); nothing was sent"
                % (data["threads"], MAX_THREADS_PER_DAY)
            )
        data["threads"] += 1
        write_json_atomic(self.path, data)


# --------------------------------------------------------------------------
# Thread IDs already reported (IDs only, forgotten after 48 hours)
# --------------------------------------------------------------------------

class ReportedStore:
    def __init__(self, state_dir, now_fn=utc_now):
        self.path = os.path.join(state_dir, "reported.json")
        self.now_fn = now_fn

    def _load_pruned(self):
        raw = read_json(self.path, {})
        entries = raw.get("ids", {}) if isinstance(raw, dict) else {}
        cutoff = self.now_fn() - dt.timedelta(hours=REPORTED_TTL_HOURS)
        kept = {}
        for thread_id, stamp in entries.items():
            try:
                when = dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=dt.timezone.utc
                )
            except (TypeError, ValueError):
                continue
            if when >= cutoff and _THREAD_ID_RE.match(str(thread_id)):
                kept[thread_id] = stamp
        if kept != entries:
            write_json_atomic(self.path, {"ids": kept})
        return kept

    def ids(self):
        return set(self._load_pruned())

    def mark(self, thread_ids):
        kept = self._load_pruned()
        stamp = self.now_fn().strftime("%Y-%m-%dT%H:%M:%SZ")
        for thread_id in thread_ids:
            kept[validate_thread_id(thread_id)] = stamp
        write_json_atomic(self.path, {"ids": kept})
        return sorted(kept)


# --------------------------------------------------------------------------
# Parsing Reddit's listing format
# --------------------------------------------------------------------------

def parse_listing(payload):
    """Posts (kind t3) from a listing, as plain dictionaries."""
    posts = []
    children = (payload or {}).get("data", {}).get("children", [])
    for child in children:
        if not isinstance(child, dict) or child.get("kind") != "t3":
            continue
        d = child.get("data", {})
        thread_id = d.get("id")
        if not isinstance(thread_id, str) or not _THREAD_ID_RE.match(thread_id):
            continue
        posts.append(
            {
                "id": thread_id,
                "subreddit": d.get("subreddit"),
                "title": d.get("title"),
                "author": d.get("author"),
                "score": d.get("score"),
                "num_comments": d.get("num_comments") or 0,
                "created_utc": iso_utc(d.get("created_utc")),
                "permalink": SITE_BASE + d["permalink"] if d.get("permalink") else None,
                "stickied": bool(d.get("stickied")),
            }
        )
    return posts


def flatten_comments(payload, cap=MAX_COMMENTS_PER_THREAD):
    """Comments (kind t1) in reading order, with depth. Never follows 'more' stubs,
    so a thread always costs exactly one request. Deleted and removed comments are dropped."""
    out = []

    def walk(children, depth):
        for child in children:
            if len(out) >= cap:
                return
            if not isinstance(child, dict) or child.get("kind") != "t1":
                continue
            d = child.get("data", {})
            author = d.get("author")
            body = d.get("body")
            gone = author in (None, "", "[deleted]") or body in (None, "", "[deleted]", "[removed]")
            if not gone:
                out.append(
                    {
                        "id": d.get("id"),
                        "author": author,
                        "body": body,
                        "score": d.get("score"),
                        "depth": depth,
                        "created_utc": iso_utc(d.get("created_utc")),
                        "permalink": SITE_BASE + d["permalink"] if d.get("permalink") else None,
                    }
                )
            replies = d.get("replies")
            if isinstance(replies, dict):
                walk(replies.get("data", {}).get("children", []), depth + 1)

    walk((payload or {}).get("data", {}).get("children", []), 0)
    return out[:cap]


def select_threads(posts, keywords, reported_ids, max_threads=MAX_THREADS_PER_DAY):
    """The most-discussed posts whose titles mention one of the owner's interest keywords,
    leaving out threads already reported. A simple, inspectable rule."""
    wanted = [k.casefold() for k in keywords if isinstance(k, str) and k.strip()]
    if not wanted:
        raise SettingsError("interest_keywords is empty, so there is nothing to select by")
    picked = []
    seen = set()
    for post in posts:
        if post["id"] in reported_ids or post["id"] in seen:
            continue
        title = (post.get("title") or "").casefold()
        if any(k in title for k in wanted):
            picked.append(post)
            seen.add(post["id"])
    picked.sort(key=lambda p: (-(p.get("num_comments") or 0), -(p.get("score") or 0), p["id"]))
    return picked[: max(0, min(max_threads, MAX_THREADS_PER_DAY))]


# --------------------------------------------------------------------------
# The reader
# --------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a redirect would be a request outside the whitelist and the budget


def urllib_transport(method, url, headers, data):
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as r:
            return r.status, dict(r.headers.items()), r.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as e:
        hdrs = dict(e.headers.items()) if e.headers else {}
        return e.code, hdrs, e.read(MAX_RESPONSE_BYTES)


class RedditReader:
    def __init__(self, username, client_id, client_secret, budget,
                 transport=urllib_transport, sleep=time.sleep):
        self.user_agent = build_user_agent(username)
        if not client_id or not client_secret:
            raise SettingsError("Reddit client id or secret is not set in the environment")
        self._client_id = client_id
        self._client_secret = client_secret
        self.budget = budget
        self.transport = transport
        self.sleep = sleep
        self._token = None
        self._sent_any = False
        self._rate_limited = False

    def _request(self, method, url, headers, data=None):
        check_allowed(method, url)
        if self._rate_limited:
            raise RateLimited("stopped: Reddit reported the rate limit is nearly used up")
        self.budget.spend_request()
        if self._sent_any:
            self.sleep(MIN_SECONDS_BETWEEN_REQUESTS)
        self._sent_any = True
        status, resp_headers, body = self.transport(method, url, headers, data)
        hdrs = {str(k).lower(): v for k, v in (resp_headers or {}).items()}
        try:
            remaining = float(hdrs.get("x-ratelimit-remaining"))
        except (TypeError, ValueError):
            remaining = None
        if remaining is not None and remaining < RATE_LIMIT_FLOOR:
            self._rate_limited = True
        if status == 429:
            self._rate_limited = True
            raise RateLimited("stopped: Reddit answered 429 (too many requests)")
        return status, hdrs, body

    def get_token(self):
        if self._token:
            return self._token
        pair = ("%s:%s" % (self._client_id, self._client_secret)).encode("utf-8")
        headers = {
            "Authorization": "Basic " + base64.b64encode(pair).decode("ascii"),
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": self.user_agent,
        }
        status, _, body = self._request("POST", TOKEN_URL, headers, b"grant_type=client_credentials")
        if status != 200:
            raise AuthError("token request failed with HTTP %s" % status)
        try:
            token = json.loads(body.decode("utf-8")).get("access_token")
        except (ValueError, AttributeError):
            token = None
        if not token:
            raise AuthError("token response held no access_token")
        self._token = token
        return token

    def _api_get(self, url):
        headers = {"Authorization": "bearer " + self.get_token(), "User-Agent": self.user_agent}
        status, hdrs, body = self._request("GET", url, headers)
        if status == 401:
            raise AuthError("Reddit rejected the token (HTTP 401)")
        return status, hdrs, body

    def listing(self, subreddit):
        validate_subreddit(subreddit)
        url = "%s/r/%s/top?t=day&limit=%d&raw_json=1" % (API_BASE, subreddit, LISTING_LIMIT)
        status, _, body = self._api_get(url)
        if status != 200:
            raise ReaderError("listing for r/%s failed with HTTP %s" % (subreddit, status))
        return parse_listing(json.loads(body.decode("utf-8")))

    def thread(self, thread_id):
        validate_thread_id(thread_id)
        self.get_token()            # so a missing token never costs a thread allowance
        self.budget.spend_thread()
        url = "%s/comments/%s?sort=top&limit=%d&raw_json=1" % (
            API_BASE, thread_id, MAX_COMMENTS_PER_THREAD)
        status, _, body = self._api_get(url)
        if status != 200:
            raise ReaderError("thread %s failed with HTTP %s" % (thread_id, status))
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, list) or len(payload) < 2:
            raise ReaderError("thread %s came back in an unexpected shape" % thread_id)
        posts = parse_listing(payload[0])
        post = posts[0] if posts else {"id": thread_id}
        post = dict(post)
        post["comments"] = flatten_comments(payload[1], MAX_COMMENTS_PER_THREAD)
        return post


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def fetch_listings(reader, subreddits, reported_ids):
    posts, errors = [], []
    for name in subreddits:
        try:
            for post in reader.listing(name):
                if post["id"] not in reported_ids:
                    posts.append(post)
        except (BudgetExceeded, RateLimited, AuthError) as e:
            errors.append(str(e))
            break
        except ReaderError as e:
            errors.append(str(e))
    return posts, errors


def fetch_threads(reader, thread_ids):
    threads, errors = [], []
    for thread_id in thread_ids:
        try:
            threads.append(reader.thread(thread_id))
        except (BudgetExceeded, RateLimited, AuthError) as e:
            errors.append(str(e))
            break
        except ReaderError as e:
            errors.append(str(e))
    return threads, errors


def run_once(reader, subreddits, keywords, reported_ids):
    posts, errors = fetch_listings(reader, subreddits, reported_ids)
    chosen = select_threads(posts, keywords, reported_ids) if posts else []
    threads, more_errors = fetch_threads(reader, [p["id"] for p in chosen])
    return {
        "generated_utc": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "threads": threads,
        "errors": errors + more_errors,
        "usage": reader.budget.usage(),
    }


def load_settings(path):
    data = read_json(path, None)
    if not isinstance(data, dict):
        raise SettingsError("settings file not found or not valid JSON: %s" % path)
    subreddits = data.get("subreddits")
    if not isinstance(subreddits, list) or not subreddits:
        raise SettingsError("settings must list at least one subreddit")
    if len(subreddits) > MAX_SUBREDDITS:
        raise SettingsError("settings list %d subreddits; the limit is %d"
                            % (len(subreddits), MAX_SUBREDDITS))
    data["subreddits"] = [validate_subreddit(s) for s in subreddits]
    data.setdefault("interest_keywords", [])
    state_dir = data.get("state_dir") or "state"
    if not os.path.isabs(state_dir):
        state_dir = os.path.join(os.path.dirname(os.path.abspath(path)), state_dir)
    data["state_dir"] = state_dir
    return data


def make_reader(settings):
    return RedditReader(
        settings.get("reddit_username"),
        os.environ.get("REDDIT_CLIENT_ID"),
        os.environ.get("REDDIT_CLIENT_SECRET"),
        Budget(settings["state_dir"]),
    )


def emit(obj):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    json.dump(obj, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="Read-only Reddit reader for a personal news digest.")
    parser.add_argument("--settings", default=os.path.join(here, "settings.json"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="show today's request and thread counts (no network)")
    sub.add_parser("listings", help="print today's most active posts in the named subreddits")
    p_threads = sub.add_parser("threads", help="print the comments of the given thread IDs")
    p_threads.add_argument("ids", nargs="+")
    sub.add_parser("run", help="listings, then the most-discussed threads matching the keywords")
    p_mark = sub.add_parser("mark-reported", help="remember thread IDs for 48 hours (no network)")
    p_mark.add_argument("ids", nargs="+")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.settings)
        reported = ReportedStore(settings["state_dir"])
        if args.command == "status":
            emit({"usage": Budget(settings["state_dir"]).usage(),
                  "limits": {"requests_per_day": MAX_REQUESTS_PER_DAY,
                             "threads_per_day": MAX_THREADS_PER_DAY,
                             "comments_per_thread": MAX_COMMENTS_PER_THREAD},
                  "reported_ids": sorted(reported.ids())})
            return 0
        if args.command == "mark-reported":
            emit({"reported_ids": reported.mark(args.ids)})
            return 0
        reader = make_reader(settings)
        if args.command == "listings":
            posts, errors = fetch_listings(reader, settings["subreddits"], reported.ids())
            emit({"posts": posts, "errors": errors, "usage": reader.budget.usage()})
            return 0 if not errors else 1
        if args.command == "threads":
            if len(args.ids) > MAX_THREADS_PER_DAY:
                raise SettingsError("at most %d threads may be read per day" % MAX_THREADS_PER_DAY)
            ids = [validate_thread_id(i) for i in args.ids]
            threads, errors = fetch_threads(reader, ids)
            emit({"threads": threads, "errors": errors, "usage": reader.budget.usage()})
            return 0 if not errors else 1
        if args.command == "run":
            result = run_once(reader, settings["subreddits"], settings["interest_keywords"],
                              reported.ids())
            emit(result)
            return 0 if not result["errors"] else 1
    except ReaderError as e:
        sys.stderr.write("reddit_reader: %s\n" % e)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
