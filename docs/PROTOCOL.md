# Protocol notes

How `muse-cli` talks to the muse.ai personal gateway. Derived from the web
app's own client bundle and verified live. Internal APIs are unversioned and
can change without notice; if calls start failing, re-derive from a fresh
bundle (for example a HAR capture of the web app).

## Layers

```
muse-cli
  │  HTTPS (browser TLS fingerprint via curl-impersonated requests)
  ▼
muse.ai            cookies → POST /api/auth/check → access_token
                   POST /api/hatch/token {vmAddress, vmName} → hatch token
                   GET /api/session → assigned VM id (auto-discovered)
  │  wss://hatch.metaaivm.com/v1/noise?vm_id=..&auth_token=..
  │  Noise_XX_25519_AESGCM_SHA256, empty payloads both ways
  ▼
personal VM gateway
  │  protobuf envelopes (descriptors in desc0.bin / desc1.bin)
  │  request/response + newline-JSON event subscriptions
  ▼
chat / feed / goals / ideas / sessions / ...
```

## Details

- **Gateway host:** the shared `hatch.metaaivm.com`, not the per-VM hostname.
  Plain TLS to the per-VM host is reset at the edge; a Chrome fingerprint
  (curl_cffi `impersonate="chrome"`) is required.
- **WebSocket upgrade:** the shared gateway returns HTTP 502 when a personal
  VM is asleep or restarting, even when both auth endpoints accept the login.
  Retry 502, 503 and 504 before starting Noise (sending `/api/hatch/vm/wake`
  once on the first failure), without discarding the cached login or replaying
  an application request.
- **Handshake:** standard Noise XX. This account negotiates standard mode
  (empty msg3). An attested/RV mode with SNP attestation and HMAC proofs
  exists in the client for other configurations.
- **Framing:** `NoiseTransportFrame{chunk_id(i64), chunk_index, total_chunks,
  payload}` protobuf → Noise transport encrypt → one WS binary frame each.
  A reply larger than one Noise message (65535 bytes) is split across several
  frames that share a `chunk_id` (`total_chunks > 1`, `chunk_index` 0-based).
  Only the concatenated payloads parse as a `ServiceResponse`; parsing a single
  chunk fails with `DecodeError: Wire format was corrupt`. Frames of different
  `chunk_id`s can interleave, so `Gateway._read_frame()` buffers per id.
  (`egress.approvals` returns ~123 KB and hit this.)
- **Request:** `ServiceRequest{service, payload =
  ServiceFrame{stream_id, request =
  ApplicationRequest{verb, path, headers, body, end_body}}}`. Stream ids start
  at 1. Services: daemon 0, sentinel 1, vault 2, authd 3, ssh_access 4,
  yolk 5.
- **Response:** `ServiceResponse{payload = ServiceFrame{... response =
  ApplicationResponse{status, headers, body, end_body}}}` plus `body_chunk`
  frames until `end_body`.
- **Subscriptions** (`chat.subscribe`, `chat.stream`, ...): same envelope, the
  server streams `application/x-ndjson` records in body chunks.
- **Method table:** `routes.json` (457 methods extracted from the web bundle
  by `scripts/extract_routes.py`).

## Server quirks learned from live errors

- `chat.history`: GET query params only; `transcript_mode` is rejected, omit
  it; `session_id` scopes to a side chat; `limit`, `before_seq`, and `has_more`
  paginate backward from newest to oldest. History events use
  `event_name` (`message.user` / `message.assistant`), carry the text in both
  top-level and `payload.display_text`, and are the source of truth. Assistant
  events may temporarily report `payload.display_text_ready: false` while
  product links are still being rendered even after `status` is set.
- Proactive pushes (Telegram drafts, background task updates) have a
  **self-referential `reply_to_message_id`**. A genuine assistant reply can
  leave it empty or quote a different message. That is how `send` tells a
  reply apart from background chatter.
- An assistant message with `payload.metadata.message_kind` set to
  `commentary` is what the agent says before it works ("Let me look"). The
  answer follows as a `message`, so `send` and the chats do not take
  commentary for the reply.
