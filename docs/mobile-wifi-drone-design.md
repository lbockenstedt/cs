---
summary: "Architecture and implementation spec for in-band Wi-Fi mobile traffic drones (Android + iOS) controlled by an on-prem or Azure cloud-hosted cs spoke with GitHub hot-updates."
keywords: [android, azure, client_api, cs, design, drone, ios, kiosk, mobile, repo_sync, sim_quota_engine, speedtest, wifi]
---

# Mobile Wi-Fi Traffic Drones — Design & Handoff Spec

Status: **proposed (ready for implementation)**
Scope: in-band Wi-Fi mobile traffic drones (**Android** + **iOS**) controlled by an on-prem or Azure cloud-hosted `cs` spoke (`lm-spoke`).

---

## 1. Problem Statement, Goals & Hard OS Constraints

### Goals
- Turn unrooted Android phones (including bootloader-locked US carrier Snapdragon units such as Samsung Galaxy S20 `SM-G981U`) and stock unjailbroken iPhones into unattended Wi-Fi traffic drones that emit genuine Android/iOS DHCP, Wi-Fi, and TLS fingerprints.
- Run unattended **reboot → auto-launch → Wi-Fi reconnect → spoke C2 → continuous simulations** with no manual touch/PIN after reboot.
- Use the **in-band Wi-Fi radio** for all command-and-control (outbound HTTPS + WSS on port `443`) to either a local `cs` spoke or an **Azure cloud-hosted `cs` spoke** (eliminating on-prem spoke appliances, Kea DHCP, and wired management NICs at remote sites).
- **Zero mobile app rebuilds on simulation changes:** keep simulation logic, target URL lists, and config in GitHub (`cs` repo) so `RepoSync` (`lm-spoke/src/repo_sync.py`) + SHA-256 manifest polling hot-updates running drones automatically.
- **$0 recurring cost for Phase 1:** avoid Apple's `$99/year` Developer Program fee (which is otherwise required to avoid 7-day Xcode provisioning expiry on custom iOS native binaries).

### Hard OS Boundaries (Non-Goals)
Because target phones are **unrooted / unjailbroken** and have **only a single in-band Wi-Fi radio**:
- **No bootloader unlock, root, or jailbreak** (and no semi-tethered jailbreak that breaks unattended reboots).
- **No wired interface** and no out-of-band management segment (`169.253.1.0/24`).
- **No L2 / Wi-Fi association switching or failure simulations** (`connect_psk`, `connect_1x`, `connect_open`, `connect_wired_1x`, `ssidpw_fail`, `auth_fail`, `mac_auth_fail`, `assoc_fail`, `port_flap`, `dhcp_fail`, `rogue_dns`, `rogue_dns_burst`, `client_offline`, `iot_sim`). Android/iOS own the Wi-Fi association and stay on their configured SSID.
- **No ports `< 1024`**, no raw sockets, no `nmcli` / `iw` / `rfkill`, and no self-initiated `sudo reboot` from unprivileged user space (scheduled OS reboots use Samsung Auto Restart on Android or MDM on supervised iOS).

---

## 2. Phase 1 Architecture — Unified Spoke-Served `/drone` Web Kiosk (`$0`, Single Codebase)

Both Android and iOS drones run **one plain vanilla HTML/JS codebase** (`clients/mobile/`) served directly by the `cs` spoke over `/drone`, running inside a boot-locked kiosk browser on each phone.

### Why a Spoke-Served Web Kiosk Solves All Constraints at `$0`
1. **Zero Apple signing expiry:** Safari (or a free App Store kiosk browser) is Apple-signed and never expires after 7 days.
2. **Same GitHub hot-update loop:** Changes pushed to `clients/mobile/` or `configs/*.txt` on the tenant's GitHub branch are pulled every 60s by `RepoSync`, reflected in `/api/scripts/manifest?platform=mobile`, and hot-reloaded by each drone.
3. **Full spoke C2 parity:** Each phone keeps an open WebSocket to `/ws/client`, sends status beacons (`platform="android"` or `"ios"`), polls `/api/config?hostname=<host>`, respects `kill_switch`, `ambient_pct`, `ambient_weights`, `randomizable_sims`, and per-drone `[username]` overrides, and responds to `debug_mode`, `restart_sim`, and `update_now`.

