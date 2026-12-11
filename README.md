# Personal news digest: Reddit reader

A small, read-only script that one person runs once a day on their own computer. It reads a few public Reddit threads so that a private daily news digest, emailed only to its owner, can include a short summary of how people are reacting to the news.

It is not a bot. It has no presence on Reddit: it never posts, comments, votes, messages or moderates.

## What it does

1. Asks Reddit for an application-only OAuth token. There is no user login.
2. Reads the day's most active posts in a short list of named subreddits. One request per subreddit.
3. Reads the comments of the threads chosen from those lists. One request per thread.
4. Prints what it read as JSON on standard output and exits.

The digest then describes the overall sentiment and the main opinions in each discussion. It does not repost comments. An individual post is mentioned, with a link back to Reddit, only when it is particularly substantive or informative.

## Hard limits

These are constants in `reddit_reader.py`, not settings.

| Limit | Value |
|---|---|
| API requests per day, token requests included | 49 at most |
| Threads read per day | 10 at most |
| Comments read per thread | 100 at most |
| Subreddits | 8 at most, named in the owner's settings |
| Pause between requests | 2 seconds |
| Requests the program is able to send | the token request, a subreddit's top-of-day listing, and a thread's comments |

The daily counts are saved to disk, so two runs on the same day share one allowance. A request over the limit is refused before it is sent. The script also stops when Reddit's rate-limit headers show the allowance is nearly used, or when Reddit answers 429.

## What it keeps

Nothing it reads. Posts, comments and usernames go to standard output for the digest step and are not written to disk by this script.

It writes two small files in a private `state` folder:

- `usage.json`: today's request and thread counts.
- `reported.json`: the IDs of threads already covered, so they are not repeated. IDs only, with no titles, text or usernames, and each is forgotten after 48 hours.

Comments and accounts that Reddit shows as deleted or removed are dropped as they are read.

## What it does not do

- No write actions of any kind. `check_allowed` in the source lists every request the program can send, and refuses everything else.
- No reading of user profiles or user histories.
- No following of "load more comments" links, so a thread always costs exactly one request.
- No training of any machine-learning or AI model. A separate, private step uses an AI model only to write the short summary described above.
- No commercial use.

## Running it

Requires Python 3.9 or newer and nothing else.

1. Copy `settings.example.json` to `settings.json` and fill in your own Reddit username, subreddits and keywords. `settings.json` is listed in `.gitignore` and stays on your computer.
2. Put your Reddit client ID and secret in the environment variables `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET`. They are never written to a file by this script.
3. Run one of:

```
python reddit_reader.py status
python reddit_reader.py listings
python reddit_reader.py threads <thread_id> [<thread_id> ...]
python reddit_reader.py run
python reddit_reader.py mark-reported <thread_id> [<thread_id> ...]
```

The script identifies itself to Reddit in the required form, `<platform>:<app ID>:<version string> (by /u/<reddit username>)`, using the username from your settings. It will not run without one.

## Tests

```
python -m unittest discover -s tests -v
```

The tests use made-up samples in Reddit's response format and a stand-in for the network, so they need no credentials and send nothing to Reddit. They check the request limits, the list of allowed requests, comment parsing, the 48-hour forgetting of thread IDs, and that nothing but the counter file is written during a run.
