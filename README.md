# Zalo Connection Kit (`zalo-connection-kit`)

Standalone, zero-bloat connection setup and lifecycle management kit for **Zalo**, extracted from OmniCommunication into a clean, independent repository.

It provides **one unified HTTP REST contract, Python SDK, and CLI (`zalo-connect`)** across **four pluggable connection engines** so you can pick the exact transport that fits your OS, account count, and reliability requirements.

---

## Architecture Overview

```mermaid
flowchart TD
    Caller["Python SDK / CLI (zalo-connect) / External Agent"]
    Client["ZaloConnectionClient & ZaloConnectionManager\n(Unified HTTP REST Client + Auto-Spawn + Doctor)"]
    Caller --> Client

    Client -->|":52194 (Default / Recommended)"| Web["Engine 1: Headless Web CDP\n(--headless=new Chrome/Edge + React-Redux/Fiber RPC)\nMulti-account isolated profiles (:52180, :52181, ...)"]
    Client -->|":52199 (Windows Native)"| Desk["Engine 2: Native Desktop Sidecar\n(Zalo.exe + Electron CDP :52198 + Win32 UIA/WinRT OCR)"]
    Client -->|":52196 (Mobile Emulator)"| And["Engine 3: Headless Android AVD\n(com.zing.zalo via ADB + UIAutomator, -no-window)"]
    Client -->|":52195 (Node.js Protocol)"| Zca["Engine 4: Node.js zca-js Daemon\n(Direct WebSocket/REST protocol via {cookie, imei, userAgent})"]
```

---

## Engine Comparison Matrix

| Engine (`--engine`) | Default Port | Transport | Multi-Account | OS Support | Auth Method | Best For |
| :--- | :---: | :--- | :---: | :--- | :--- | :--- |
| **`web`** *(Recommended)* | `52194` (CDP `52180+`) | Headless Chrome/Edge + raw RFC-6455 CDP WebSocket + React-Redux/Fiber RPC | **Yes** (isolated `--user-data-dir` per account) | Windows, macOS, Linux | 1-time QR PNG (`GET /qr`) | Production multi-account headless automation with zero focus steal |
| **`desktop`** | `52199` (CDP `52198`) | Native `Zalo.exe` + Electron CDP + Win32 UIA + WinRT OCR | Single (`%APPDATA%\ZaloData`) | Windows | Existing `Zalo.exe` session or interactive QR | Leveraging an already-logged-in Windows Zalo PC app |
| **`android`** | `52196` | Headless Android AVD (`-no-window`) + ADB + UIAutomator | Per AVD instance | Windows, macOS, Linux (WHPX/KVM) | Mobile QR / app login inside AVD | Environments requiring native Android mobile client behavior |
| **`zca`** | `52195` | Node.js `zca-js` v2.2 direct WebSocket/HTTP protocol | Per daemon instance | Windows, macOS, Linux | Harvested 3-tuple `{cookie, imei, userAgent}` | Lowest RAM (~35 MB), direct WebSocket + SSE streaming |

---

## Quick Start (Recommended: Multi-Account Headless Web CDP)

### 1. Install
Requires **Python >= 3.10** (zero mandatory third-party Python packages; pure stdlib!).

```bash
git clone https://github.com/productaivn-wq/zalo-connection-kit.git
cd zalo-connection-kit
pip install -e .
cp .env.example .env
```

*(Optional for Engine 4 `zca-js`)*:
```bash
cd services/zca_node_sidecar && npm install
```

### 2. Run Diagnostics (`doctor`)
Verify installed browsers, `Zalo.exe`, Node.js, ADB, and running sidecars without spawning anything:
```bash
zalo-connect doctor
```

### 3. Start the Sidecar & Authenticate (1-Time QR)
```bash
# Start headless Chromium CDP sidecar on 127.0.0.1:52194
zalo-connect start --engine web --account default

# If loginState is QR_LOGIN_REQUIRED, export a 1-time QR PNG and scan with Zalo mobile app
zalo-connect qr --engine web --account default

# Confirm AUTHENTICATED state
zalo-connect status --engine web --account default
```

### 4. Add a Second Isolated Account
```bash
zalo-connect accounts add work --label "Work Zalo"
zalo-connect qr --engine web --account work
zalo-connect accounts list
```
Each account gets its own Chromium `--user-data-dir` under `data/zalo_profiles/<account>/` and its own CDP port (`52180`, `52181`, ...), so sessions never collide.

### 5. Safe Self-Test (`Cloud của tôi`)
```bash
zalo-connect send --engine web --account default --target "Cloud của tôi" --message "Connection verified" --test
```

---

## Python SDK Usage

```python
from zalo_connect import ZaloConnectionClient, ZaloConnectionManager

# 1. Inspect host prerequisites & live sidecar states
mgr = ZaloConnectionManager(engine="web", account="default")
print(mgr.doctor())

# 2. Ensure sidecar is running & check auth status
status = mgr.connect(auto_start=True)
if not status.get("authenticated"):
    qr_info = mgr.client.export_qr()
    print("Scan QR saved at:", qr_info.get("qrPath"))

# 3. Query directory, read history, and send messages
client = ZaloConnectionClient(engine="web", account="default")
groups = client.get_groups()
history = client.get_chat_history("Cloud của tôi", count=10)
res = client.send_message(target="Cloud của tôi", message="Hello from SDK", is_test=True)
```

---

## Built-In Safety & Connection Invariants

1. **Zero Focus Steal / Headless Execution**:
   - Web CDP runs `--headless=new` with a JavaScript focus firewall (`window.focus` / `HTMLElement.focus` intercepted during in-memory RPC).
   - Desktop sidecar keeps `Zalo.exe` off-screen at `(10000, 10000)` with `SW_SHOWNOACTIVATE` unless `interactive=True` is explicitly requested for QR login.
   - Android AVD boots strictly with `-no-window`.
2. **Recipient-Lock Verification**: Every outbound send verifies resolved conversation ID, thread type (`0` DM vs `1` Group `g`-prefix), and display title in memory before dispatch (returns HTTP `404`/`409` on mismatch).
3. **Egress & Sandbox Guardrails**:
   - `--test` / `is_test=True` sends are strictly restricted to self-loopback (`Cloud của tôi` / `My Documents`).
   - Protected targets configured in `ZALO_BLOCKED_TARGETS` fail closed with HTTP `403`.
   - Localhost / `file:///` URLs are blocked from leaking into external chats.
4. **Truthful Telemetry (`CONTRACT-TELEMETRY-01`)**: Offline daemons, missing apps, or expired sessions return explicit states (`SIDECAR_NOT_RUNNING`, `QR_LOGIN_REQUIRED`, `AUTHENTICATED`) instead of silent empty arrays.

---

## Detailed Guides

- [Setup & Operations Guide](docs/SETUP_GUIDE.md) — Step-by-step setup, QR onboarding, multi-account management, session keep-alive, and troubleshooting for all 4 engines.
- [Architecture Deep Dive](docs/ARCHITECTURE.md) — REST API contract, React-Redux/Fiber CDP RPC internals, session tuple harvesting (`{cookie, imei, userAgent}`), and security boundaries.

---

## Running Tests

```bash
pip install -e ".[dev]"
pytest
ruff check src tests
node --check services/zca_node_sidecar/server.mjs
```

## License

MIT — see [LICENSE](LICENSE).
