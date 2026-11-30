---
name: modal
description: Offload heavy builds, test suites, GPU workloads, HTTPS dev previews, and parallel autonomous subagents to on-demand Modal cloud sandboxes via /modal commands, @local/@modal routing, .pi/modal.json, and modal-worker.
---

# pi-modal-sandbox

Use `pi-modal-sandbox` to run compute-heavy commands, GPU jobs, exposed dev servers, or parallel isolated tasks on Modal serverless sandboxes without giving up local Pi extensions.

## Choosing a mode

| Mode | Command | Behavior | When to use |
| --- | --- | --- | --- |
| `off` | `/modal off [pull\|discard]` | 100% local execution; no bridge spawned | Light edits, local-only scripts, zero cloud spend |
| `bash` | `/modal bash` | File tools (`read`/`write`/`edit`/`ls`/`find`/`grep`) and local extensions stay on host; `bash` and `!` sync deltas to `/workspace`, run in Modal, and sync diffs back | Default cloud mode for builds, tests, lint, and GPU jobs |
| `full` | `/modal full` | All 7 built-in tools and `!` run inside Modal `/workspace`; host-FS-only tools (`ffgrep`, `fffind`, `lens_*`, `ast_grep_*`, `lsp_navigation`) are hidden until leaving `full` mode | Large remote-generated trees or when reading/editing files directly in the guest is faster than syncing |

Start a session already attached to Modal with `pi --modal bash` or `pi --modal full`. Use `/modal off pull` to fetch final guest diffs before switching off, or `/modal off discard` to drop unsynced guest changes.

## Per-command routing (`@local` / `@modal`)

Prefix any `bash` or `!` command to override automatic routing for that single command:

- `@local <cmd>` (or `#local <cmd>`): force execution on the local host.
- `@modal <cmd>` (or `#modal <cmd>`): force execution inside the Modal sandbox.

In `bash` and `full` modes, credentialed or host-bound commands (`git push`, `git pull`, `git fetch`, `git remote`, `gh `, `ssh `, `scp `, `rsync `, `sudo `, `systemctl `, `journalctl `, `docker `, `podman `, `xdg-open `, `agent-browser`, `modal `) route locally by default. Leading `KEY=val` assignments are stripped before prefix matching. Run `/modal rules` to inspect the active prefix and regex list.

## Live scaling, GPUs, tunnels, volumes, and diagnostics

Changing container hardware, ports, or volumes on a running sandbox performs an automatic filesystem snapshot hot-swap (~5s): `/workspace` and `/root` persist, while background processes stop and must be restarted.

- `/modal scale <cpu> [memoryMb]` — resize vCPUs and RAM (e.g. `/modal scale 8 16384`).
- `/modal gpu <type|off>` — attach or remove GPUs (`T4`, `L4`, `A10G`, `L40S`, `A100-40GB`, `A100-80GB`, `H100`, `H200`, `B200`, multi-GPU like `H100:2`, or `off`).
- `/modal tunnel [list | add <port> | rm <port>]` — expose a sandbox TCP port over Modal encrypted HTTPS (`https://*.modal.host`). Bind the in-sandbox server to `0.0.0.0:<port>`.
- `/modal volume [list | add <name>:<mountPath> | rm <mountPath>]` — mount persistent Modal Volumes for caches such as `/cache/pip`, `/cache/cargo`, or `/cache/npm`. `/` and `/workspace` are blocked.
- `/modal push` / `/modal pull` — manually push host deltas or pull guest diffs.
- `/modal hibernate` — snapshot the filesystem and terminate the container (`$0` idle; auto-triggers after `idleTimeoutSec`, default `600`).
- `/modal stop` — terminate the container and clear the active snapshot.
- `/modal status` / `/modal widget [on|off]` — inspect state, tunnels, active uptime, and estimated USD spend, or toggle the 2-line TUI widget.
- `/modal doctor` — verify Python interpreter, Modal SDK, Modal auth, cloud LLM provider reachability, config merge warnings, and `modal-worker` registration.

## Project configuration (`.pi/modal.json`)

Define reproducible per-repo sandbox specs, custom container layers, ports, volumes, and routing rules in `<project>/.pi/modal.json` (schema at `./schema/modal.schema.json`):

```json
{
  "$schema": "https://raw.githubusercontent.com/OnlyOneArthur/pi-modal-sandbox/main/schema/modal.schema.json",
  "cpu": 8,
  "memoryMb": 16384,
  "gpu": null,
  "ports": [3000],
  "volumes": {
    "/cache/pip": "project-pip-cache"
  },
  "image": {
    "apt": ["ripgrep", "build-essential"],
    "pip": ["pytest", "ruff"],
    "npm": [],
    "commands": [],
    "env": {
      "PIP_CACHE_DIR": "/cache/pip"
    }
  }
}
```

Security trust boundary: `syncDotEnv` and `allowHomeDirSync` are ignored and stripped from `.pi/modal.json`. They are honored only in personal `~/.pi/agent/modal-backend.json`.

## Parallel cloud subagents (`modal-worker`)

Use `modal-worker` via `pi-subagents` instead of `/modal bash` when work divides into independent parallel tasks (separate modules, parallel test matrices, isolated refactors, or long autonomous runs):

- Each `modal-worker` boots its own isolated Modal sandbox inheriting `<project>/.pi/modal.json` (`cpu`, `memoryMb`, `gpu`, `image`, `volumes`, `workerModel`).
- The worker runs headless Pi inside Modal using a cloud-reachable LLM provider (filtering out loopback/local URLs) and pulls changes back to the workspace when complete.
- Never dispatch multiple `modal-worker` instances against the same overlapping files without separating scopes.