### Control & Traffic Topology

```text
+-----------------------------------+          +-------------------------------+
|  Phone Drone (Android / iOS)      |          |  Target Internet / Lab Sites  |
|  - In-band Wi-Fi only (no wired)  |  HTTPS   |  - websites.txt               |
|  - Kiosk browser -> /drone#...    +--------->|  - www_discover_websites.txt  |
|  - Service Worker boot cache      |          |  - downloads.txt (HTTPS)      |
+-----------------+-----------------+          +-------------------------------+
                  |
                  | Outbound HTTPS / WSS (:443)
                  v
+-----------------------------------+
|  Azure TLS Reverse Proxy          |  <-- Allowlist ONLY drone/client routes;
|  (Caddy / Nginx / Container Apps) |      block /, /status, /config, /sim/api/*,
+-----------------+-----------------+      /api/commands, /api/clients/*/control
                  |
                  | HTTP / WS (:8080 on localhost/VNet)
                  v
+-----------------------------------+          +-------------------------------+
|  cs Spoke (lm-spoke)              |  WSS     |  LM-HUB (control plane/UI)    |
|  - clients/mobile/ + /drone       +--------->|  - Clients table (android/ios)|
|  - RepoSync <-> GitHub branch     |  (:443)  |  - Sim configs & overrides    |
|  - /sim/speedtest/{down,up}       |          |                               |
+-----------------------------------+          +-------------------------------+
```

---

## 3. Spoke Backend Changes (`lm-spoke/`)

> **Fleet Rule Reminder:** Before editing, check `cs/AGENTS.md` and `lm/docs/ci-checks.md`. Do **not** edit `VERSION`, keep plain JS compliant with WebUI ratchet rules (`safeHtml`, no inline `on*=`, no `escapeHtml(`, no `window.x =` globals), add docstrings to every new Python function and `//` comments to JS functions, and keep `lm-spoke/tests/` clean in a single pytest process.

### 3.1 `lm-spoke/src/client_api.py`

1. **Register `"mobile"` script platform while preserving OS-specific status reporting:**
   - Update `_VALID_PLATFORMS` (currently `("linux", "windows", "t3")` at L133) to `("linux", "windows", "t3", "mobile")`.
   - Drones pull their shared scripts/manifest using `platform=mobile`, while reporting `platform="android"` or `platform="ios"` in `/ws/client` query params and status payloads so `client_registry.py`, `client_rows.py`, and `static/sim-views.js` display the real mobile OS in Lab Manager. *(Verified: `client_registry.apply_status`, `client_rows.py`, and `sim-views.js` pass through `platform` dynamically without an enum filter.)*
   - Add `"mobile"` to `_CROSS_PLATFORM_FILES` (L140) so existing traffic lists stay single-source-of-truth without duplicating `.txt` files:
     ```python
     _CROSS_PLATFORM_FILES: Dict[str, Dict[str, str]] = {
         "linux": {"catalog.py": "t3", "iot_catalog.json": "t3"},
         "mobile": {
             "websites.txt": "linux",
             "downloads.txt": "linux",
             "www_discover_websites.txt": "linux",
         },
     }
     ```
2. **Extend SHA-256 manifest suffix filter:**
   - In `api_scripts_manifest` (L836), include `.js`, `.html`, and `.css` alongside `(".sh", ".py", ".txt")` and `VERSION` so edits to `clients/mobile/*` trigger immediate client hot-reloads.
3. **Add `/drone` routes:**
   - `GET /drone` — serves `clients/mobile/drone.html` with `Cache-Control: no-store` (never require admin/loopback; protected by the fragment key model below, or public shell + `require_key` on all API/WS endpoints).
   - `GET /drone/sw.js` — serves `clients/mobile/sw.js` with `Content-Type: application/javascript`, `Cache-Control: no-store`, and `Service-Worker-Allowed: /drone`.
   - `GET /drone/drone.js` (or serve via `/api/scripts/mobile/drone.js` with `Depends(require_key)`) — keep simulation code behind `require_key` or `/drone/` consistently so unauthenticated internet scanners cannot pull internal config/endpoints.
