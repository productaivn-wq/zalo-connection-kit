# Zalo Connection Setup & Operations Guide

This guide walks through setting up, authenticating, monitoring, and troubleshooting each of the four Zalo connection engines included in `zalo-connection-kit`.

---

## 1. Choosing the Right Engine

1. **Start with `web` (Port `52194`)** if you want the simplest setup, multi-account support, cross-platform headless execution, and zero desktop focus interruption.
2. **Use `desktop` (Port `52199`)** on Windows if you already stay signed in to the native `Zalo.exe` app and want to reuse `%APPDATA%\ZaloData`.
3. **Use `zca` (Port `52195`)** if you want a ~35 MB Node.js WebSocket daemon with live Server-Sent Events (`/events/stream`) and already have a harvested `{cookie, imei, userAgent}` session tuple.
4. **Use `android` (Port `52196`)** if you need the native Android mobile client (`com.zing.zalo`) inside a headless tablet AVD.

---

## 2. Engine 1: Headless Web Chromium CDP (`web`, Port `52194`)

### Prerequisites
- Google Chrome, Chromium, or Microsoft Edge installed (auto-detected, or set `ZALO_BROWSER_EXE`).
- Python 3.10+ (no Playwright or Selenium required).

### Step-by-Step Setup
1. Start the sidecar daemon:
   ```bash
   zalo-connect start --engine web --account default
   ```
   Or run the daemon directly in the foreground while testing:
   ```bash
   python -m zalo_connect.sidecars.web_cdp.server
   ```
2. Check authentication state:
   ```bash
   zalo-connect status --engine web --account default
   ```
   - `AUTHENTICATED`: Profile session is live and ready.
   - `QR_LOGIN_REQUIRED`: Proceed to Step 3.
3. Export a 1-time QR code PNG:
   ```bash
   zalo-connect qr --engine web --account default
   ```
   Open the generated PNG (`downloads/zalo_proofs/zalo_web_qr_<account>.png`) and scan it with Zalo on your phone.
4. Confirm persistence:
   The Chromium profile is persisted under `data/zalo_profiles/<account>/` (configurable via `ZALO_PROFILES_DIR`). Subsequent restarts automatically reuse the authenticated cookies and IndexedDB without re-scanning.

### Managing Multiple Accounts
```bash
# Register isolated profiles (assigns deterministic CDP ports: 52180, 52181, 52182...)
zalo-connect accounts add personal --label "Personal Zalo"
zalo-connect accounts add ops --label "Operations Zalo"

# Authenticate each independently
zalo-connect qr --engine web --account personal
zalo-connect qr --engine web --account ops

# Inspect all registered profiles
zalo-connect accounts list
```
Registry metadata is saved in `data/zalo_profiles/profiles_registry.json`.

---

## 3. Engine 2: Native Windows Desktop Sidecar (`desktop`, Port `52199`)

### Prerequisites
- Windows 10/11 with official `Zalo.exe` installed (`%LOCALAPPDATA%\Programs\Zalo\Zalo.exe` or set `ZALO_EXE_PATH`).
- Optional extras for Win32 clipboard/UIA features:
  ```bash
  pip install -e ".[windows]"
  ```

### Step-by-Step Setup
1. Start the desktop sidecar:
   ```bash
   zalo-connect start --engine desktop
   ```
2. If `Zalo.exe` is not logged in yet, run interactive QR onboarding (temporarily brings window on-screen only when `--interactive` is passed):
   ```bash
   zalo-connect login --engine desktop --interactive
   ```
3. For unattended runs, the sidecar repositions `Zalo.exe` off-screen to `(10000, 10000)` using `SW_SHOWNOACTIVATE` and probes opportunistic Electron CDP on `127.0.0.1:52198` (falling back to Win32 UIA + WinRT OCR via `ocr_header.ps1`).

---

## 4. Engine 3: Headless Android AVD Sidecar (`android`, Port `52196`)

### Prerequisites
- Android SDK (`platform-tools/adb`, `emulator/emulator`) with hardware virtualization (WHPX/AEHD on Windows, KVM on Linux).
- A tablet-geometry AVD (`smallestScreenWidthDp >= 600dp`, e.g., `1200x1920 @ 240dpi`) with `com.zing.zalo` installed.
- Set `ANDROID_SDK_ROOT`, `ANDROID_AVD_HOME`, and `ZALO_AVD_NAME` in `.env`.

### Step-by-Step Setup
```bash
zalo-connect start --engine android
zalo-connect status --engine android
zalo-connect qr --engine android
```
The sidecar boots the emulator strictly with `-no-window`, verifies UIAutomator XML headers before sending, and polls incoming messages via ADB.

---

## 5. Engine 4: Node.js `zca-js` Protocol Sidecar (`zca`, Port `52195`)

### Prerequisites
- Node.js >= 20.
- Install Node dependencies once:
  ```bash
  cd services/zca_node_sidecar
  npm install
  ```

### Authenticating with a Session 3-Tuple (`{cookie, imei, userAgent}`)
1. Harvest or save your session tuple via `ZaloSessionHarvester` (`src/zalo_connect/auth.py`) into `data/zalo_session/session.json` (stored atomically with `0o600` permissions).
2. Verify session liveness without opening a browser:
   ```python
   from zalo_connect import ZaloSessionHarvester

   harvester = ZaloSessionHarvester("./data/zalo_session")
   print("Session alive:", harvester.check_session_liveness())
   ```
3. Start and authenticate the Node.js daemon:
   ```python
   from zalo_connect import ZaloConnectionManager

   mgr = ZaloConnectionManager(engine="zca", session_dir="./data/zalo_session")
   print(mgr.connect(auto_start=True))
   ```
4. Stream live WebSocket events via SSE (`GET http://127.0.0.1:52195/events/stream`) or poll (`GET /events/poll?sinceId=0`).

---

## 6. Connection Health & Lifecycle Management

### Fast Non-Intrusive Health Check
`zalo-connect status --engine all` performs a 250ms TCP loopback probe per port before issuing HTTP `/status`, so stopped engines fail fast without spawning background processes.

### Graceful Shutdown
```bash
zalo-connect stop --engine web
zalo-connect stop --engine desktop
zalo-connect stop --engine android
zalo-connect stop --engine zca
```

### Troubleshooting

| Symptom | Cause | Fix |
| :--- | :--- | :--- |
| `SIDECAR_NOT_RUNNING` | Daemon not started yet | Run `zalo-connect start --engine <engine>` |
| `BROWSER_MISSING` | Chrome/Edge not in standard paths | Set `ZALO_BROWSER_EXE` in `.env` |
| `QR_LOGIN_REQUIRED` | Session expired or first-time profile | Run `zalo-connect qr --engine web --account <id>` and scan PNG |
| `403 EGRESS_GATE_VIOLATION` | `--test` sent to non-self target, blocked target, or localhost URL | Use `--target "Cloud của tôi"` for tests, or check `ZALO_BLOCKED_TARGETS` |
| `404` / `409 RECIPIENT_LOCK_MISMATCH` | Target name not found in directory or DM/Group type mismatch | Refresh `/friends` or `/groups` and pass exact group ID (`g...`) or display name |
