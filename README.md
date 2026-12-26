# Social Feed

A scheduled GitHub Action collects public posts and saves them to private
storage. The site that shows them is behind a sign-in. This repo is public, so
nothing in it says what is being collected, and nothing collected is kept here.

| Thing | Where it lives |
|---|---|
| Page list | private storage; the `SOURCES_JSON` secret seeds it and is the fallback |
| Posts and pictures | private storage, reached through `cloud.py` |
| Files passed between jobs | encrypted with the `FEED_PASSPHRASE` secret |
| Logs and run summaries | names and links stripped by `scrub()` in `collect.py`; keyed tags instead |

Print only through `log()`. A bare `print` skips the scrubbing.

`cloud.py` has no password. GitHub signs a token naming this repo and workflow,
and the site checks the signature.

Run `python tests/test_collect.py` after changing the collector.