4. **Add same-origin HTTP throughput test endpoints (for browser `speedtest`):**
   - `GET /sim/speedtest/down` (`dependencies=[Depends(require_key)]`): streams `size` bytes (default `5_000_000`, clamped to e.g. `65_536 .. 25_000_000`) of zero/pseudo-random buffer in async chunks with `Cache-Control: no-store`.
   - `POST /sim/speedtest/up` (`dependencies=[Depends(require_key)]`): reads and discards request body chunks up to a hard cap (e.g. `25_000_000` bytes, returning `413` above cap) and returns JSON `{"bytes": n, "ms": elapsed_ms}`.
   - Same-origin avoids browser CORS restrictions and lets drones run continuous upload/download throughput tests without external speedtest dependencies.
5. **Public / Azure Authentication Hardening (`require_key`):**
   - Currently, `/ws/client`, `/api/inbox`, and `/api/client/key` (`403` off-segment) check `_key_ok` / `_on_sim_segment`, and operator routes check `require_admin` (`_admin_refusal`).
   - However, `/api/kill-switch` (L451), `/api/status` (L458), `/api/config` (L552), `/api/config/overrides` (L764), `/api/config/parsed` (L771), `/api/clients` (L876), `/api/scripts/list` (L786), `/api/scripts/manifest` (L810), and `/api/scripts/{platform}/{filename}` (L869) do **not** currently require `require_key` because on-prem deployments sit on an isolated `169.253.1.0/24` NIC.
   - Add `dependencies=[Depends(require_key)]` to those client-facing `/api/*` routes (leaving `/api/health` minimal or gated as needed). Because `_key_ok()` automatically returns `True` when `_on_sim_segment(remote_host)` is true (`169.253.1.0/24`), existing on-prem Linux/Windows/T3 VMs remain 100% key-free and backward-compatible, while off-segment / internet callers must present `x-client-key` or `?api_key=`.
   - **CRITICAL Reverse-Proxy Security Pitfall:** `_admin_refusal()` checks `_is_loopback(request.client.host)` and `_host_name(host) in _LOOPBACK_NAMES` (`127.0.0.1`, `localhost`, `::1`). When running behind a local reverse proxy (Caddy/Nginx on `127.0.0.1` forwarding to `:8080`), the TCP peer **is** `127.0.0.1`. Ensure the proxy preserves the external `Host` header (so `_host_name(host) not in _LOOPBACK_NAMES` still refuses with `403`) **and** block all operator paths (`/`, `/status`, `/config`, `/simulate/*`, `/api/commands`, `/api/clients/*/control`, `/api/inbox/ack`, `/sim/api/*`) at the proxy layer as defense-in-depth.
6. **Secret-Safe Key Delivery (URL Fragment):**
   - Provision drones with `https://<spoke-domain>/drone#host=<hostname>&platform=<android|ios>&key=<client_api_key>`.
   - URL fragments (`#...`) are **never sent to the server** in HTTP requests, never appear in reverse-proxy access logs, and never leak in `Referer` headers.
   - On startup, `drone.js` reads `location.hash`, strips it from the address bar via `history.replaceState(null, "", location.pathname)`, stores `{host, platform, key}` in `sessionStorage`/`localStorage` (for reload resilience), and sends `x-client-key: <key>` on `fetch()` calls and `?api_key=<key>` over `wss://` on `/ws/client`. *(Note: `localStorage` survives reboot in Safari/kiosk browsers; if avoiding persistent key storage on disk is desired for high-security labs, keep it in `sessionStorage` + kiosk Start URL fragment so it stays in the MDM/kiosk config.)*

### 3.2 `lm-spoke/src/sim_quota_engine.py`