- An assistant message with product cards (a Marketplace search) is first
  `completed` with `display_text_ready: false` and the bare word `product`
  where each link goes. Moments later the same `seq` has the links and
  `display_text_ready: true`. `send` and the chats wait for that.
- `send` reads the newest history `seq` before it sends, then counts only
  later events as the reply. If that read fails, `send` exits without
  sending. A baseline of 0 would return an old reply as the new answer.
- Generated media arrives as a **separate** assistant event after the text
  reply, ~20 s later for an image. `send --download` therefore waits until
  the history seq has been quiet for `SETTLE` seconds before collecting files.
- Live `chat.subscribe` events use **different shapes** from `chat.history`
  and depend on request scoping:
  - **Unscoped** (`{"capabilities": ["chat_cancel", "delta_stream"]}`, no
    `session_id`): subscribes to `main` chat traffic only. Activity on side
    chats only emits a `sessions.updated` snippet.
  - **Scoped** (add `"session_id": "<sid>"`): subscribes directly to that side
    chat (`subscribed: true, is_thread: true`) and streams `agent.status`
    (`activity_code`: `"working" | "responding" | "online"`, `activity_text`),
    `task.status` (`status`: `"pending_init" | "running" | "completed"`,
    `active_subagent_count`), token-level `delta.message_start` /
    `delta.text_append` (`message_seq`, `message_id`, `seq`, `text`) /
    `delta.message_done` (`status`, `transcript.messages`),
    `approvals.snapshot` (VM-wide `pending_approvals` + `recent_approvals`),
    and `service.notice` (e.g. `code: 1012` before a restart for update).
  - Approval rows carry the real chat session ID in `scope.thread_id` and
    `scope.runtime_request_trace.thread_id` alongside tool-level
    `scope.session_scope_id`.
  - Related routes verified live:
    - `chat.stream_events`: returns one historical snapshot (e.g.
      `message.user` + `delta.presentation`) and closes immediately — not a
      live stream.
    - `activity.subscribe`: emits post-hoc `activity.updated` summaries (e.g.
      `file_updated`) after `delta.message_done`, not mid-task progress.
    - `computer.subscribe`: emits an initial `computer.updated` snapshot and
      stays silent during ordinary shell/file turns.
  - `send` still polls `chat.history` instead of opening a subscription.
    `muse-cli acp` runs an isolated `chat.subscribe` WebSocket for live status,
    token deltas, and instant approvals while keeping `chat.history` polling as
    authoritative reconciliation/fallback. The `chat.stream` response stream
    itself carries only the send echo, then ends.
- `/api/session` can return 200 `{"status":"unavailable",
  "vm_resolution_issue":{"kind":"retryable"}}` while the VM restarts. The
  client raises a clean error (not KeyError); retry, or wake a known VM id
  via `MUSE_VM_ID=<id> muse-cli wake`.
- Concurrent `_read_frame` calls from two threads split frames and corrupt
  the stateful Noise decrypt (fatal BAD_DECRYPT). `Gateway` serializes
  receives with a lock as a backstop, but callers must still keep exactly
  one frame consumer at a time (`send` makes sequential unary calls only).
- **Agent files** (`sandbox://workspace/<p>` in `payload.data.videos[]` /
  `images[]` / `fallback_text`): each entry carries `mime`, `byte_len` and
  `variants.original = https://<vm>.metaaivm.com/media/raw/workspace/<p>`.
  The bytes come from `GET /media/raw/workspace/<p>` on the VM. That route is
  not in `routes.json`; sent as a raw-path daemon request over the Noise
  tunnel it returns the file (body chunks). `Gateway.download_file()` wraps
  this. `artifacts.fetch_url` is unrelated (needs `project_dir`).
- **Presentations**: images, files and other widgets the agent shows arrive
  in history as their own `delta.presentation` events (role `assistant`,
  empty `reply_to_message_id`, no `status`) after the text reply.
  `payload.kind` is `image` (`data.images[]`), `file` (`data.file`, a single
  object), `external_link` (`data.url`), `internal_link_action_card`
  (`data.title`, `data.subtitle`, `data.data.url`), `space_build_completed`
  (`data.display_name`, `data.summary`), `browser_task` (`data.display_state`,
  `data.current_site`), `html` (`data.html`) or `voice_options`.
  `display_text` is a caption or a markdown link, `fallback_text` the
  markdown version. Names in `display_text` are wrapped in Unicode isolates
  (U+2068/U+2069). A browser task that updates is re-sent with a new `seq`
  and the same `payload.id`; when `data.activity_title_source` is `state`,
  `display_text` is only the status ("Task completed").
