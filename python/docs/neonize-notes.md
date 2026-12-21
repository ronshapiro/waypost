# neonize notes (P0 spike)

Findings from the P0 spike for [`docs/python-rewrite-plan.md`](../../docs/python-rewrite-plan.md) §7.
Verified against the **installed** package, not the README. Sources:

- `python/spikes/neonize_probe.py`: offline checks, plus `--live-qr`, a dry run of two unpaired
  clients up to "QR generated". It never pairs.
- Reading the installed `neonize/aioze/*.py`, the matching Go bridge source (`goneonize/main.go`
  at tag `0.10.0`) and the whatsmeow version it vendors.

## Versions and install

| Item | Value |
|---|---|
| neonize | **0.10.0** (pin exactly) |
| Wheel | `neonize-0.10.0-py310-none-macosx_12_0_arm64.whl`, bundles `neonize-darwin-arm64.dylib`. No Go toolchain needed |
| Python | 3.12.7 (Homebrew); the wheel is `py310`+, so 3.12 is fine |
| Bundled whatsmeow | `v0.0.0-20260921121126-35ae40906e74` (Go service: `…20260806224404-e277b766ab33`, about 6 weeks older) |
| protobuf | 7.36.2 |
| **System dependency** | `libmagic` (`brew install libmagic`). `import neonize` fails with `ImportError: failed to find libmagic` without it. `scripts/py/install-service.sh` (P9) and the CI job (P1) must install it |
| Optional | `ffmpeg`/`ffprobe`. `connect()` calls `check_ffmpeg_available()`, which only **logs a warning** if they are missing. Only neonize's own media-*sending* helpers need them; we only send text |
| Tooling | `uv` 0.13.5 (Homebrew). The probe is a PEP 723 script, so it needs no `pyproject.toml` before P1 |

## Answers to the §7 "verify" items

### Session DB path (`NewAClient(name, ...)`)

- `name` **is the sqlite path**. Go opens `sqlstore.New("sqlite3", "file:<name>?_foreign_keys=on")`;
  a `postgres…` prefix switches to Postgres. There is no `database=` kwarg (the README is stale).
- `uuid` is only the in-process session key (it defaults to `name`). Give each account a distinct,
  stable `uuid` (we use the account name).
- Device selection: `jid=` → `GetDevice(jid)`; `new_device=True` → a blank device; otherwise
  `GetFirstDevice`. We use one DB file per account, so the default (`GetFirstDevice`) is right.
- Neonize may also write `<name>.spr.json` next to the DB (a retry store for some sends). It is only
  written when needed. It lands in `python/state/` too, under the `.gitignore` entry P2 adds.
- Construct as `NewAClient("python/state/whatsapp.db", uuid="primary", props=...)`.

### Two clients, different DBs, one process

**Works** (live): two `NewAClient`s with separate files in one process connected at the same time,
each produced its own QR, each DB got the 17 whatsmeow tables, and both stopped cleanly with
`await client.stop()`. Shared process-global state to be aware of:

- `neonize.aioze.events.event_global_loop` is set **once** (by the first `connect()`) and never
  replaced. Every client's events go to that loop. This fits our single-loop design (§3.2). But
  tests must never call a real `connect()` under per-test event loops; use `FakeNeonizeClient`.
- whatsmeow's `store.DeviceProps` is a Go global: each `connect()` `proto.Merge`s its props into it.
  All our clients must pass the **same** `DeviceProps`.

### QR callback and `PairStatusEv`

- `client.qr(async_callback)` is a **plain setter**, not a decorator, and must be called before
  `connect()`. The callback is `async def (client, qr_data: bytes)`. The default prints with
  `segno.make_qr(data).terminal(compact=True)` (half-block style). Writing the PNG is
  `segno.make_qr(data).save(path, scale=8)`, and the callback fires again on each QR rotation.
- **Events are not delivered while unpaired.** Go sits in the QR loop and starts draining the
  event channel (buffer 100) only after the QR channel closes. So `PairStatusEv` (fields `ID`,
  `BusinessName`, `Platform`, `Status`, `Error`) and `ConnectedEv` arrive **after** the scan succeeds.