1. **Restrict mobile drones to traffic-only sims in `_client_supports_sim` (L1149):**
   - Define `_MOBILE_PLATFORMS = {"android", "ios", "mobile"}` and `_MOBILE_ALLOWED_SIMS = {"www_traffic", "www_discover", "download", "iperf", "ping_test", "collab", "speedtest"}` (or check `SIM_META[sim_id]["category"] == "traffic"`).
   - When `platform in _MOBILE_PLATFORMS`, return `False` for any sim outside `_MOBILE_ALLOWED_SIMS` (so `dns_fail`, `dns_latency`, `dhcp_fail`, `assoc_fail`, `auth_fail`, `ssidpw_fail`, `mac_auth_fail`, `port_flap`, `rogue_dns`, `rogue_dns_burst`, `client_offline` never get assigned to a phone).
2. **Exclude mobile drones from SSID placement in `_reconcile_weighted` (L1688):**
   - Skip clients where `str(c.get("platform") or "").lower() in _MOBILE_PLATFORMS` before computing or writing `wsite` / `ssid` / `ssidpw` / `ssid_auth` overrides. Android and iOS manage their own Wi-Fi association.

---

## 4. Mobile Drone Client Spec (`clients/mobile/`)

Create `clients/mobile/` with:
- `drone.html` — minimal pitch-black (`#000000`) AMOLED-friendly status page (prevents screen burn-in on phones such as Galaxy S20 when kept awake). Displays only hostname, platform, WS connection state, current active sim, iteration count, and compact rolling status lines. Loads `drone.js` without inline scripts or inline `on*=` handlers.
- `sw.js` — Service Worker caching `drone.html` + `drone.js` (when served over HTTPS) using network-first with cache fallback, so if a phone reboots and opens Safari/Chrome 5–10s before Wi-Fi DHCP finishes, the drone page still loads and polls `/api/kill-switch` until online.
- `drone.js` — self-contained ES module implementing:
  1. **Bootstrapping & Wake Lock:**
     - Parses `#host=...&platform=...&key=...` (falling back to persisted config if reloaded without hash).
     - Acquires `navigator.wakeLock.request("screen")` and re-acquires on `visibilitychange`.
     - Waits cleanly in a backoff loop until `/api/kill-switch` responds (handling post-reboot Wi-Fi bring-up).
  2. **WebSocket C2 (`/ws/client`):**
     - Connects to `ws(s)://<origin>/ws/client?hostname=<host>&platform=<platform>&api_key=<key>` with exponential backoff (1s → 30s, matching `clients/linux/agent.sh`).
     - Handles server frames:
       - `commands`: `kill_switch`, `restart_sim` (reloads config / restarts sim loop), `update_now` (re-checks manifest & reloads page if assets changed), `debug_mode` (streams buffered log lines as `{"type":"debug_log","payload":{"lines":[...],"level":...}}` until deadline/off).
       - `throttle`: adjusts status beacon cadence (`5..300s`, ±15% jitter).
     - Sends `status` beacons matching `client_registry.apply_status`:
       ```json
       {
         "hostname": "<host>",
         "simulation_id": "Auto",
         "platform": "android",
         "iteration": 12,
         "connected_ssid": "",
         "ip": "",
         "gateway_reachable": true,
         "active_simulations": ["www_traffic"],
         "errors": [],
         "adapters": [{"name": "wlan0", "mac": "", "media_type": "wireless", "is_default_route": true}],
         "config": {}
       }
       ```
       *(Note: `adapters` declaring `media_type: "wireless"` keeps `sim_quota_engine._media_ok` accurate.)*
  3. **Config, Overrides & Manifest Hot-Reload Loop (60s cadence):**
     - Fetches `/api/scripts/manifest?platform=mobile` (`x-client-key` header) and compares `drone.html` / `drone.js` / `sw.js` / `websites.txt` / `downloads.txt` / `www_discover_websites.txt` SHA-256 hashes against cached values; updates target lists in-memory immediately and calls `location.reload()` when code assets change.
     - Fetches `/api/config?hostname=<host>` and parses the rendered INI sections (`[simulation]`, `[ambient_weights]`, `[<username>]` overrides, `[s0..s9]` fallback when `web_server=off`).
     - Implements the exact same two-step ambient selection model as `clients/linux/simulation.sh` (`ambient_pct` level roll + weighted pick over `[ambient_weights]` / `randomizable_sims`), filtered strictly to browser-capable sims (`www_traffic`, `www_discover`, `download`, `speedtest` — plus mapping `iperf` → `speedtest` if desired when `iperf` is active in ambient pool).
     - Respects `kill_switch` (`[simulation]` + live `/api/kill-switch`) and `sim_load`.
  4. **Traffic Simulation Workers (Browser-Native):**
     - `www_traffic` & `www_discover`: reads `websites.txt` / `www_discover_websites.txt` fetched from `/api/scripts/mobile/...`; filters out plain `http://` URLs if `location.protocol === "https:"` (preventing mixed-content browser errors); fires `fetch(url, { mode: "no-cors", cache: "no-store", signal: AbortSignal.timeout(15000) })` with realistic staggered pacing (`_rsleep` equivalent).
     - `download`: reads `downloads.txt`, picks an HTTPS URL, streams `resp.body.getReader()` and discards chunks immediately (zero disk/flash write, zero RAM accumulation), bounded by a configurable byte/time cap (`AbortController` at e.g. 60s or 50 MB) so mobile radios generate realistic bursts without wedging.
     - `speedtest` (or `iperf` fallback): runs sequential/parallel chunked `GET /sim/speedtest/down` and `POST /sim/speedtest/up` against the spoke (or a configurable CORS-enabled HTTPS target) and logs measured Mbps in status/debug logs.
