---
name: findgroup
description: "Discover WhatsApp group JIDs and names from active WhatsApp sessions using waypost findgroup."
metadata:
  version: 2.0.0
---

# Find WhatsApp Group JIDs (`waypost findgroup`)

Use this skill when you need to find, verify, or list joined WhatsApp group names and their corresponding JIDs (e.g. when configuring routing rules in `config.yaml`).

---

## Important Guardrails
- **IPC to Running Service**: When Waypost is running persistently, `waypost findgroup` automatically communicates with it over a local Unix domain socket (`/tmp/waypost.sock`).
  - **No Session Conflicts**: Even when using `--refresh`, queries are fulfilled through the running service's active connection without triggering WhatsApp stream replacement conflicts.
  - **Instant Cached Lookups**: Queries without `--refresh` return instantly from cache.
- **Standalone Fallback**: If Waypost is not currently running, `waypost findgroup` reads directly from the local application cache (`python/state/app.db`), and connects directly to WhatsApp only if `--refresh` is passed or the cache is empty.
- **Account Control Operations**: Use `--reconnect` to trigger immediate WhatsApp reconnection on the running service, or `--pause <duration>` (e.g. `30s`, `1m`) to temporarily pause an account's connection for maintenance.

---

## Usage

### 1. Run findgroup (Instant Cached Lookup)
From the repository root:
```bash
uv run --project python waypost findgroup
```
Or from the `python/` directory:
```bash
cd python && uv run waypost findgroup
```

### 2. Refresh Groups from WhatsApp Server
To check for newly joined, removed, or renamed groups (executed safely via running service if active):
```bash
uv run --project python waypost findgroup --refresh
```

To specify custom database paths or socket path:
```bash
uv run --project python waypost findgroup --socket /tmp/waypost.sock --refresh
```

### 3. Query Alternate / Secondary Accounts
To discover groups joined by an alternate account configured in `config.yaml` (e.g. `secondary`):
```bash
uv run --project python waypost findgroup --account secondary --refresh
```

### 4. Reconnect or Pause Accounts on Running Service
To force a running account to reconnect immediately:
```bash
uv run --project python waypost findgroup --account secondary --reconnect
```

To temporarily pause an account connection for 30 seconds:
```bash
uv run --project python waypost findgroup --account secondary --pause 30s
```

### 5. Locate Target Group JID
The tool outputs joined groups and subgroups in the format:
```text
JID: 123456789@g.us                      | Name: "Email Me"
```

Filter for a specific group using grep or searching output:
```bash
uv run --project python waypost findgroup | grep -i "Email Me"
```

### 6. Apply to Configuration
Use the discovered JID and Name in `config.yaml`:
```yaml
rules:
  - group_jid: "<GROUP_JID>@g.us"
    group_name: "<GROUP_NAME>"
    actions:
      - email:
          target: "<TARGET_EMAIL>"
```