- QR **timeout** (all codes expire) is reported only through `__onLoginStatus`, which is a no-op.
  Then `connect_task` simply finishes without error and `await client.is_logged_in` is `False`.
  `waypost pair` must therefore wait on "PairStatusEv success + ConnectedEv" **or**
  "`connect_task` done", and treat the latter as a timeout. That gives the "do not loop forever"
  behavior from §6.1 for free.

### Event handler registration and dispatch

- `client.event(MessageEv)(handler)` (or `@client.event(MessageEv)`), with one handler per event
  type per client. Handlers must be registered **before `connect()`**: the subscription list is
  serialized into the connect call, so later registrations never fire.
- Dispatch is `asyncio.run_coroutine_threadsafe(handler(client, event), loop)`, and the returned
  future is **never inspected**. **An exception raised in a handler is silently lost.** The core's
  neonize adapter must wrap every handler in `try/except Exception: log.exception(...)`.
- Event code 0 (the "me" `Device`) is consumed internally into `client.me`, and code 3 sets
  `client.connected = True`.

### `MessageEv` field names (`neonize.proto.Neonize_pb2.Message`)

| Path | Notes |
|---|---|
| `.Info.MessageSource.Chat` / `.Sender` / `.IsGroup` / `.IsFromMe` | JIDs are `Neonize_pb2.JID` (`User`, `Server`, `Device`, `RawAgent`, `Integrator`, `IsEmpty`) |
| `.Info.MessageSource.SenderAlt` | Alternate JID (PN when the sender is a LID, and vice versa). Use it as the first LID→PN source, then fall back to `get_pn_from_lid` |
| `.Info.ID`, `.Info.Pushname` | |
| `.Info.Timestamp` | **Unix milliseconds** (int64). Note: `GroupInfoEvent.Timestamp` is in seconds |
| `.Message` | waE2E `Message` (`neonize.proto.waE2E.WAWebProtobufsE2E_pb2`), lowerCamel fields (`ephemeralMessage`, `imageMessage`, …) |
| `.IsEphemeral`, `.IsViewOnce`, `.IsViewOnceV2`, `.IsDocumentWithCaption`, `.IsEdit` | Same flags as whatsmeow's `events.Message` |

### Lifecycle events

All of these exist in `neonize.aioze.events`: `ConnectedEv`, `DisconnectedEv`,
`LoggedOutEv` (`OnConnect`, `Reason`), `StreamReplacedEv` (empty), `HistorySyncEv`,
`KeepAliveTimeoutEv`, `KeepAliveRestoredEv`, `ConnectFailureEv`, `TemporaryBanEv`,
`StreamErrorEv`, `ClientOutdatedEv`, `GroupInfoEv`, `JoinedGroupEv`, `PairStatusEv`.

### Connect / disconnect / connected state

