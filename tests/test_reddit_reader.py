"""Known-answer tests for reddit_reader. Every sample below is made up: no real Reddit
content, no real usernames. No test touches the network; a fake transport stands in."""
import base64
import datetime as dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import reddit_reader as rr  # noqa: E402


def post(pid, title, comments, score=10, subreddit="Edmonton", author="sample_poster"):
    return {"kind": "t3", "data": {
        "id": pid, "subreddit": subreddit, "title": title, "author": author,
        "score": score, "num_comments": comments, "created_utc": 1795953600,
        "permalink": "/r/%s/comments/%s/sample/" % (subreddit, pid), "stickied": False}}


def comment(cid, author, body, replies="", score=5):
    return {"kind": "t1", "data": {
        "id": cid, "author": author, "body": body, "score": score, "created_utc": 1795953700,
        "permalink": "/r/Edmonton/comments/abc123/sample/%s/" % cid, "replies": replies}}


def listing(children):
    return {"kind": "Listing", "data": {"children": children}}


def as_response(obj, status=200, headers=None):
    return status, dict(headers or {}), json.dumps(obj).encode("utf-8")


TOKEN_OK = as_response({"access_token": "fake-token-value", "token_type": "bearer", "expires_in": 3600})

EDMONTON = listing([
    post("aaa111", "City council approves budget increase", 240),
    post("aaa222", "Lost cat near Whyte Avenue", 12),
    post("aaa333", "Province announces health care restructuring", 410),
])
CALGARY = listing([
    post("bbb111", "Council debates transit budget", 95, subreddit="Calgary"),
    post("bbb222", "Best pizza downtown?", 300, subreddit="Calgary"),
])

THREAD_ABC = [
    listing([post("abc123", "City council approves budget increase", 4)]),
    listing([
        comment("c1", "sample_user_1", "First point.", replies=listing([
            comment("c2", "sample_user_2", "A reply.", replies=listing([
                comment("c3", "sample_user_3", "A reply to the reply."),
            ])),
        ])),
        comment("c4", "[deleted]", "[deleted]"),
        {"kind": "more", "data": {"count": 37, "children": ["x1", "x2"]}},
        comment("c5", "sample_user_5", "Second point."),
    ]),
]


class FakeTransport:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers, data):
        self.calls.append((method, url, dict(headers), data))
        for prefix, response in self.routes:
            if url.startswith(prefix):
                return response(method, url, headers, data) if callable(response) else response
        return 404, {}, b"{}"


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state = self._tmp.name
        self.day = ["2026-11-29"]
        self.slept = []

    def tearDown(self):
        self._tmp.cleanup()

    def budget(self):
        return rr.Budget(self.state, today_fn=lambda: self.day[0])

    def reader(self, routes):
        transport = FakeTransport(routes)
        reader = rr.RedditReader("sample_owner", "cid", "csecret", self.budget(),
                                 transport=transport, sleep=self.slept.append)
        return reader, transport


class UserAgentTests(Base):
    def test_format(self):
        self.assertEqual(rr.build_user_agent("sample_owner"),
                         "windows:personal-news-digest-reader:v0.1.0 (by /u/sample_owner)")

    def test_accepts_u_prefix(self):
        self.assertEqual(rr.build_user_agent("u/Sample-Owner_1"),
                         "windows:personal-news-digest-reader:v0.1.0 (by /u/Sample-Owner_1)")

    def test_refuses_missing_username(self):
        for bad in (None, "", "  ", "ab", "has space", "x" * 21):
            with self.assertRaises(rr.SettingsError):
                rr.build_user_agent(bad)


class TokenTests(Base):
    def test_token_request_shape(self):
        reader, transport = self.reader([(rr.TOKEN_URL, TOKEN_OK)])
        self.assertEqual(reader.get_token(), "fake-token-value")
        method, url, headers, data = transport.calls[0]
        self.assertEqual((method, url), ("POST", "https://www.reddit.com/api/v1/access_token"))
        self.assertEqual(data, b"grant_type=client_credentials")
        self.assertEqual(headers["Authorization"],
                         "Basic " + base64.b64encode(b"cid:csecret").decode("ascii"))
        self.assertEqual(headers["User-Agent"],
                         "windows:personal-news-digest-reader:v0.1.0 (by /u/sample_owner)")

    def test_token_is_requested_once_per_run(self):
        reader, transport = self.reader([(rr.TOKEN_URL, TOKEN_OK)])
        reader.get_token()
        reader.get_token()
        self.assertEqual(len(transport.calls), 1)

    def test_token_failure_raises(self):
        reader, _ = self.reader([(rr.TOKEN_URL, as_response({"error": "invalid_grant"}, status=401))])
        with self.assertRaises(rr.AuthError):
            reader.get_token()