- `VERSION` — bot-managed version file (do not manually bump in PRs; match repo convention).

---

## 5. Azure Cloud-Hosted Spoke Deployment

Hosting the `cs` spoke in Azure enables pure outbound HTTPS/WSS C2 from any Wi-Fi network:

1. **Deployment shape:** Run `lm-spoke` (in hub mode connecting outbound over WSS `:443` to `LM-HUB`, or `--standalone`) on an Azure VM / Container App behind a TLS reverse proxy (e.g., Caddy with automatic Let's Encrypt cert or Azure Container Apps ingress).
2. **Reverse-proxy allowlist (mandatory):**
   - **Allow** only: `/drone`, `/drone/sw.js`, `/ws/client`, `/api/config`, `/api/status`, `/api/kill-switch`, `/api/scripts/*`, `/sim/speedtest/*`.
   - **Deny (`403` / `404`)** all operator/admin surfaces at the proxy: `/`, `/status`, `/config`, `/simulate/*`, `/api/commands`, `/api/clients*`, `/api/inbox*`, `/api/client/key`, `/sim/api/*`, `/static/*`.
   - Configure WebSocket upgrades (`Connection: Upgrade`, `Upgrade: websocket`) and idle read timeouts `>= 120s` (spoke sends WS pings every 20–30s).
3. **Mixed-content & TLS considerations:**
   - When `/drone` is served over `https://`, browsers block plain `http://` sub-requests from `downloads.txt` / `websites.txt`. Ensure the lists served to `mobile` prioritize `https://` targets (and have `drone.js` skip `http://` entries when `location.protocol === "https:"` rather than throwing noisy unhandled rejections).

---

## 6. Device Provisioning & Unattended Reboot Setup

### Android (Unrooted — e.g. Samsung Galaxy S20 `SM-G981U`)
1. **Phone OS settings (one-time per device):**
   - *Settings → Lock screen → Screen lock type:* **None** (required so Android launches the home/kiosk app automatically on reboot without waiting for a PIN).
   - *Settings → Connections → Wi-Fi:* join target lab SSID with **Auto reconnect** enabled.
   - *Settings → Battery → Background usage limits / App battery:* set kiosk app to **Unrestricted**.
   - *Settings → Battery → Protect battery:* **On** (caps charge at 85% for 24/7 USB-C power).
   - *Settings → Device care → Auto optimization → Auto restart:* optional scheduled OS reboots (since unrooted Android apps cannot invoke `reboot`).
2. **Kiosk launcher (pick one):**
   - **Fastest (zero build):** Install **Fully Kiosk Browser** (or similar Android kiosk browser), set Start URL to `https://<spoke>/drone#host=<drone-name>&platform=android&key=<key>`, enable **Auto-Reload on Connection Restored**, **Keep Screen On**, and **Set as Default Home / Launcher App** (plus Launch on Boot).
   - **Self-signed minimal WebView APK (`$0`, never expires):** A ~60-line Kotlin `LAUNCHER` / `HOME` + `BOOT_COMPLETED` WebView shell pointing to `/drone` with `Settings.canDrawOverlays` / `WAKE_LOCK` and auto-retry on `onReceivedError`.
3. **Host-side ADB helper (`clients/mobile/bootstrap_android.sh`, optional convenience):**
   - Disables Phantom Process Killer over USB (`adb shell settings put global settings_enable_monitor_phantom_procs false` on Android 12+), disables screen timeout/lock animations if desired, and installs the kiosk APK.

### iOS (Unrooted, `$0`)
1. **One-time Supervision via Apple Configurator 2 (macOS):**
   - Connect iPhone via USB, **Prepare** as Supervised (erases device once), keep **Passcode = Off**.
   - Install a generated `.mobileconfig` containing:
     - **Wi-Fi payload** (SSID, credentials, Auto-Join = True).
     - **App Lock (`com.apple.app.lock` / Supervised Single App Mode)** locked either to:
       - A free App Store kiosk browser (`Kiosk Pro Lite` or similar) configured with Start URL `https://<spoke>/drone#host=<drone-name>&platform=ios&key=<key>` + auto-reload on boot/network restore, **or**
       - Built-in **Safari** (`com.apple.mobilesafari`) with the `/drone` URL opened before locking (relies on `sw.js` HTTPS Service Worker to wait out the ~5–10s post-boot Wi-Fi DHCP window).
2. **Profile generator (`clients/mobile/gen_ios_profile.py`):**
   - CLI helper taking `--ssid`, `--psk` (or `--eap`), `--bundle-id`, `--url` and emitting an unsigned/signed `.mobileconfig` XML plist ready for `cfgutil install-profile` (Apple Configurator CLI) or MDM push. Never commit generated `.mobileconfig` files containing real SSID passphrases or `client_api_key` values.

---

## 7. Phase 2 Optional Upgrade Paths (Only If Browser Capabilities Aren't Enough)

If later experiments require **raw UDP (`collab.py`), ICMP `ping`, bundled `iperf3`, live Wi-Fi BSSID/RSSI telemetry (`WifiManager`), or screen-OFF execution on Android**, upgrade without changing the GitHub hot-update model:

### Option 2A: Compile-Once Thin Native Shell + Hot-Loaded `clients/mobile/*.js`
- Build a minimal native shell (Android Kotlin `BOOT_COMPLETED` `ForegroundService` + `WifiLock` at `$0`, or Flutter for Android + iOS if a `$99/yr` Apple Developer cert is later adopted) exposing a small JS bridge (`httpFetch`, `downloadDiscard`, `webViewLoad`, `udpSend`, `icmpPing`, `wifiInfo`, `wsConnect`) to `QuickJS` (Android) / `JavaScriptCore` (iOS).
- The native app syncs `clients/mobile/*.js` via `/api/scripts/manifest?platform=mobile` and hot-reloads JS on changes—preserving **zero app rebuilds** whenever simulation scripts change.

### Option 2B: Unrooted Android Termux CLI (`clients/android/`)
- For Android-only raw CLI testing (`curl`, `wget`, `iperf3`, `ping`, `dig`, `collab.py`) without writing Kotlin: sideload F-Droid `Termux` + `Termux:Boot` + `Termux:API`, store `client_api_key` in `0600` `$HOME/client-sim/client.env`, disable Phantom Process Killer over ADB, and launch via `~/.termux/boot/start-sim.sh`.

---

## 8. Coding Agent Handoff Checklist & Verification Plan

### Ordered Implementation Tasks
1. **Backend platform, manifest, and auth hardening (`lm-spoke/src/client_api.py`):**
   - Add `"mobile"` to `_VALID_PLATFORMS` and `_CROSS_PLATFORM_FILES`.
   - Include `.js`, `.html`, `.css` in `api_scripts_manifest`.
   - Gate `/api/config`, `/api/config/overrides`, `/api/config/parsed`, `/api/status`, `/api/kill-switch`, `/api/clients`, `/api/scripts/*` with `Depends(require_key)` (confirming `_on_sim_segment` `169.253.1.0/24` continues to pass without a key).
   - Verify `_admin_refusal` rejects non-loopback `Host` headers even when TCP peer is `127.0.0.1` (reverse-proxy scenario).
   - Add `GET /drone`, `GET /drone/sw.js`, `GET /sim/speedtest/down`, and `POST /sim/speedtest/up`.
2. **Quota engine guards (`lm-spoke/src/sim_quota_engine.py`):**
   - Restrict `_client_supports_sim` for `platform in {"android", "ios", "mobile"}` to traffic sims only.
   - Skip mobile platforms in `_reconcile_weighted` so Wi-Fi/SSID overrides are never pushed to phones.
3. **Mobile drone frontend (`clients/mobile/`):**
   - Create `clients/mobile/drone.html`, `clients/mobile/drone.js`, `clients/mobile/sw.js`, and `clients/mobile/gen_ios_profile.py` (following plain-JS rules in `AGENTS.md`: no `escapeHtml(`, no inline `on*=`, no `window.x =` globals, `//` comment on every JS function).
4. **Tests (`lm-spoke/tests/test_mobile_drone.py`):**
   - `_VALID_PLATFORMS` includes `"mobile"` and `_CROSS_PLATFORM_FILES["mobile"]` serves `websites.txt`, `downloads.txt`, `www_discover_websites.txt`.
   - `api_scripts_manifest(platform="mobile")` hashes `.js` / `.html` / `.txt` files.
   - `require_key` enforces `x-client-key` / `?api_key=` for off-segment callers on `/api/config`, `/api/status`, `/api/kill-switch`, `/api/clients`, `/api/scripts/*`, `/sim/speedtest/*`, while `169.253.1.0/24` callers continue to succeed without a key.
   - `_admin_refusal` returns `403` when TCP peer is `127.0.0.1` but `Host` is a public domain (simulating an Azure reverse proxy).
   - `SimQuotaEngine._client_supports_sim` returns `True` for `www_traffic` / `download` / `www_discover` and `False` for `dns_fail` / `assoc_fail` / `port_flap` / `auth_fail` on `platform="android"` and `platform="ios"`.
   - `SimQuotaEngine._reconcile_weighted` does not write `wsite`/`ssid` overrides onto `android` / `ios` clients.
   - `GET /drone`, `GET /drone/sw.js`, `GET /sim/speedtest/down`, and `POST /sim/speedtest/up` behave as specified (including size caps and `Cache-Control: no-store`).
5. **Docs:**
   - Update `cs/docs/cs.md` (and canonical `lm/docs/cs.md` in its own PR per rule 2.3) with the new routes and `mobile` platform once implemented.

### Verification Commands
Run from `/Users/lbockenstedt/vscode/cs`:
```bash
# Targeted mobile drone tests
cd lm-spoke && ../venv/bin/pytest tests/test_mobile_drone.py -v

# Full spoke test suite (single pytest process per component — see AGENTS.md)
cd lm-spoke && ../venv/bin/pytest

# Full fleet smoke & rule checks (must pass before push to dev)
../lm/.github/scripts/smoke.sh
```

### Guardrails for the Implementing Agent
- Follow `cs/AGENTS.md`: work on `dev`, never hand-edit `VERSION`, never commit secrets/keys/real `.mobileconfig` outputs, keep changes within one repo per PR, write a clear `Intent & Problem Statement` in the PR, and run `smoke.sh` + both review panels before pushing.
