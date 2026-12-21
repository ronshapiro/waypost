# waypost (Python Package)

Core runtime and built-in actions for **Waypost**, built on [neonize](https://github.com/krypton-byte/neonize). See the [root README](../README.md) for product overview, configuration, and plugin authoring docs, and [`docs/neonize-notes.md`](docs/neonize-notes.md) for low-level neonize findings.

## Package Layout

- `src/waypost/` — Core daemon, router, batcher, scheduler, storage, outbox, IPC server, and the strictly typed public plugin API (`waypost.api`).
- `src/waypost/actions/` — Built-in actions (`email`, `group_echo`). Each action subpackage is self-contained and imports only `waypost.api`.
- External plugins register via the `waypost.actions` Python entry-point group.

## Setup & Checks

System dependency: `libmagic` (`brew install libmagic`, or `apt-get install libmagic1`).

```bash
cd python
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
uv run pyright
```

Code style uses 2-space indentation (enforced by `ruff format`), and `src/waypost/api.py` is type-checked in Pyright `strict` mode.

## Commands

Run from `python/` (commands accept `--config`, defaulting to `config.yaml`):

| Command | What it does |
| :--- | :--- |
| `waypost run` | Run the persistent daemon (IPC socket, Home Assistant listener, scheduler, commit check). |
| `waypost pair --account <name>` | Link an account as a new device (scan the QR code). |
| `waypost findgroup [--account X] [--refresh]` | List groups and JIDs via the running daemon if active. |
| `waypost findgroup --reconnect` / `--pause 1m` | Control the running daemon's accounts. |
| `waypost group {create,configure,info,invite-link,join,leave}` | Create, inspect, and configure groups via live IPC. |
| `waypost inspect [--account X]` | Print a card per incoming message (while the daemon is stopped). |
| `waypost sync-plugins` | Install or upgrade external plugins declared in `config.yaml`. |
| `waypost run-jobs <action_name>` | Trigger scheduled jobs for an action type once and exit. |
| `waypost check-commit` | Exit 1 unless the checkout is clean and on the latest remote `main`. |

## Running as a Service

Run `waypost run --config /path/to/config.yaml` under your preferred process supervisor (`launchd` on macOS or `systemd` on Linux). Relative paths in `config.yaml` (such as `./python/state/...`) resolve against the process working directory.
