# Changelog

All notable changes to `pi-modal-sandbox` are documented in this file.

## [0.1.0] - 2026-11-30

### Added

- Modular TypeScript Pi extension (`src/`) and shared Python engine (`python/pi_modal_core.py`, `python/bridge.py`, `python/worker.py`) with portable POSIX wrappers (`bin/pi-modal-bridge`, `bin/pi-modal-worker`) for Linux and macOS.
- Three execution modes (`off`, `bash`, `full`) selectable via `/modal` or `--modal`, with `@local`/`@modal` per-command overrides, configurable `localCommandPrefixes`/`localCommandRegexes`, out-of-tree delta sync, and `$0` idle filesystem snapshot hibernation.
- Mid-session `/modal scale`, `/modal gpu`, `/modal tunnel` (`*.modal.host` encrypted HTTPS), and `/modal volume` hot-swapping via Modal `snapshot_filesystem()`.
- Per-project `.pi/modal.json` support with Draft 2020-12 JSON Schema (`schema/modal.schema.json`), deterministic custom container images (`apt`, `pip`, `npm`, `commands`, `env`), and project trust-boundary stripping for `syncDotEnv` and `allowHomeDirSync`.
- Live 2-line TUI status widget, active-only compute uptime and approximate USD session cost estimator, and `/modal doctor` diagnostics.
- Bundled `modal` agent skill (`skills/modal/SKILL.md`), collision-safe `modal-worker` runtime subagent registration, generic multi-user cloud LLM provider discovery, and deterministic `PI_MODAL_BACKEND=local-exec` offline test backend.
