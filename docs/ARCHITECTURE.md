# Zalo Connection Kit — Architecture Deep Dive

## 1. Design Principle: Decoupled Local Sidecar Topology

Rather than embedding heavy browser drivers (Playwright/Selenium) or fragile GUI automation inside every caller application, `zalo-connection-kit` isolates Zalo session persistence and transport mechanics inside lightweight **localhost HTTP sidecar daemons** (`127.0.0.1`).

Any caller—Python SDK, CLI, AI agent, cron job, or webhook worker—speaks one stable REST contract regardless of which underlying Zalo engine is active.

---

## 2. Unified Sidecar REST API Contract

| Method | Endpoint | Description | Notes |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | Fast liveness check | Returns `{status, engine, authenticated, loginState}` |
| `GET` | `/status` | Full connection & session telemetry | Includes CDP port, profile dir, socket state (`CONTRACT-TELEMETRY-01`) |
| `GET` | `/accounts` | List multi-account profiles | Web CDP engine (`slot`, `cdp_port`, `profile_dir`, auth status) |
| `POST` | `/accounts` | Register isolated account profile | Allocates next free CDP port (`52180 + slot`) |
| `GET` | `/qr` | Export 1-time QR bootstrap PNG | Saves PNG & returns path + base64 payload |
| `POST` | `/login` | Authenticate session | Accepts `{credentials}` (`zca`) or `{interactive}` (`desktop`/`web`) |
| `GET` | `/friends` | Cached friend directory | Accent-normalized Vietnamese lookup (`đ -> d`) |
| `GET` | `/groups` | Joined groups directory | Prefixes group IDs with `g` in Web CDP mode |
| `GET` | `/group-info` | Metadata for one group | Query param `groupId` |
| `GET` | `/history` | Thread message history | Supports `threadId`, `count`, `type`, `unreadOnly`, `topN` |
| `POST` | `/send` | Send text & file attachments | Enforces egress guard + recipient lock before dispatch |
| `POST` | `/recall` | Recall a sent message | Supported on `zca` and CDP-enabled engines |
| `GET` | `/events/poll` | Poll circular inbound event buffer | Cursor-based (`sinceId`, `limit`) |
| `GET` | `/events/stream` | Server-Sent Events (SSE) stream | Supported on `zca` Node.js engine |
| `POST` | `/shutdown` | Graceful daemon exit | Flushes sockets and terminates listener cleanly |

---

## 3. Engine Internals

### 3.1 Headless Web Chromium CDP (`src/zalo_connect/sidecars/web_cdp/server.py`)
- **Zero-dependency CDP WebSocket**: `_WebCDPSession` implements RFC-6455 WebSocket handshake and frame masking using only Python's standard `socket`, `hashlib`, and `struct` modules.
- **Multi-Account Isolation**: `ZaloAccountProfileRegistry` maps each validated `account_id` (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`) to an isolated Chromium `--user-data-dir` and dedicated loopback debugging port (`52180 + slot`).
- **In-Memory React-Redux / Fiber RPC**:
  - Instead of clicking UI elements or typing into DOM inputs (which breaks on layout changes and steals focus), the sidecar walks React Fiber nodes (`__reactFiber*`) inside `chat.zalo.me` to locate `chatController.chatboxController`, `convlistController`, and the Redux store.
  - Messages and file uploads are dispatched directly in V8 memory (`_sendMessage` / file buffer upload) while a JS focus firewall intercepts `focus()` / `click()` side effects.
  - Real-time preview hooks (`previewManager.onReceiveNewMessage`) push incoming messages into a bounded in-page queue drained by `/events/poll`.

### 3.2 Native Desktop Sidecar (`src/zalo_connect/sidecars/desktop_win32/server.py`)
- **Discovery**: Locates `Zalo.exe` via `ZALO_EXE_PATH`, Windows Uninstall Registry (`HKCU`/`HKLM`), `%LOCALAPPDATA%\Programs\Zalo`, or `Program Files`.
- **Dual-Rail Control**: Uses Electron CDP on `:52198` whenever exposed, with fallback to Win32 UI Automation (UIA), WinRT header OCR (`ocr_header.ps1`), and thread-locked clipboard injection (`CF_DIB` for images, `CF_HDROP` for files, restoring previous clipboard text afterward).

### 3.3 Headless Android AVD Sidecar (`src/zalo_connect/sidecars/android_avd/server.py`)
- Launches a tablet-geometry Android emulator (`sw >= 600dp`) strictly off-screen (`-no-window` + `CREATE_NO_WINDOW`).
- Verifies active chat header via `uiautomator dump` XML inspection prior to text or media injection.

### 3.4 Node.js `zca-js` Sidecar (`services/zca_node_sidecar/server.mjs`)
- Wraps `zca-js` v2.2 in a zero-framework `node:http` server.
- Authenticates with a harvested `ZaloSessionTuple` (`{cookie, imei, userAgent}`) where ToughCookie expiry timestamps are normalized from seconds to milliseconds (`auth.py`).
- Maintains in-memory friend/group caches with 10-minute TTL and broadcasts live WebSocket messages over both `/events/poll` and SSE `/events/stream`.

---

## 4. Security & Safety Boundaries

- **Credential Isolation**: Secrets (`ZALO_PHONE`, `ZALO_PASSWORD`, `session.json`, Chromium profile directories) are gitignored and never written to logs. `ZaloSessionHarvester.save_session()` writes atomically via a `.tmp` file with `0o600` permissions.
- **Loopback Binding**: All sidecars default to `127.0.0.1`. Do not bind directly to `0.0.0.0` without an authenticating reverse proxy.
- **Fail-Closed Egress Guard**: Protected contacts (`ZALO_BLOCKED_TARGETS`), non-self targets during `is_test=True`, and unresolvable `localhost`/`file:///` URLs return HTTP `403`.
- **Recipient Lock**: Outbound requests carrying `expectedThreadType`, `expectedTargetId`, or `expectedDisplayName` abort with HTTP `409` if the live resolved conversation disagrees.
