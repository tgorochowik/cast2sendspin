# Repository guidance

## Commands and verification

- Run commands from the repository root: configuration, assets, and subprocess paths are CWD-relative. Python subprocesses explicitly use `.venv/bin/python`; activating another virtualenv is insufficient.
- Local setup requires Node.js 22+, Python 3.14+, and FFmpeg: `npm ci --ignore-scripts`, `python3 -m venv .venv`, then `.venv/bin/pip install -r requirements.txt`.
- Run both test suites (as CI does):
  - `npm test`
  - `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests`
- Focused tests:
  - `node --test tests/bridge-player.test.mjs`
  - `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p 'test_routing.py'`
- Tests are offline; do not start the app or supply real credentials to run them. There are no configured lint, formatter, typecheck, or frontend-build tasks.
- Container verification: `docker build --target test .`. The default/final image build does **not** run tests.

## Runtime wiring

- `npm start` runs `src/manager.mjs`: loopback management UI/API, MA inventory discovery, receiver registry, and child supervision. It spawns one `src/bridge.mjs` per enabled receiver; each bridge spawns `src/worker.py`.
- The Python worker resolves media through a persistent Node subprocess (`src/sender_resolver.py` → `src/youtube-resolver.mjs --serve`), decodes with FFmpeg, and sends PCM through `src/source_client.py`. MA output ownership lives in `src/routing.py`.
- Bridge↔worker and worker↔resolver stdin/stdout are JSON-line protocols; arbitrary stdout diagnostics break RPC. Use the existing structured events and sanitized logging.
- `src/web/` is served directly by the manager, without bundling.
- The persistent resolver reuses initialization, not sender credentials. Current-track encoded buffering starts playback after the first chunk, prioritizes seek misses, and falls back to direct streaming for unknown-size, oversized, or unsupported range responses.
- Root `config.json` seeds operator defaults; `.state/receivers.json` stores UI-managed routing and playback preferences, which override those defaults. Docker mounts root config read-only. Seek policy and next-track preparation settings use live manager→bridge→worker IPC; exclude only these playback preferences from restart fingerprints. Generated per-route configs are startup snapshots passed via `BRIDGE_CONFIG`/`BRIDGE_STATE_DIR`.
- Preserve `.state/`: it includes receiver identities, Sendspin keys, pairing, and server pins. Current-track encoded audio is session-local RAM only (32 MiB limit); it is not next-track prefetch and must never share sender-authorized data between tracks/sessions.

## Playback invariants

- YouTube is the queue authority; track completion advances the receiver queue, not MA's queue. Track replacement may arrive as Stop-before-Play and must not release/reclaim the MA source or cycle power.
- Automatic/per-speaker routing supports individual non-Chromecast outputs only; validation also checks protocol provenance and group members. Groups are usable through manual/single-source routing, which must never select, stop, power, or change volume on MA output players.
- Per-speaker pause uses MA Stop to interrupt buffered output while retaining the cast session. Seeking optionally stops output (`stop_receiver_on_seek`, UI override); continuous seeking cannot flush audio already queued downstream. Distinguish intentional source-stop callbacks from external takeover; never reclaim or power down another owner's playback.
- Resolver initialization is reusable, sender authorization is not: serialize credential-bearing requests, clear sender context after each request, and kill/reap the resolver on cancellation or RPC timeout. Missing sender authorization fails closed unless `allow_anonymous_fallback` is explicitly `true`.
- FFmpeg shutdown must cancel any pending frame-read task, drain stdout and serialize reads with the capture loop; waiting without draining can deadlock on a full PCM pipe.
- Current-track fetching is separate from next-track preparation in `src/gapless.py`. Preserve receiver-authorized selection, exact sender-token and queue-occurrence matching, bounded session-local buffers, partial-frame continuity, and background validation of params-only differences. `docs/seek-buffer-evaluation.md` records why first-PCM timings must not be mistaken for audible seek latency.

## Next-track preparation

- `gapless_next_track` defaults to false; `gapless_buffer_seconds` is an integer from 1–60, default 60. UI preferences override config defaults and apply live. Disabling or resizing must preserve an adopted decoder and any pending validation.
- Prepare one next item during the current track's final 90 seconds, using a separate persistent sender resolver and held FFmpeg decoder. The PCM prefix is bounded at 11,520,000 bytes (60 seconds); preparations expire after 120 seconds. This is separate from the current-track 32 MiB encoded cache.
- Only automatic, position-zero transitions qualify. Require matching video, queue occurrence, sender token, freshness, and decoder health. Queue edits, seeks, replacement, genuine Stop, disconnect, and takeover invalidate obsolete preparation. Never delay foreground playback waiting for incomplete preparation.
- `Playlist.next()` commits selection before awaiting the next queue refresh; do not await that refresh at the audio boundary. The worker asks the receiver to select, bounds the handoff at 250 ms, and joins the old partial PCM frame to the next prefix. Continue the same decoder after the prefix; do not reopen or seek at that boundary.
- Params-only differences permit provisional playback only with private representation evidence. Resolve the actual selection in the background and compare metadata plus a bounded encoded-prefix hash; failure or mismatch stops playback. This is not proof of whole-file equality, and some prepared audio may already have played. Pause/seek must not cancel required validation of the same selection.
- `LOOKAHEAD_READY`, `LOOKAHEAD_HIT`, `LOOKAHEAD_VALIDATED`, and `LOOKAHEAD_BOUNDARY` distinguish preparation, adoption, validation, and source handoff. Source timings are not speaker-audible gap measurements; codec padding and downstream buffering remain separate.

## Security and deployment gotchas

- Never expose `.ma_token`, sender tokens/context, signed media URLs, pairing secrets, or raw upstream exceptions in logs. Tests mock token reads; do not inspect the real token. `MA_TOKEN_FILE` overrides the native `.ma_token` path.
- Management is intended for trusted local networks. Allow unauthenticated LAN access and keep setup straightforward.
- Compose uses Linux host networking for SSDP/DIAL; do not add port mappings. Stop a native instance before launching the container. `.env` supplies Compose interpolation, not application configuration.
- `.dockerignore` is deny-all with explicit allowlisting: new source file types or Docker `COPY` inputs may require allowlist changes. `tests/test_release.py` checks build inputs, private-path exclusion, entrypoint paths, and manifest/lockfile agreement.
- `.github/` workflows test and publish amd64/arm64 GHCR images on `main` and `v*` tags. Public pulls require a public GHCR package. Forks can override the Compose image through `IMAGE` in `.env`.
- For a local image: `docker build -t cast2sendspin:local .`, then `IMAGE=cast2sendspin:local docker compose up -d`. This final-image build does not replace the separate test target.
