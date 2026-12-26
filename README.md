# Social Feed

A private, password-protected timeline. A scheduled GitHub Action collects public
posts, encrypts them, and GitHub Pages serves the locked page.

This repo is public, so nothing in it says what is being collected.

## What is locked

| Thing | How |
|---|---|
| The page list | `SOURCES_JSON` secret, never in the repo |
| The posts | `feed.enc`, encrypted with the `FEED_PASSPHRASE` secret |
| The preview pictures | `media/*.bin`, encrypted with a key kept inside the feed |
| Files passed between jobs | encrypted before upload |
| Logs and run summaries | names and links stripped by `scrub()` in `collect.py`; keyed tags instead |

Print only through `log()`. A bare `print` skips the scrubbing.

## Setup

1. Add two repository secrets: `SOURCES_JSON` and `FEED_PASSPHRASE`. Use a long
   random password: anyone can download the locked feed and guess offline.
2. Settings > Actions > General: *Read and write permissions*.
3. Settings > Pages > Source: *GitHub Actions*.
4. Upload the files. The heartbeat workflow starts a collection every 10 minutes.

Changing the password starts a new feed: delete `feed.enc` at the same time.

Run `python tests/test_collect.py` after changing the collector.
