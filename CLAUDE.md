# frizzle-phone

Discord bot using discord.py with aiosqlite/SQLite for persistence.

## Project Structure

- `src/frizzle_phone/` - main package source
- `tests/` - test files (`test_*.py` and `*_unit_test.py` patterns)
- `e2e/` - tests of the finished image and of the deployment, a uv project of its own ([README](e2e/README.md))
- `src/frizzle_phone/migrations/` - SQL migration files (SQLite-compatible)
- `src/frizzle_phone/__main__.py` - entrypoint (`frizzle-phone` console script / `python -m frizzle_phone`)

## Development

Package manager: **uv** (not pip). Use `uv run` for quick runs of a tool. **Bazel** is what CI runs: `bazel test //...` has the same tests and checks, and `//:image` is the production image.

- uv and Bazel's launcher are pinned in `aqua.yaml` only — after a bump, run `aqua update-checksum`. Bazel itself: `.bazelversion`; its modules: `MODULE.bazel`
- Bazel reads `uv.lock`. A package that the code imports also goes in `deps` in `BUILD.bazel`, and a new data file in `src/` or `tests/` must match a `glob` there
- Python is pinned in `.python-version`, `e2e/.python-version` and `MODULE.bazel` — bump them together
- Nothing less than 24 hours old: `tools/ci/check-cooldown.py` checks every pin
- `[tool.uv] exclude-newer` keeps releases less than 24 hours old out of `uv.lock`. For an urgent fix, exempt that one package with `exclude-newer-package`
- Upgrade dependencies with `uv lock --upgrade`
- `davey` stays below 0.2 until discord.py supports it (see `docs/dave-protocol.md`). davey 0.1.7 has no Python 3.15 wheel for linux/arm64, so uv builds it there with Rust from the devcontainer, and Bazel builds it from the sdist on every platform (`third_party/davey`). After a davey update, copy the sdist's new URL and hash from `uv.lock` to `MODULE.bazel`; `//third_party/davey:pin_test` reminds you
- The Wolfi packages of the image and the devcontainer are listed in `tools/images/python/apko.yaml` and `.devcontainer/apko.yaml`. `tools/ci/refresh-wolfi-locks.sh` updates their locks; a workflow does so weekly and opens a pull request, on which somebody has to press "Approve workflows to run"

### Devcontainer

The project uses a devcontainer. The justfile auto-detects whether you're inside the devcontainer or on the host:

- **Inside devcontainer**: commands run directly
- **On the host**: commands are wrapped with `devcontainer exec --workspace-folder .`

To start the devcontainer: `just up` (or `devcontainer up --workspace-folder .`)

Tests use in-memory SQLite and don't require any external database.

### Running the Server