- `await client.connect()` returns quickly. It creates `client.connect_task`, which runs the
  **blocking** Go `Neonize()` call in a worker thread for the client's whole life. `await
  client.idle()` awaits that task. `await client.stop()` cancels the Go context so the task ends.
  `await client.disconnect()` calls whatsmeow `Disconnect()`.
- **`client.is_connected` and `client.is_logged_in` are properties that return awaitables**
  (every Go call goes through `asyncio.to_thread`). `if client.is_connected:` is **always
  true**. Always write `await client.is_connected`. Wrap this in `account.py` and never expose
  it raw.
- Do not read `is_connected` before `connect()` has registered the client on the Go side: Go then
  calls `IsConnected()` on a nil client, a nil-pointer panic that kills the process.
- No `WaitForConnection`: implement it with an `asyncio.Event` set by `ConnectedEv`, as planned.

### Auto-reconnect

**whatsmeow's `EnableAutoReconnect` stays on** (`NewClient` defaults it to `true` and neonize
never changes it or exposes it). The Go service doesn't change it either, so whatsmeow already
reconnects internally on both sides. `account.py` keeps the Go *policy* layer (the
`ensure_connected` immediate reconnect, `StreamReplaced` flap backoff, the trouble timer and
alert, pause/unpause) and calls `await client.connect()` only after neonize's own task has
ended. Pause = `disconnect()`; unpause = `connect()` again.

### Device display name

- `NewAClient(..., props=DeviceProps(os="waypost", platformType=DeviceProps.DESKTOP))`
  (`neonize.proto.waCompanionReg.WAWebProtobufsCompanionReg_pb2.DeviceProps`). If `props` is
  omitted, neonize sends `os="Neonize", platformType=SAFARI`.
- `DeviceProps` is sent **only in the registration (pairing) payload**. Changing it after
  pairing does nothing; re-pair to rename.
- The Go service never sets it, so its device shows whatsmeow's default `"whatsmeow"`. The
  Python device will be distinguishable.

### Sending text

`await client.send_message(jid, "text")` does **not** send `conversation` like Go does. It
checks `partial_msg.previewType is None`, but an unset proto3 enum reads as `0`, so a plain
string is **always sent as `extendedTextMessage`**. It also parses `@<digits>` in the text into
mentions. For byte-level parity with Go, send
`await client.send_message(jid, Message(conversation=text))`. `send_message` raises
`SendMessageError` on failure and accepts a `JID` or a `"user@server"` string.

### `download_any` on nested media

whatsmeow `DownloadAny` checks only the **top-level** `imageMessage`, `videoMessage`,
`audioMessage`, `documentMessage` and `stickerMessage` fields. The media sub-message that
`message.Unwrap` finds (inside `ephemeralMessage`, `viewOnceMessage*`,
`documentWithCaptionMessage`, …) must be re-wrapped:
`await client.download_any(Message(imageMessage=inner))`. That matches Go's
`client.Download(ctx, inner)`. It returns `bytes` or raises `DownloadError`. With a second
argument, `download_any(msg, path)` writes straight to a file. Alternative:
`download_media_with_path(direct_path, enc_file_hash, file_hash, media_key, file_length,
media_type, mms_type)`.

### Groups and sub-groups

`await client.get_joined_groups()` → `GroupInfo` list (`JID`, `GroupName.Name`, `GroupParent`,
`GroupLinkedParent`, `GroupIsDefaultSub`, …). `await client.get_group_info(jid)`.
**`await client.get_sub_groups(community_jid)` exists** and returns `GroupLinkTarget`
(`JID`, `GroupName`, `GroupIsDefaultSub`). It raises `GetSubGroupsError`. No fallback is needed.

### Contacts and LID → PN

- `await client.contact.get_contact(jid)` → `ContactInfo` (`Found`, `FirstName`, `FullName`,
  `PushName`, `BusinessName`, `RedactedPhone`); raises `ContactStoreError`.
- `await client.get_pn_from_lid(jid)` → `JID`, backed by whatsmeow `Store.LIDs.GetPNForLID`;
  raises `GetJIDFromStoreError`. `get_lid_from_pn` also exists.

### JID helpers (`neonize.utils.jid`)

`build_jid(user, server="s.whatsapp.net")`, `Jid2String(jid)` → `"user@server"`,
`JIDToNonAD(jid)` (drops device/agent), `jid_is_lid(jid)`. `JID` is `Neonize_pb2.JID`.

### Threads and the default executor

Every neonize call is `asyncio.to_thread(...)` on the **default** executor, and each connected
client keeps one of its threads busy for its whole life (the blocking `Neonize()` call). The
default executor size is `min(32, cpu_count + 4)`. To keep `ctx.run_blocking` from starving
neonize calls (or the reverse), `app.py` should give `run_blocking` its own
`ThreadPoolExecutor` rather than share the default one.

## Not verifiable in P0 (needs the owner, P10)

- That pairing the new device leaves the Go device's session alone (no `StreamReplaced` on Go).
  By design they are separate companion devices with separate keys, so no conflict is expected.
- How the phone's Linked Devices list renders `os="waypost"` + `platformType=DESKTOP`.