- **User uploads** (a photo sent from the phone app): the text is
  `[image:<mime> workspace/<p>]` and `payload.metadata.attachments[]` has
  `{path: "workspace/<p>", mime_type, filename, bytes_len, width, height}`.
  The bare path downloads like an agent file as `sandbox://workspace/<p>`.
- **Quick-reply widgets**: the text holds `[hatch_widget:<widget_id>]` (or
  `[[hatch_widget:<widget_id>]]`) and `payload.widgets[]` has
  `{widget_id, kind: "option", data: {options: [...]}, fallback_text,
  state: {data: {selectedText}, version}}`. `widgets.state.set` and
  `widgets.state.patch` exist in `routes.json` but are not mapped yet.
- `session.start`: `{method: "/api/session/start", params: {origin: "fresh",
  lifecycle: "persistent"}}`. A `title` param is accepted but ignored (the
  chat stays untitled), so `start_session` follows up with `session.rename`.
- `session.rename`: flat `{session_id, title}`. pin/unpin/archive/unarchive/
  delete: `{method: "/api/session/<op>", session_id}`.
- `feed.unit.reaction`: `{reaction}` must be `like`, `love` or `dislike` (the
  server's 400 lists them).
- `api.idea-cards.execute`: `{ideaCardId, mode: "full"}` plus path param. A
  `session_id` in the body did not move the run into that side chat; the
  user message and the agent's reply landed in the main chat.
- **Re-deriving the method table:** `scripts/extract_routes.py` crawls the web
  app and rewrites `routes.json`, `desc0.bin` and `desc1.bin`. Logged out,
  every muse.ai page redirects to the marketing page (`?aymh_complete=1`),
  whose ~50 chunks do not include the app. The script therefore loads `/`
  with the saved cookies, then follows `static/chunks/*.js` and (since
  December 2026) `static/immutable/chunks/*.js` references (about 1500
  chunks, all public). The route table is one array of
  `{method,httpMethod,path,...}` literals; the descriptors are base64
  `FileDescriptorProto` blobs (`noise_transport.proto`,
  `noise_envelope.proto`). Route literals may carry `requestBody: "empty"`,
  `requestTimeoutMs`, `responseIdleTimeoutMs` and `maxResponseBytes`
  (numbers such as `12e4`, `0x2400000`, `1/0` for no limit).
- **How the web client builds a request:** GET routes fill `{path}` params
  from the params object and send the rest as query; non-GET routes send the
  whole params object (path params included) as the JSON body, except
  `requestBody: "empty"` routes, which send no body and no content-type.
  `Gateway` matches this. List filters are repeated query keys:
  `voice.catalog?source=library&gender=F&gender=M` works.
- `Gateway.request()` and `Gateway.call_json()` default to `timeout=None`,
  which uses the route's `requestTimeoutMs` (30 s when absent).
- `tasks.list` returns `{schedules: [{id, title, mode, enabled, pausable,
  schedule_key, next_run_at_utc (s), cadence, ...}], invalid}`;
  `tasks.runs` takes `{limit, job_id?}` and returns `{runs: [{run_id,
  job_id, status, trigger_reason, scheduled_for_utc, result_summary,
  error_text}]}`. `tasks.run` is POST `/tasks/{job_id}/run` with body
  `{job_id}`, and the web client treats it as an inference call like
  `chat.stream`. `tasks.pause` (`POST /api/tasks/{job_id}/pause`) and
  `tasks.resume` (`POST /api/tasks/{job_id}/resume`) both have
  `requestBody: "empty"` and return `{job_id, enabled, changed}`.
- `chat.search` takes query params `{query, limit?, session_id?}` and returns
  `{hits: [{chat_event, session, snippet}], has_more}`.
- `chat.delete_turn` and `chat.delete_message` both take
  `{message_id, session_id?}`. `chat.delete_turn` returns
  `{ok, deleted_message_ids, transcript_revision, context_rebuild}`. On VMs
  where single-message deletion is disabled, `chat.delete_message` returns
  403 `chat.delete_message is disabled`.
- `activity.list` returns `{days: [{date, count, activities: [...]}]}` with
  Unicode isolates in titles. `activity.goal_actions` takes `goal_id` in the
  path and optional `limit` query, returning `{actions, goal_action_count}`
  or 404 `activity goal not found` when a goal has no recorded activity.
- `connectors.list` returns `{connectors: [{id, name, state, needs_reauth,
  supports_multiple_accounts, is_custom, management_kind, ...}]}`.
  `connectors.accounts` returns 404 on single-account connectors.
  `connectors.webhooks` takes optional `account_id` query and returns
  `{connector_id, webhook_contract_version, sources}`.
  `connectors.reconnect` returns 409 `account_reconnect_required` on
  multi-account connectors (use `connectors.accounts_reconnect` with
  `account_id` instead), and 409 `reauth_not_required` when an account is
  already healthy.
- `spaces.list` (`GET /spaces/v2`) returns `{spaces: [{slug, space_id, name,
  runtime, construction_status, is_shared, is_current_build_published, ...}]}`.
  `spaces.rename` takes `{slug, name}`. `spaces.side_chat.get` takes UUID
  `space_id` in the path; `spaces.side_chat.set` (`PUT`) takes **only**
  `{side_chat_id}` in the JSON body (including `space_id` in the body fails
  with 400 `unknown field space_id`). `spaces.export_html` streams standalone
  HTML bytes.
- Space templates: `spaces.share.template.publish` (`POST
  /api/spaces/share/{slug}/template`) returns `{status: "refused", reason:
  "gate_closed"}` when template publishing is not enabled on the account.
  `spaces.share.template.withdraw` (`DELETE`) unpublishes a template.
  `spaces.share.template.tables` (`POST`, `requestTimeoutMs: 110000`) may
  return 404 `route not found` on VMs that have not rolled out the tables
  endpoint yet. `spaces.templates.card` takes `{link}` and returns `{status:
  "refused", reason: "not_a_template_link"}` for non-template URLs.
- `node.list` (`POST /api/nodes/list`, body `{}`) lists paired devices;
  `node.rename` takes `{node_id, name}`.
- `voice.catalog`: `{source: "library", query?, gender?: [F|M|N], accent?:
  [..], tone?: [..], limit, offset}`; `voice.catalog_filters` lists the
  values with counts. `voice.speak` (`{voice_id, text, format: "mp3",
  stream: true}`, binary `audio/mpeg`) returned 404 `preview_audio_disabled`
  on the test account.
- Muse Mail (`email.*`) can answer 403 `email_not_enabled` or 404
  `email_upstream_rejected` when the account has no mailbox. For the latter,
  the error's message contains JSON with `type: "emailMailboxNotFound"` and
  a human-readable `detail`. Thread list: `{data: [{id, subject,
  message_count, participants, last_message}], paging: {cursors: {after}}}`,
  next page with `{cursor}`. Messages carry `header_from`,
  `header_from_name`, `header_to`, `text_body`/`html_body`/`extracted_text`,
  `sender_authentication.verdict`, `attachments[{index, filename, mime_type,
  size}]`. `email.attachment.get` returns JSON with `content_base64` and
  `metadata.mime_type`, not raw bytes.
- Trusted Network (`peers.*`, `peerSpaces.*`; `grants.list` left the web
  bundle in December 2026): `peers.status`
  always answers, with `availability` (`"disabled"` when off), `features`,
  `limits` and the agent's `muse_id`. While it is off, the list calls return
  503 `peer_operation_unavailable` (`peers.connections.list`:
  `connections_unavailable`). Page params are `{limit (1-100), cursor?}`.
- `dyi.export` (POST, empty body, ~65 min client timeout) streams the whole
  data export as `application/zip` with `content-length` and a
  `content-disposition` file name (`EYI Package_<date>_<n>.zip`). The test
  account's export was 347 MB / 290 files in ~21 s. `export-data` writes the
  body chunks straight to disk and checks type and length before keeping it.
- Services `ssh_access` (4, `ssh.operator.*`) and `yolk` (5,
  `rv_migration.enable_export`) joined the `ServiceType` enum. Both are
  operator/migration switches; muse-cli has no named commands for them.
- `vault.luks_status` returns 401 `request must come through nginx
  auth_request` over the tunnel.
- POSTs to muse.ai need browser `Sec-Fetch-*` headers or they return 403.
- `auth export` on macOS decrypts the muse.ai rows of the browser's own cookie
  database (`~/Library/Application Support/<browser>/<profile>/{Network/,}Cookies`,
  Chrome, Brave, Arc, Edge, Chromium). Values are `v10` + AES-128-CBC, key =
  PBKDF2-HMAC-SHA1(password from keychain item "<Browser> Safe Storage",
  salt `saltysalt`, 1003 rounds, 16 bytes), IV = 16 spaces. Cookie DB
  version 24+ (Chromium 130+) prefixes the plaintext with SHA-256(host_key);
  strip it when it matches. `expires_utc` is microseconds since 1601. The first
  keychain read shows a macOS Allow dialog. The desktop Muse.app is not a
  source: its OAuth tokens live in the keychain access group
  `V9WTTPBFK9.com.meta.endo`, readable only by the app itself.
  Copy the DB and its WAL/rollback journal together, checking their file
  metadata before and after the copy; retry a changing store at most three
  times. A checkpoint during copying can otherwise silently omit cookies.
  Expired rows are ignored before keychain access, and unreadable or
  undecryptable profiles do not block another usable profile. Cache both
  keys and keychain failures per browser to avoid repeated prompts.
  Select only host keys `muse.ai` and `.muse.ai`: subdomain-only cookies are
  not valid for the CLI's requests to `https://muse.ai/api/`.
- `auth export` reads Firefox on every system (after Chromium on macOS):
  `<profiles root>/*/cookies.sqlite`, table `moz_cookies`, plain `value`,
  host `muse.ai`/`.muse.ai`, `originAttributes = ''` (default container).
  `expiry` is milliseconds in current Firefox, seconds in older releases.
  Roots: `%APPDATA%\Mozilla\Firefox\Profiles`, `~/Library/Application
  Support/Firefox/Profiles`, `~/.mozilla/firefox` (plus snap and flatpak).
  The newest unexpired `hatch_sess` across profiles wins.
- Without those (and with `--browser agent-browser`) `auth export` reads cookies
  from the user's own Google Chrome through agent-browser `--auto-connect`.
  Chrome 144+ shares that profile only after remote debugging is enabled at
  `chrome://inspect/#remote-debugging`. That export follows the active tab, so
  a muse.ai tab has to be focused first.
- Either way, `auth export` must never overwrite a working jar without a
  non-empty, unexpired `hatch_sess` in the new one, and a freshly launched
  browser has no login; do not fall back to one.

## Dictation (Voyager ASR)

The TUI's dictation (`Ctrl+G` or a click on the mic) uses the web app's voice path. First ask for a
short-lived token with the saved muse.ai session cookies:

```
POST https://muse.ai/api/hatch/voice/voyager-token
body: (empty)
-> {"token": "..."}
```

Open a WebSocket to
`wss://shortwave.meta.ai/voyager/v1/asr/duplex?sessionId=<uuid4>`, then send
this JSON text frame before any audio:

```json
{"mode": "DEFAULT", "authorization": {"accessToken": "<token>"},
 "audioEncoding": "PCM_16KHZ", "model": "prod"}
```

`audioEncoding` is required; omitting it makes the server answer
`invalid_request_error` asking for `audioEncoding`. The server answers
`{"sessionId": "..."}`. After that, send the recorder's raw PCM as binary
frames. The web client resamples to **16 kHz, mono, signed 16-bit
little-endian** (`s16le`, its `VOYAGER_TARGET_SAMPLE_RATE`), which is 32
bytes/ms; this implementation sends **2560-byte frames**, exactly 80 ms at
that rate. A sound card opened through PortAudio runs at 48 kHz and is
resampled to 16 kHz before framing. A final transcript that is empty after
all-zero PCM is reported as a microphone problem: macOS hands a process
without microphone access silence instead of an error.

Server text frames carry either progress or a transcript:

```json
{"audioProgress": {"audioProcessedMs": 160}}
{"transcript": {"transcript": "hello", "final": false, "audioProcessedMs": 320}}
{"transcript": {"transcript": "hello there", "final": true, "audioProcessedMs": 640}}
```

Non-final transcripts stream to the TUI as live partial text; only the
`final: true` transcript is inserted into the message box. After the stop the
bridge stops the recorder and drains its remaining PCM through EOF. It pads
the last frame to 80 ms, sends `{"endStream": {}}` as a text frame, and waits
up to 20 seconds for the final transcript. WebSocket error frames produce a
dictation error event that includes the frame's `error.message` when provided.
A Voyager token response with HTTP 401 or 403 produces a dictation auth
error. Other HTTP failures and malformed token responses stay local to
dictation and leave the chat Gateway connected.

## Approvals (human-in-the-loop)

Approval requests are not chat events and never arrive on `chat.stream`; the
web client polls the sentinel service and refreshes on an `approvals.snapshot`
push. Call `egress.approvals` (GET `/approvals`, service `sentinel`):

```json
{"pending_approvals": [Approval...], "recent_approvals": [Approval...]}
```

Older payloads use `pending` / `recent`. Only an item with
`status: "pending"` and `request_expires_at_ms` in the future (or absent) is
waiting; `approved`, `denied` and `timed_out` are history. Useful fields:

- `approval_id`, `requested_at_ms`, `request_expires_at_ms`, `expires_at_ms`
- `display`: the web card. It carries `action_description` / `action_label`,
  `short_explanation` / `purpose_summary` / `rich_explanation` /
  `scope_summary`, `permission_question.text` (`{assistant}` is the agent
  name), `request_preview_document.blocks[].rows[]` (`label` / `value`, the
  visible fields) or `detail_rows` (Host / Method / Path / Policy), and
  `display_name`.
- `payload.connector_payload` / `payload.type`: the raw connector request
  (for example the GitHub host, method, path and MCP body).
- `session_scope_id` / `session_id` when present; `message_revision` (send
  back as `expected_message_revision`).
- `decision_options`: a list of objects
  `{kind, label_text, label: {kind, scope?}}`. `kind` is the value to send as
  `decision`; `label_text` is the button label; a `scope` (for example
  `destination_domain`) goes back as `always_scope`. Older responses may use
  plain strings. Show and relay every option; the server is the authority on
  which decisions it accepts.

Decide with `egress.approval.decide` (POST
`/approvals/{approval_id}/decide`):

```json
{"approval_id": "...", "decision": "allow_always_scoped", "notification_channel": "ui",
 "expected_message_revision": 7, "always_scope": "destination_domain"}
```

`expected_message_revision` is optional but guards a stale decision; send
`message_revision` when present. An `allow_always` decision also sends
`allow_always_scope`. The response carries the updated `approval`.
A sentinel error (for example 501 on accounts without the feature) must not
take the chat connection offline: keep polling the chat and retry later.

## Quoting a message (issue #36)

Quoting is native. Add `in_reply_to` — the target message's `message_id` — to
the `chat.stream` body next to `items`, `node_id` and `capabilities`:

```json
{"items": [{"type": "text", "text": "which one?"}],
 "node_id": "…", "capabilities": {}, "in_reply_to": "assistant-msg-…"}
```

The server accepts it (the send still answers `1`) and the echoed
`message.user` event in `chat.history` carries the relation back as
`reply_to_message_id`, at the top level and in `payload`. Verified live on
2026-12-06: the sent event's `reply_to_message_id` matched the id sent.

The web client also sends `reply_to_target` for widget, image, mail, goal and
feed targets (`{type: "presentation"|"image"|"mail_message"|"goal"|
"feed_unit", …}`); the CLI only needs the plain message case.

The TUI therefore sends `in_reply_to` and draws the quoted message above the
reply's bubble, resolving `reply_to_message_id` against the messages already
loaded. A target outside the loaded page shows no preview; the relation is
still on the server.

## Voice calls (issue #39)

A call is signaled over the same Hatch Noise gateway as everything else, so the
bridge's authenticated `Gateway` can send it. The routes come from the synced
route table:

| Route | Method | Path |
| --- | --- | --- |
| `voice.calls.media_endpoint` | GET | `/api/voice/calls/media-endpoint` |
| `voice.calls.join` | POST | `/voice/calls/join` |
| `voice.start_call` | POST | `/api/voice/start-call` |
| `voice.end_call` | POST | `/api/voice/end-call` |

The web client uses `app_id=hatch-web` in the Noise WebSocket URL and
`x-app-id: hatch-web` in the application request headers. Both the media
endpoint request and JOIN carry that header. The endpoint request asks for
Cosmos with `enable_media_to_cosmos=true` in its query.

The media endpoint response names the RTC server in snake_case: `host`,
`port`, `vip_type`, `ip4_address`, `ip6_address` and
`enable_media_to_cosmos`. A call needs `enable_media_to_cosmos`; without it
the web client refuses to start. (The web client renames these to camelCase
internally, which is where the earlier field names in this document came
from.)

`voice.calls.join` takes `{...admissionParams, call_id, enable_media_to_cosmos:
true, payload_b64}`. The client generates a UUID for `call_id` separately
from the Thrift `CLIENT_SESSION_ID`. The retired sidecar path returns HTTP 410 with
`call_join_sidecar_retired` when the Cosmos flag is missing. `payload_b64` is
base64 of a Compact Thrift message with a header and a JOIN request, as the web
client builds it:

- Header: `CLIENT_SESSION_ID` (string, 1), `SERVER_INFO_DATA` (2, optional),
  `TRANSACTION_ID` (i32, 3).
- JOIN request: `CLIENT_UFRAG` (1), `SERVER_UFRAG` (2), `SECRETS` (3),
  `CLIENT_DTLS_FINGERPRINT` (4), `SERVER_PUBLIC_KEY` (5), `EDGERAY_VIP` (6),
  `APP_MESSAGES` (7), `CLIENT_DTLS_MODE` (8), `GENAI_TIER` (10),
  `AUDIO_TRACK_TYPE` (11), `VIDEO_TRACK_TYPE` (12), `VIP_TYPE` (13),
  `ENABLE_DTLS_IN_STUN` (14), `AI_SESSION_CALLING_PARAMS` (16), `USE_CASE` (17),
  `CLIENT_AUDIO_SSRC` (20). `SECRETS` holds `SRTP_KEY` (1), `CLIENT_ICE_PWD`
  (2), `SERVER_ICE_PWD` (3) and `SERVER_PRIVATE_KEY` (4), all strings.
- Reply: `SERVER_UFRAG_UPDATED` (1), `EDGERAY_VIP_UPDATED_IP_V4` (2),
  `EDGERAY_VIP_UPDATED_IP_V6` (3), `ACCEPTED_CLIENT_AUDIO_SSRC` (5, i64).

`EDGERAY_VIP` carries the endpoint address, preferring IPv6, then IPv4, then
the hostname. `VIP_TYPE` carries the endpoint's separate numeric type.
`SERVER_PUBLIC_KEY` carries the complete X.509 PEM certificate. Its matching
PKCS#8 PEM private key is in `SECRETS.SERVER_PRIVATE_KEY`.

The remote SDP reuses the server ICE password from the JOIN and takes the
server ufrag update if present. It advertises passive ICE-TCP candidates from
the media endpoint, using the reply to fill in missing addresses. The client
opens the TCP connection on the system's route. The Cosmos audio
profile uses Opus payload type 111 in the local offer and remote answer, with
remote SSRC 200.

The audio JOIN sends `device: "app-audio"` and the Hatch use case (`26`),
with `joining_context`, `meta_ai_session_metadata`, and AI session calling
parameters for the default callee. The DTLS fingerprint includes `sha-256`,
and the Thrift session ID is a decimal unsigned 32-bit value. The web client's
conditionally supplied subagent configuration is not included.

Field numbers were read from the web client's bundle, not from a live JOIN.
`voice_call_start` queries `voice.calls.media_endpoint` while preparing local
media, then sends one `voice.calls.join` carrying the admission fields and
`payload_b64`. The bridge reuses a dedicated voice Gateway across successful
calls. Each call has exclusive use of that connection through teardown.
Cancellation before JOIN prevents admission. After an acknowledged JOIN,
teardown sends `voice.end_call` using the original call and session IDs. That
connection is idle between calls and during one, so when it turns out to be
dead the endpoint lookup or the hang-up is repeated once on a new one.
The start time is the media connection time for an active call and the JOIN
acknowledgment time for a call cancelled before connection. A hang-up without
confirmation clears the local call and reports an error. Set
`MUSE_CLI_VOICE_COSMOS=0` for local loopback.

## Media layer

`muse_cli/media.py` carries the audio with [aiortc](https://github.com/aiortc/aiortc),
an optional dependency (`pip install 'muse-cli[voice]'`, Python 3.11+; the
base install stays on 3.10). The installers include it, and the app installs
it on the first call when it is missing. Cosmos calls use `muse_cli/ice_tcp.py` to carry
STUN, DTLS and SRTP over one TCP connection with [RFC 4571](https://www.rfc-editor.org/rfc/rfc4571.html)
framing. The local loopback uses aiortc's UDP transport.

Linux with `arecord` and `aplay` uses them: the audio module feeds
the recorder's 48 kHz mono PCM in as 20 ms frames and plays incoming audio through `aplay`
as 48 kHz mono. Both devices are asked for 20 ms periods and a
100 ms buffer, since ALSA otherwise buffers half a second that a conversation
would hear as lag; dictation keeps its own 16 kHz capture. On every platform,
what the microphone picked up before the call connected is dropped, since it
would otherwise delay everything said afterwards. Playback runs on its
own thread behind a short bounded queue, so a slow device drops audio instead
of stalling the call. Cosmos playback feeds `aplay` in 10 ms blocks through
the same adaptive buffer as the sound card path. Silence keeps the playback
stream running while the next burst is in transit.

Everywhere else (macOS, Windows, Linux without the ALSA tools) `muse_cli/devices.py`
opens the default microphone and speaker in-process through PortAudio
(`sounddevice`), in 10 ms blocks of 48 kHz mono. Incoming audio waits in a
playout buffer that the card drains: it starts after 120 ms is in, and when it
runs dry in the middle of a sentence it waits longer the next time (up to
500 ms of buffered audio), easing back at each pause. When there is too little
audio to fill the buffer, queued audio plays after at most 240 ms of waiting.
WebRTC's audio processing
(`pywebrtc-audio`) takes what the speaker plays out of the microphone signal,
so no system echo-cancel device is needed.

Cosmos sends Opus with DTX: two 20 ms packets every 40 ms while Muse speaks, a
one-byte packet when she stops, then nothing but a comfort-noise pair every
400 ms, with the RTP timestamp skipping the silence. Sequence numbers stay
contiguous. aiortc's jitter buffer releases a frame only when the next packet
arrives, which would hold the last frames of a sentence until the next one
starts, so on the ordered TCP path each packet is released as a frame at once.

The UDP loopback receiver uses a two-frame prefetch and an eight-packet buffer. With
20 ms packets, the first frame is released after 40 ms in the receiver test.
The test also covers reordering and a single lost UDP packet, which can leave a
gap of up to 140 ms between frame releases.

For Cosmos calls on Linux with `arecord`, `aplay` and PulseAudio-compatible
echo cancellation, the bridge sends playback and capture through a temporary
WebRTC echo-cancel pair. It removes the pair when the call ends, and before a
call any pair whose owning process is gone. An explicit
`ALSA_CONFIG_PATH` supplies the call's routing instead.

`media.local_call()` wires a microphone and a speaker to a second peer
connection on the same machine whose incoming audio is fed straight back out,
so a call (`Ctrl+T`) exercises recorder, Opus encode, ICE, DTLS, SRTP, decode and player
without any server. The stack is checked offline in `tests/test_webrtc.py`: two real peer
connections on one machine exchange a sine tone in both directions, which
exercises ICE, the DTLS handshake, SRTP and the Opus encoder and decoder. The
Cosmos SDP test carries that audio over a local TCP relay and verifies the
stream closes on hang-up. Those tests skip when the extra is not installed.