class ListingTests(Base):
    def test_listing_url_and_fields(self):
        reader, transport = self.reader([
            (rr.TOKEN_URL, TOKEN_OK),
            (rr.API_BASE + "/r/Edmonton/", as_response(EDMONTON)),
        ])
        posts = reader.listing("Edmonton")
        self.assertEqual(transport.calls[1][0], "GET")
        self.assertEqual(transport.calls[1][1],
                         "https://oauth.reddit.com/r/Edmonton/top?t=day&limit=25&raw_json=1")
        self.assertEqual(transport.calls[1][2]["Authorization"], "bearer fake-token-value")
        self.assertEqual([p["id"] for p in posts], ["aaa111", "aaa222", "aaa333"])
        first = posts[0]
        self.assertEqual(first["title"], "City council approves budget increase")
        self.assertEqual(first["num_comments"], 240)
        self.assertEqual(first["author"], "sample_poster")
        self.assertEqual(first["permalink"],
                         "https://www.reddit.com/r/Edmonton/comments/aaa111/sample/")
        # 1795953600 / 86400 = 20786.5 days after 1970-01-01, which is 2026-11-29 at 12:00 UTC.
        self.assertEqual(first["created_utc"], "2026-11-29T12:00:00Z")

    def test_empty_listing(self):
        self.assertEqual(rr.parse_listing(listing([])), [])
        self.assertEqual(rr.parse_listing({}), [])

    def test_invalid_names_are_refused_before_any_request(self):
        reader, transport = self.reader([(rr.TOKEN_URL, TOKEN_OK)])
        for bad in ("Edmonton/../x", "a", "has space", "Edmonton?x=1", ""):
            with self.assertRaises(rr.SettingsError):
                reader.listing(bad)
        for bad in ("ABC123", "abc/123", "", "abc123?x", "a" * 11):
            with self.assertRaises(rr.SettingsError):
                reader.thread(bad)
        self.assertEqual(transport.calls, [])


class CommentTests(Base):
    def test_flatten_order_depth_and_drops(self):
        flat = rr.flatten_comments(THREAD_ABC[1])
        self.assertEqual([c["id"] for c in flat], ["c1", "c2", "c3", "c5"])
        self.assertEqual([c["depth"] for c in flat], [0, 1, 2, 0])
        self.assertEqual([c["author"] for c in flat],
                         ["sample_user_1", "sample_user_2", "sample_user_3", "sample_user_5"])

    def test_removed_comment_is_dropped_but_replies_kept(self):
        payload = listing([comment("r1", "sample_user_1", "[removed]", replies=listing([
            comment("r2", "sample_user_2", "Still here.")]))])
        flat = rr.flatten_comments(payload)
        self.assertEqual([(c["id"], c["depth"]) for c in flat], [("r2", 1)])

    def test_cap_at_100(self):
        many = listing([comment("k%d" % i, "sample_user", "text %d" % i) for i in range(150)])
        self.assertEqual(len(rr.flatten_comments(many)), 100)
        self.assertEqual(len(rr.flatten_comments(many, cap=7)), 7)

    def test_zero_comments(self):
        self.assertEqual(rr.flatten_comments(listing([])), [])
        self.assertEqual(rr.flatten_comments({}), [])

    def test_thread_request_url_and_result(self):
        reader, transport = self.reader([
            (rr.TOKEN_URL, TOKEN_OK),
            (rr.API_BASE + "/comments/abc123", as_response(THREAD_ABC)),
        ])
        thread = reader.thread("abc123")
        self.assertEqual(transport.calls[1][1],
                         "https://oauth.reddit.com/comments/abc123?sort=top&limit=100&raw_json=1")
        self.assertEqual(thread["id"], "abc123")
        self.assertEqual(len(thread["comments"]), 4)
        self.assertEqual(len(transport.calls), 2)  # one token, one thread: 'more' stubs not followed


