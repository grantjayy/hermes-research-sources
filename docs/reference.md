# Research sources reference

## YouTube

Search uses `YOUTUBE_API_KEY` first and `YOUTUBE_DATA_API_KEY` second. Caption text truncation does not truncate the timestamped segments.

Both tools close their own HTTP sessions and ignore ambient proxy and netrc settings. Each connect and read has a 30-second timeout, including caption requests and redirects. Provider failures omit response bodies and exception text.

## Reddit

The plugin looks for `reddit-reading` in bundled skills first and optional skills second. It runs the helper with the current interpreter and passes only the two Reddit credentials from the profile.

Reddit OAuth uses app credentials, not a user login. If OAuth fails and the helper falls back to an anonymous feed, the plugin rejects that result. Anonymous Atom feeds do not guarantee sorting or filtering.

Search rejects `hot` sort. The thread tool accepts a post URL, a bare post ID, or a `t3_` post ID. It accepts only supported Reddit thread paths and strips tracking parameters. It rejects parameters that change comment behavior.

The helper returns up to 40 comments, at a depth of up to 10, and clips bodies to 4,000 characters. The 240-second helper timeout leaves time for its own network retries and process cleanup.

## Meta

Pass `query` and optionally `platforms`, `from_date`, or `to_date`. Dates use `YYYY-MM-DD`. Without a platform filter, the tool searches Instagram, Facebook, and Threads. The prompt asks Muse to search Meta first and disclose any web fallback.

Sign in to Muse manually in a dedicated Chrome profile. Do not connect apps or store payment methods in that profile. Keep the Chrome DevTools endpoint private because it controls the signed-in browser.

The plugin locks the profile for one query at a time. It opens and closes its own Chrome window without quitting Chrome. It restores hidden windows and waits for 15 seconds of stable, visible results. It never resends a query.

Success includes `success: true`, `provider`, `tool`, `query`, and `platforms`. It also includes the `answer`, ordered `citations` with `url` and `platform`, and `browser_used`. The result also reports `thread_url`, `elapsed_seconds`, `degraded`, and `degraded_reason`.

Failure includes `success: false`, `tool`, `error`, and `error_type`. It can include a thread link and partial answer when available.

- `muse_busy`: Another query holds the profile lock.
- `muse_browser_unavailable`: The dedicated Chrome profile or DevTools endpoint is unavailable.
- `muse_login_required`: The profile is signed out of Muse.
- `muse_ui_changed`: The plugin cannot find the message composer.
- `muse_error`: Muse or the browser session failed.
- `muse_send_failed`: The plugin did not see the user message and its new thread link within the delivery window.
- `muse_needs_input`: Muse requested input that the tool did not provide.
- `muse_needs_approval`: Muse requested approval and the tool did not click it.
- `muse_timeout`: Muse did not finish before the query deadline.

## Tests

Use a separate checkout of [Hermes Agent Oren](https://github.com/grantjayy/hermes-agent-oren) with its native package manager and test runner. The tests use the isolation fixtures and Reddit helper from that checkout. Match the host lock to `tests/requirements-test.txt`. The host export does not include the `dev` or `test` dependency groups.

You need a Hermes tool store with Python and uv, and `rg` for the export check. Use a fresh `WORK` directory outside your live Hermes home. The setup only reads the live tool store. Prefer a disposable plugin checkout because the host runner can leave ignored bytecode files.

```bash
HOST=/absolute/hermes-agent-oren         # separate host checkout
PLUGIN=/absolute/hermes-research-sources  # this repository
WORK=/absolute/new-work-directory         # new, nothing else writes here
UV_CACHE=/absolute/uv-cache               # owned uv cache, builds may share it
TOOLS="$HOME/.hermes/tools"               # an installed Hermes tool store, read only
```

Copy Python and uv from the installed store into the test workspace. Check that the copied Python can import `encodings` before using it. Run the Hermes package manager with a separate home so it cannot write to the live installation.

```bash
mkdir -p "$WORK/home/tools" "$WORK/userhome" "$WORK/tmp" "$WORK/evidence" "$UV_CACHE"
PM_PY=$(/usr/bin/python3 - "$TOOLS" "$WORK/home/tools" python uv <<'EOF'
import json, pathlib, shutil, sys
src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
facts = json.loads((src / "facts.json").read_text())
picked = {name: facts["packages"][name] for name in sys.argv[3:]}
for record in picked.values():
    shutil.copytree(src / record["entry"], dst / record["entry"], symlinks=True)
(dst / "facts.json").write_text(json.dumps({"schema": facts["schema"], "packages": picked}))
print(dst / picked["python"]["entry"] / "bin" / "python3")
EOF
)
env -i HOME="$WORK/userhome" PATH=/usr/bin:/bin "$PM_PY" -c 'import encodings, sys; print(sys.version)'
cd "$HOST"
pm_build() {
  env -i HOME="$WORK/userhome" PATH=/usr/bin:/bin HERMES_HOME="$WORK/home" \
    HERMES_RUNTIME_DIR="$WORK/home/tools" TMPDIR="$WORK/tmp" PYTHONDONTWRITEBYTECODE=1 \
    "$PM_PY" -B -m pm.build_env "$@"
}
pm_build --source "$HOST" --export-requirements "$WORK/host-export.txt" --extra all \
  --cache "$UV_CACHE"
# The host export can pin Pillow 13.0.0 while browser-harness 0.1.13 requires 12.3.0.
# Reconcile those two pins only when both appear in the disposable test export.
if rg -q '^browser-harness==0\.1\.13 ' "$WORK/host-export.txt"; then
  sed 's/^pillow==13\.0\.0 /pillow==12.3.0 /' "$WORK/host-export.txt" > "$WORK/host-test-export.txt"
else
  cp "$WORK/host-export.txt" "$WORK/host-test-export.txt"
fi
cat "$WORK/host-test-export.txt" "$PLUGIN/requirements.txt" "$PLUGIN/tests/requirements-test.txt" \
  > "$WORK/requirements.txt"
pm_build --requirements "$WORK/requirements.txt" --out "$WORK/test-venv" --python "$PM_PY" \
  --cache "$UV_CACHE"
```

Run the [test command in the README](../README.md#tests) after the environment build succeeds.
