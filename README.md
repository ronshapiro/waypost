<p align="center">
  <img src="assets/logo.png" alt="Waypost" width="380" />
</p>

<p align="center">
  <strong>Local-first WhatsApp automation daemon with declarative YAML routing and a minimal, typed Python plugin API.</strong>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#writing-a-plugin">Write a Plugin</a> ·
  <a href="#built-in-actions">Built-in Actions</a> ·
  <a href="#home-assistant">Home Assistant</a> ·
  <a href="#cli-reference">CLI Reference</a>
</p>

---

Waypost turns WhatsApp groups into reliable, composable triggers for the rest of your stack. It runs locally as a persistent linked-device daemon (no WhatsApp Business API required), buffers message bursts, handles media cleanly, and dispatches events to built-in actions or external Python plugins.

## Why Waypost?

- **Minimal, strictly typed plugin boundary** — Every action imports only [`waypost.api`](python/src/waypost/api.py). Messages, reactions, media, scheduling, SQLite storage, message history, alerting, and outbound sending are all injected through `ActionContext`.
- **Declarative YAML routing** — Map WhatsApp groups and accounts to composable actions in `config.yaml`, and install external plugins from Git or local paths via Python entry points (`waypost.actions`).
- **Burst batching & lazy media** — Coalesce rapid message and photo bursts before running an action. `wants_message()` runs *before* downloading attachments, media is fetched once per message, and temporary files are cleaned up automatically.
- **Built to stay running** — Supports multiple WhatsApp accounts in one process, persistent SQLite outbox replay across restarts, graceful shutdown draining, daily schedules, batched error/reconnection alerts, and a local Unix-socket IPC for live CLI control without disconnecting your session.
- **First-class integrations** — Ships with threaded email forwarding, bidirectional group echoing, Home Assistant WebSocket & REST integration, and optional Google Workspace (`gog`) and AI agent (`agy`) runners.

## Architecture

```mermaid
flowchart LR
  WA["WhatsApp Accounts<br/>(Linked Devices via neonize)"] --> Core

  subgraph Core["Waypost Daemon"]
    Router["Router &amp; Burst Batcher"]
    Media["Lazy Media Downloader"]
    Store["SQLite Store &amp; Outbox"]
    Sched["Daily Scheduler"]
    IPC["Unix Socket IPC"]
  end

  Core --> Builtin["Built-in Actions<br/>(email, group_echo)"]
  Core --> Plugins["External Plugins<br/>(waypost.actions)"]
  HA["Home Assistant<br/>(WebSocket / REST)"] <--> Core
  CLI["waypost CLI<br/>(findgroup, group, inspect)"] <--> IPC
```

---

## Quick Start

### 1. Prerequisites