class WhitelistTests(Base):
    def test_only_three_request_shapes_are_allowed(self):
        rr.check_allowed("POST", rr.TOKEN_URL)
        rr.check_allowed("GET", "https://oauth.reddit.com/r/Edmonton/top?t=day&limit=25&raw_json=1")
        rr.check_allowed("GET", "https://oauth.reddit.com/comments/abc123?sort=top&limit=100&raw_json=1")
        refused = [
            ("POST", "https://oauth.reddit.com/api/comment"),
            ("POST", "https://oauth.reddit.com/api/vote"),
            ("POST", "https://oauth.reddit.com/api/submit"),
            ("POST", "https://oauth.reddit.com/api/compose"),
            ("GET", "https://oauth.reddit.com/user/sample_user_1/comments"),
            ("GET", "https://oauth.reddit.com/user/sample_user_1/about"),
            ("GET", "https://oauth.reddit.com/r/Edmonton/search?q=x"),
            ("GET", "https://oauth.reddit.com/api/morechildren?link_id=t3_abc123"),
            ("GET", "https://www.reddit.com/r/Edmonton/top.json"),
            ("GET", "https://example.com/r/Edmonton/top?t=day&limit=25&raw_json=1"),
            ("DELETE", "https://oauth.reddit.com/comments/abc123?sort=top&limit=100&raw_json=1"),
            ("GET", rr.TOKEN_URL),
        ]
        for method, url in refused:
            with self.assertRaises(rr.ForbiddenRequest, msg="%s %s" % (method, url)):
                rr.check_allowed(method, url)

    def test_refused_request_is_never_sent_or_counted(self):
        reader, transport = self.reader([(rr.TOKEN_URL, TOKEN_OK)])
        with self.assertRaises(rr.ForbiddenRequest):
            reader._request("POST", "https://oauth.reddit.com/api/comment", {}, b"x")
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.budget().usage()["requests"], 0)


class BudgetTests(Base):
    def test_request_cap_is_49_and_the_50th_is_not_sent(self):
        budget = self.budget()
        for _ in range(49):
            budget.spend_request()
        self.assertEqual(budget.usage()["requests"], 49)
        with self.assertRaises(rr.BudgetExceeded):
            budget.spend_request()
        self.assertEqual(budget.usage()["requests"], 49)
        reader, transport = self.reader([(rr.TOKEN_URL, TOKEN_OK)])
        with self.assertRaises(rr.BudgetExceeded):
            reader.get_token()
        self.assertEqual(transport.calls, [])

    def test_cap_is_shared_across_runs_and_resets_next_day(self):
        self.budget().spend_request()
        self.budget().spend_request()
        self.assertEqual(self.budget().usage()["requests"], 2)   # a second 'run' sees the first
        self.day[0] = "2026-11-30"
        self.assertEqual(self.budget().usage(), {"date": "2026-11-30", "requests": 0, "threads": 0})

    def test_thread_cap_is_10_per_day(self):
        reader, transport = self.reader([
            (rr.TOKEN_URL, TOKEN_OK),
            (rr.API_BASE + "/comments/", as_response(THREAD_ABC)),
        ])
        for i in range(10):
            reader.thread("t%d" % i)
        with self.assertRaises(rr.BudgetExceeded):
            reader.thread("t10")
        gets = [c for c in transport.calls if c[0] == "GET"]
        self.assertEqual(len(gets), 10)
        self.assertEqual(self.budget().usage()["threads"], 10)

    def test_pacing_between_requests(self):
        reader, _ = self.reader([
            (rr.TOKEN_URL, TOKEN_OK),
            (rr.API_BASE + "/r/Edmonton/", as_response(EDMONTON)),
            (rr.API_BASE + "/r/Calgary/", as_response(CALGARY)),
        ])
        reader.listing("Edmonton")
        reader.listing("Calgary")
        self.assertEqual(self.slept, [2.0, 2.0])   # none before the first request


class RateLimitTests(Base):
    def test_stops_when_reddit_says_the_limit_is_nearly_used(self):
        low = as_response(EDMONTON, headers={"X-Ratelimit-Remaining": "1.0", "X-Ratelimit-Reset": "30"})
        reader, transport = self.reader([
            (rr.TOKEN_URL, TOKEN_OK),
            (rr.API_BASE + "/r/Edmonton/", low),
            (rr.API_BASE + "/r/Calgary/", as_response(CALGARY)),
        ])
        self.assertEqual(len(reader.listing("Edmonton")), 3)
        with self.assertRaises(rr.RateLimited):
            reader.listing("Calgary")
        self.assertEqual(len(transport.calls), 2)   # the Calgary request was never sent

    def test_plenty_remaining_does_not_stop(self):
        fine = as_response(EDMONTON, headers={"x-ratelimit-remaining": "97.0"})
        reader, _ = self.reader([
            (rr.TOKEN_URL, TOKEN_OK),
            (rr.API_BASE + "/r/Edmonton/", fine),
            (rr.API_BASE + "/r/Calgary/", as_response(CALGARY)),
        ])
        reader.listing("Edmonton")
        self.assertEqual(len(reader.listing("Calgary")), 2)

    def test_429_stops_the_run(self):
        reader, transport = self.reader([
            (rr.TOKEN_URL, TOKEN_OK),
            (rr.API_BASE + "/r/Edmonton/", (429, {}, b"{}")),
        ])
        posts, errors = rr.fetch_listings(reader, ["Edmonton", "Calgary"], set())
        self.assertEqual(posts, [])
        self.assertEqual(len(errors), 1)
        self.assertEqual(len(transport.calls), 2)   # token + Edmonton; Calgary not attempted


