# Hermes Research Sources

This Hermes plugin gives the agent five tools to search YouTube, fetch captions, search and read Reddit, and find public Meta posts.

## Why

- Search YouTube and fetch available captions without downloading video or audio.
- Search Reddit and read threads directly instead of running the Reddit command-line helper by hand.
- Search public Instagram, Facebook, and Threads posts from one tool when you have access to Muse.

## Requirements

- Use [Hermes Agent Oren](https://github.com/grantjayy/hermes-agent-oren) for native plugin settings and profile-scoped credentials. This plugin does not claim stock Hermes compatibility or a minimum version.
- `youtube_search` needs a YouTube Data API v3 key. Set `YOUTUBE_API_KEY` or `YOUTUBE_DATA_API_KEY` in the active Hermes profile.
- `youtube_transcript` needs no API key or account. It can only fetch captions YouTube makes available to the caption library.
- `reddit_search` and `reddit_read` need the `reddit-reading` helper shipped with Hermes. Neither tool requires a Reddit login. For fuller results, set both `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET` in the profile. Without them, both tools use anonymous feeds from Reddit in the Atom syndication format.
- `meta_search` needs a Muse account with service access and a dedicated Chrome profile already signed in at `muse.ai`. This repository cannot provision Muse access, and not every account has it. If you cannot sign in, leave the tool disabled. The plugin launches Chrome only on macOS. Other hosts need a reachable Chrome DevTools Protocol (CDP) endpoint for that signed-in profile.

## Install

1. Install the plugin in the active Hermes profile: `hermes plugins install grantjayy/hermes-research-sources`. Hermes manages the Python dependencies declared by the plugin.
2. If you installed it disabled, run `hermes plugins enable hermes-research-sources`.
3. Set credentials for the tools you want to use. Enable `meta_search` in the profile only after you have a working Muse session.

## Configuration

These are the plugin settings in the active profile's `config.yaml`, with their defaults:

```yaml
plugins:
  entries:
    hermes-research-sources:
      settings:
        enabled: true
        meta_search:
          enabled: false
          cdp_url: http://127.0.0.1:9223
          user_data_dir: ~/.hermes/chrome-muse
          chrome_app: /Applications/Google Chrome.app
          timeout_seconds: 360
```

- `enabled`: Allow the plugin tools to run after native plugin activation.
- `meta_search.enabled`: Offer and run `meta_search` only when this is `true`.
- `meta_search.cdp_url`: CDP endpoint for the dedicated browser profile.
- `meta_search.user_data_dir`: Dedicated Chrome profile directory and basis for the session lock path.
- `meta_search.chrome_app`: Chrome application path for automatic launch on macOS.
- `meta_search.timeout_seconds`: Total time for one query, including lock and startup waits. Use a positive number no greater than 400.

## How it works

The plugin registers tools directly with the Hermes agent. YouTube search uses the official Data API. The caption tool returns available text and timestamped segments.

The Reddit tools call the shipped helper and report which backend returned results. Anonymous feeds do not supply scores or nested comments. Neither backend guarantees complete comments.

The Meta tool submits a read-only research request in a fresh Muse chat. It returns an answer and citations without approving actions or signing in for you. It flags results without a Meta citation as degraded.

## Tests

Prepare the [isolated test environment](docs/reference.md#tests). Run both files from the Hermes host with no retries:

```bash
cd "$HOST"
for file in test_research_sources test_meta_search; do
  mkdir -p "$WORK/tmp/$file"
  env -i HOME="$WORK/userhome" PATH=/usr/bin:/bin:/usr/sbin:/sbin HERMES_HOME="$WORK/home" \
    HERMES_RUNTIME_DIR="$WORK/home/tools" TMPDIR="$WORK/tmp" HERMES_PYTHON="$WORK/test-venv/bin/python" \
    /bin/bash scripts/run_tests.sh "$PLUGIN/tests/$file.py" -j 1 --file-retries 0 --file-timeout 900 \
    --scratch-directory "$WORK/tmp/$file" -- -p no:cacheprovider \
    --junitxml="$WORK/evidence/$file.xml" || exit 1
done
```

Check the JUnit reports for failures, errors, and skips. The suite uses offline provider fakes and synthetic snapshots.

## License

[MIT](LICENSE).