- Python **3.12** and [`uv`](https://docs.astral.sh/uv/)
- `libmagic` (`brew install libmagic` on macOS, or `apt-get install libmagic1` on Debian/Ubuntu)

### 2. Install

```bash
git clone https://github.com/ronshapiro/waypost.git
cd waypost/python
uv sync
```

### 3. Configure

Copy [`config.example.yaml`](config.example.yaml) to `config.yaml` and add your accounts and routing rules:

```yaml
device_name: "waypost"

db_path: "./python/state/whatsapp.db"
app_db_path: "./python/state/app.db"
socket_path: "/tmp/waypost.sock"

# Optional secondary accounts
accounts:
  - name: "secondary"
    db_path: "./python/state/whatsapp_secondary.db"

# Global burst buffering and alerting
buffer_window: 60s
alert_group_jid: "120363000000000001@g.us"
alert_buffer_window: 2m

# Optional external action plugins (installed via `waypost sync-plugins`)
plugins:
  - source: "git+https://github.com/example/waypost-my-plugin.git"
    actions:
      - my_plugin

# Map WhatsApp groups to actions
rules:
  - group_jid: "120363000000000002@g.us"
    actions:
      - email:
          target: "you@example.com"
```

### 4. Pair, Discover Groups, and Run

Link your WhatsApp account by scanning a terminal QR code:

```bash
uv run --project python waypost pair --account primary
```

In WhatsApp on your phone, open **Settings → Linked Devices → Link a Device** and scan the QR code. Session credentials are stored locally in `db_path`, so you only need to pair once.

Find the JIDs of your joined groups:

```bash
uv run --project python waypost findgroup --refresh
```

Start the persistent daemon:

```bash
uv run --project python waypost run --config config.yaml
```

> [!TIP]
> Run `waypost run --config /path/to/config.yaml` under `launchd` (macOS) or `systemd` (Linux) for automatic startup and supervision.

---

## Writing a Plugin

Waypost is designed so custom automations can live in their own repositories with zero coupling to core internals. Subclass `Action` from `waypost.api`, define a Pydantic `ActionConfig`, and register the class under the `waypost.actions` entry-point group.

```python
from typing import ClassVar
from waypost.api import (
  Action,
  ActionConfig,
  ActionContext,
  AppConfigView,
  Batching,
  IncomingMessage,
  MessagePreview,
)


class KeywordAlertConfig(ActionConfig):
  keyword: str
  notify_jid: str


class KeywordAlertAction(Action):
  type_name: ClassVar[str] = "keyword_alert"
  Config: ClassVar[type[ActionConfig]] = KeywordAlertConfig
  batching: ClassVar[Batching] = Batching.BUFFERED

  config: KeywordAlertConfig

  def validate(self, app: AppConfigView) -> list[str]:
    if not self.config.keyword.strip():
      return ["'keyword' must not be empty"]
    return []

  def wants_message(self, message: MessagePreview) -> bool:
    return self.config.keyword.lower() in message.text.lower()

  async def handle(self, ctx: ActionContext, messages: list[IncomingMessage]) -> None:
    lines = [f"{message.sender_display()}: {message.text}" for message in messages]
    summary = f"Matched {len(messages)} message(s):\n" + "\n".join(lines)
    await ctx.whatsapp.send_text(None, self.config.notify_jid, summary)
```

Expose the action in your plugin's `pyproject.toml`:

```toml
[project.entry-points."waypost.actions"]
keyword_alert = "my_plugin:KeywordAlertAction"
```

Then declare the plugin in `config.yaml` and sync it (or let `waypost run` auto-sync on startup):

```yaml
plugins:
  - source: "../my-plugin" # local path, PyPI package, or git+https://...
    actions:
      - keyword_alert
```

```bash
uv run --project python --no-sync waypost sync-plugins --config config.yaml
```

Actions can also opt into:
- **Media downloads** (`needs_media(media_type)`) — Waypost downloads once and gives each action its own auto-cleaned temp file.
- **Reactions** (`handle_reaction(ctx, reaction)`) — React to emoji reactions in monitored groups.
- **Read receipts** (`mark_as_read: true/false` globally or per action, plus `ctx.whatsapp.mark_read()`, `ctx.whatsapp.mark_chat_read()`, and `mark_messages_read()`) — Automatically mark messages claimed by an action as read (with per-action overrides of the global default), or mark specific messages and entire chats/threads as read from code.
- **Daily schedules** (`schedules()`) — Return `DailySchedule` jobs executed by the built-in scheduler and triggerable manually with `waypost run-jobs <type_name>`.
- **SQLite persistence** (`ctx.storage`), **group history** (`ctx.messages`), **cache pruning** (`trim_cache()`), and **custom developer subcommands** (`commands()` via `waypost action-command`).

---

## Built-in Actions

### `email` — Threaded Email Forwarding

Forwards WhatsApp group messages to email via [`gog`](https://github.com/openclaw/gogcli):

- **Burst bundling (`buffer_window`)** — Consecutive messages and photo bursts are combined into a single HTML email.
- **Thread continuity (`idle_window`)** — Follow-up messages in an active conversation reply to the existing Gmail thread automatically.
- **Rich media** — Images render inline; documents, audio, voice notes, and videos are attached.
- **Optional AI subjects (`agy_subject: true`)** — Uses `agy` to generate concise, relevant email subjects.

### `group_echo` — Bidirectional Group Relay

Selectively mirrors text and media from specific senders between two WhatsApp groups:

- Supports independent `source_to_target` and `target_to_source` sender allowlists.
- Formats customizable sender prefixes (`{name}`, `{phone}`, `{number}`, `{jid}`, `{display}`).
- Built-in echo fingerprinting prevents infinite relay loops.

---

## Home Assistant

Waypost connects outbound to Home Assistant over WebSocket (`/api/websocket`, with automatic reconnect backoff) and listens for custom events (default: `whatsapp_send`) so automations can send WhatsApp messages directly:

```yaml
# Home Assistant automation action
- event: whatsapp_send
  event_data:
    kind: front_door
    message: "Front door left open"
```

```yaml
# Waypost config.yaml
home_assistant:
  url: "https://homeassistant.example.com"
  backup:
    account: secondary
    jid: "120363000000000099@g.us"
  kinds:
    front_door:
      account: secondary
      jid: "120363000000000011@g.us"
```

Provide a Home Assistant long-lived access token via `$HA_TOKEN` or macOS Keychain (`security find-generic-password -a ha_api -s home-assistant-token -w`). When `home_assistant:` is configured, plugins also get typed REST access via `ctx.home_assistant.get_state()` and `ctx.home_assistant.call_service()`.

---

## CLI Reference

All commands accept `--config <path>` (default: `config.yaml`).

| Command | Description |
| :--- | :--- |
| `waypost run` | Run the persistent daemon (routing, scheduler, IPC socket, Home Assistant listener). |
| `waypost pair --account <name>` | Link a WhatsApp account as a new device by scanning a terminal QR code. |
| `waypost findgroup [--account X] [--refresh]` | List joined groups and JIDs via the running daemon's IPC (or local cache when stopped). |
| `waypost findgroup --reconnect` / `--pause 1m` | Control an active account's connection on the running daemon. |
| `waypost group {create,configure,info,invite-link,join,leave}` | Create, inspect, and manage WhatsApp groups over live IPC. |
| `waypost inspect [--account X]` | Print live message cards to the terminal (while the daemon is stopped). |
| `waypost sync-plugins` | Install or upgrade external plugins declared under `plugins:` in `config.yaml`. |
| `waypost run-jobs <action_name>` | Trigger all scheduled jobs for an action type once and exit. |
| `waypost action-command <action_name> <cmd>` | Run a plugin's offline developer command. |
| `waypost check-commit` | Verify the local checkout is clean and matches the latest remote commit. |

---

## Optional Integrations

### Google Workspace (`gog`)

Email forwarding and any Google Docs/Sheets/Calendar plugins use [`gog`](https://github.com/openclaw/gogcli). Authorize only the scopes you need:

```bash
# Email forwarding only
gog auth add <email> --services gmail --force-consent

# Gmail + Calendar (for calendar-enabled plugins)
gog auth add <email> --services gmail,calendar --force-consent
```

> [!TIP]
> Tokens are stored in your OS keyring. Publishing your Google Cloud OAuth app to **In production** prevents refresh tokens from expiring after 7 days.

---

## Development & Verification

```bash
cd python
uv run pytest
uv run ruff check
uv run ruff format --check
uv run pyright
```

Waypost enforces its modular boundaries in CI via [`tests/test_import_boundaries.py`](python/tests/test_import_boundaries.py):
- Core modules cannot import built-in actions (except `waypost.app.build_registry`).
- Built-in actions under `waypost.actions` may only import `waypost.api` from the core and cannot import each other.
- `neonize` and `subprocess` stay isolated inside `waypost.whatsapp` and `waypost.services`.
- `waypost.api` is checked under Pyright `strict` mode.