class SelectionTests(Base):
    def setUp(self):
        super().setUp()
        self.posts = rr.parse_listing(EDMONTON) + rr.parse_listing(CALGARY)

    def test_keywords_then_most_discussed(self):
        picked = rr.select_threads(self.posts, ["council", "health care", "budget"], set())
        self.assertEqual([p["id"] for p in picked], ["aaa333", "aaa111", "bbb111"])

    def test_reported_threads_are_left_out(self):
        picked = rr.select_threads(self.posts, ["council", "health care"], {"aaa333"})
        self.assertEqual([p["id"] for p in picked], ["aaa111", "bbb111"])

    def test_no_match_gives_nothing(self):
        self.assertEqual(rr.select_threads(self.posts, ["pipeline spill"], set()), [])

    def test_cap(self):
        many = rr.parse_listing(listing([post("m%02d" % i, "council item %d" % i, i) for i in range(30)]))
        self.assertEqual(len(rr.select_threads(many, ["council"], set())), 10)
        self.assertEqual(len(rr.select_threads(many, ["council"], set(), max_threads=3)), 3)
        self.assertEqual(len(rr.select_threads(many, ["council"], set(), max_threads=99)), 10)

    def test_empty_keywords_is_an_error(self):
        with self.assertRaises(rr.SettingsError):
            rr.select_threads(self.posts, [], set())


class ReportedStoreTests(Base):
    def test_ids_are_forgotten_after_48_hours(self):
        now = [dt.datetime(2026, 11, 29, 14, 0, tzinfo=dt.timezone.utc)]
        store = rr.ReportedStore(self.state, now_fn=lambda: now[0])
        store.mark(["aaa111"])
        now[0] = dt.datetime(2026, 11, 30, 14, 0, tzinfo=dt.timezone.utc)
        store.mark(["bbb111"])
        self.assertEqual(store.ids(), {"aaa111", "bbb111"})
        now[0] = dt.datetime(2026, 12, 1, 14, 0, 1, tzinfo=dt.timezone.utc)   # 48 h + 1 s after the first
        self.assertEqual(store.ids(), {"bbb111"})
        with open(os.path.join(self.state, "reported.json"), encoding="utf-8") as f:
            self.assertEqual(sorted(json.load(f)["ids"]), ["bbb111"])

    def test_store_holds_ids_only(self):
        store = rr.ReportedStore(self.state)
        store.mark(["aaa111"])
        with open(os.path.join(self.state, "reported.json"), encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("sample_user", text)
        self.assertNotIn("council", text)


class FullRunTests(Base):
    def test_run_counts_and_output(self):
        reader, transport = self.reader([
            (rr.TOKEN_URL, TOKEN_OK),
            (rr.API_BASE + "/r/Edmonton/", as_response(EDMONTON)),
            (rr.API_BASE + "/r/Calgary/", as_response(CALGARY)),
            (rr.API_BASE + "/comments/", as_response(THREAD_ABC)),
        ])
        result = rr.run_once(reader, ["Edmonton", "Calgary"], ["health care", "transit"], set())
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(result["threads"]), 2)                      # aaa333 and bbb111
        self.assertEqual([c[0] for c in transport.calls], ["POST", "GET", "GET", "GET", "GET"])
        self.assertEqual(result["usage"], {"date": "2026-11-29", "requests": 5, "threads": 2})
        self.assertEqual(os.listdir(self.state), ["usage.json"])         # nothing else written

    def test_settings_limit_on_subreddits(self):
        path = os.path.join(self.state, "settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"reddit_username": "sample_owner",
                       "subreddits": ["Sub%d" % i for i in range(9)]}, f)
        with self.assertRaises(rr.SettingsError):
            rr.load_settings(path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