Always use `./dev` to launch the server (in the devcontainer, which uses the host's network).

### Common Commands (via justfile)

- `just` - run all checks (lint, format, types, vulture)
- `just ci` - what CI runs: `bazel test //...`
- `just image` - build the production image and load it as `frizzle-phone:dev`
- `just smoke-image` - build that image and check its native parts
- `just e2e` - call that image end to end, against a fake Discord (`e2e/run`)
- `just e2e-check` - lint, type-check and unit-test `e2e/` itself
- `just test` - run tests
- `just testq` - run tests quick (`-qx --tb=line`)
- `just coverage` - run tests with HTML coverage report
- `just lint` - ruff check
- `just format` - ruff format
- `just types` - ty type check
- `just vulture` - dead code check
- `just resetdb` - delete local SQLite database
- `just up` - start the devcontainer

### CI Checks (all must pass)

1. `verify` - `bazel test //...`: ruff check, ruff format, ty, vulture, pytest with coverage, the packaging test and davey's own tests; then `e2e/check`, the same for `e2e/`
2. `packaging` - `uv run scripts/packaging_test.py`: builds the wheel, installs it in a fresh venv, verifies imports/resources/console script
3. `build` - `bazel test //...` on arm64, which production runs on, and the production image for both platforms
4. `smoke-test` - on both platforms, with the image that `publish` pushes: `tools/ci/smoke-image.sh` (native parts, user, signals, web + SIP on the host's network), then `e2e/run` (real calls, against a fake Discord)
5. CodeQL security scanning — `github-advanced-security[bot]` review comments block merge and must be resolved

### Does it work? Without calling yourself

- Before a deploy: `just image && just e2e`, or `e2e/run <image> [--baseline <deployed image>]`. Needs docker or podman, no secrets; 4 minutes. A changed behaviour that breaks a scenario is a finding: don't loosen the scenario
- After a deploy: `e2e/verify-live --expect-sha "$(git rev-parse origin/main)" --wait 30`, on the phones' network. It waits for the rollout and makes one real 1-second call to the beeps; ask before you run it. `e2e/verify-live.local.env` says where the deployment is
- Not covered: a voice connection to the real Discord (only with `verify-live --voice EXT`, which joins that channel), the real Cisco phone, and slow failures after more than a minute or two
- Never POST to `/extensions` of the live app: it replaces every extension

### Logs

Application logs are written to `frizzle-phone.log` in the project root.

### Pre-commit Hooks (lefthook)

Lefthook runs ruff, ty, vulture, and pytest on pre-commit. Direct commits to `master` are blocked by a branch guard.

## Documentation

- `DESIGN.md` documents the architecture, call flow, and audio pipeline — keep it up to date when changing components, call flow, or audio bridge logic
- When adding new technical concepts to `DESIGN.md`, add a footnote reference (`[^key]`) on the first occurrence and a footnote definition at the bottom (keep definitions sorted alphabetically by key)
- `docs/METRICS.md` is the Prometheus metrics reference and interpretation guide — keep it up to date when adding, removing, or changing metrics in `metrics.py`, `bridge_stats.py`, or `discord_voice_rx/stats.py`

## Testing Philosophy

- **Strongly prefer E2E/integration tests over mocks.** Write code that is testable through real interfaces (protocols, in-memory DBs, real UDP sockets, etc.) rather than patching internals.
- **Mocking is a last resort** — only mock when the real dependency is truly unavailable in tests (e.g. Discord gateway, external APIs). If you can use a test double (fake/stub) that implements a protocol, prefer that over `unittest.mock`.
- **Don't add a unit test if the functionality is already covered by an integration test.** Redundant tests are maintenance burden. Check existing E2E tests before writing new ones.
- **Design for testability** — use dependency injection, protocols, and thin wrappers around external services so the real logic can be exercised without mocks.
- **Review plans for SOLID principles** — before implementing, check that the design uses dependency inversion (depend on protocols, not concretions), single responsibility, and interface segregation so that components are inherently testable without mocks.

## Conventions

- PR target branch: `main`
- Repo does not allow merge commits (use squash merge)
- GitHub Actions pins dependencies by SHA with version comments
- SIP code (`src/frizzle_phone/sip/`) is annotated with RFC section references — when modifying SIP logic, cite the relevant RFC section (e.g. `# RFC 3261 §17.2.1: ...`). Use the `/rfc-sip-lookup` skill to find the correct sections.

### PR Labels
When creating PRs with `gh pr create`, apply appropriate labels with `--label`:
- `breaking-change` — requires end-user action beyond updating the app version (e.g. config changes, manual migration, env var renames, Python version upgrades)
- `bug` — bug fixes
- `enhancement` — new user-facing features or improvements (not meta/infra changes like CI, tooling, or repo config)
- `documentation` — docs-only changes
- `ci` — CI/CD, Docker, devcontainer changes
- `sip` — SIP/RTP/SDP protocol changes
- `audio` — audio bridge, synthesis changes
- `database` — migrations, database.py changes

The `actions/labeler` workflow also auto-labels based on file paths and branch names, but explicit labels on PR creation are preferred for accuracy (especially `bug` vs `enhancement`).

## Database

- SQLite DB path: configurable via `DATABASE_PATH` env var (default: `frizzle-phone.db` in working dir)
- Migration runner (`database.py`): uses explicit `BEGIN`/`COMMIT` transactions — do NOT use `executescript()` (it issues an implicit COMMIT, breaking atomicity)

## Audio Bridge Diagnostics

`BridgeStats` emits periodic `"bridge stats"` lines to `frizzle-phone.log` every ~5s during active calls. Grep for `bridge stats` or `bridge d2p` / `bridge p2d` to find them.

| Symptom in logs | Likely cause |
|---|---|
| `d2p_dropped > 0` | RTP send loop falling behind |
| `rtp_silence_sent` high, `d2p_frames_mixed` low | Normal — no one speaking on Discord |
| `rtp_silence_sent` high, `d2p_frames_mixed` also high | Pipeline loss — frames consumed but not sent |
| `rtp_max_sleep_overshoot > 5ms` | Event loop congestion |
| `p2d_queue_overflow > 0` | Discord `read()` not keeping up |
| `p2d_silence_reads` high, `p2d_frames_in` normal | Phone audio arriving in bursts (jitter) |
| `p2d_silence_reads` high, `p2d_frames_in` low | Phone not sending RTP |
