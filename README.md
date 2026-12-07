# lws-monitor

Health and sync monitor for **beldexd** and **beldex-lws** (the light wallet server in
[`Beldex-Coin/beldex`](https://github.com/Beldex-Coin/beldex/tree/lws-implementation/src/lws), branch
`lws-implementation`). It posts to **Slack** when a service is **down** or **not synced**, and again when it recovers.

- One Python file, standard library only (Python 3.8+). Nothing to `pip install`.
- Read-only: it only calls status and query endpoints, never anything that changes state.
- Runs every minute from a systemd timer, or in a loop.

---

## How it works

Every run does three things:

1. **Gets the reference height** from the Beldex explorer (`https://explorer.beldex.io/api/networkinfo` → `data.height`).
2. **Checks each service**, both on the **internal** address (same host or private network) and on the **public**
   URLs that wallets use, and compares every height it finds with the explorer.
3. **Decides whether to alert.** It keeps a small state file, so Slack gets one message when something breaks,
   a reminder while it stays broken, and one message when it's fixed.

```
                       explorer.beldex.io  (reference height)
                                 │
          ┌──────────────────────┼───────────────────────────┐
          ▼                      ▼                           ▼
  internal beldexd        internal beldex-lws        public LWS servers (1..n)
  get_info                /daemon_status             /daemon_status
  127.0.0.1:19091         /get_address_info          /get_address_info + TLS cert
          │                      │                           │
          └──────────────► lws_monitor.py ◄──────────────────┘
                                 │
                                 ▼
                         Slack incoming webhook
```

### "Not synced" rule

Any height more than **`MAX_BLOCK_LAG` blocks (default 5) behind the explorer** counts as not synced.
Five blocks (about 2.5 minutes at Beldex's ~30 s block time) gives room for normal propagation delay, so a node that's
a block or two behind for a moment doesn't trigger an alert.

If the explorer itself can't be reached, the height checks are **skipped** for that run (no false "not synced"),
and an `explorer` alert tells you the reference is missing.

> Why not use `/daemon_status`'s `state`? In beldex-lws, `daemon_status` computes `target_height - height` with
> unsigned integers. Once a node is synced its `height` is often above `target_height`, the subtraction wraps around,
> and a healthy node is reported as `synchronizing`. The monitor only uses the raw heights from that endpoint.

### Internal vs public

| | Tells you |
|---|---|
| **Internal** (`BELDEXD_RPC_URL`, `LWS_URL`) | whether beldexd and the LWS themselves are running and synced |
| **Public** (`LWS_PUBLIC_URL`, `BELDEXD_PUBLIC_URL`) | whether wallets can actually reach them from the internet |

If internal is green and public is red, the problem is in DNS, the reverse proxy, the firewall or the TLS
certificate, not in beldexd or the LWS. Public checks always verify TLS; `INSECURE_TLS` only applies to internal URLs.

---

## Checks

🔴 = **DOWN** alert (red) · 🟠 = **NOT SYNCED** alert (orange)

### Internal

| Check | Source | Fires when | |
|---|---|---|---|
| `beldexd_down` | beldexd `get_info` | RPC unreachable, status ≠ `OK`, or offline | 🔴 |
| `beldexd_peers` | beldexd `get_info` | 0 incoming and 0 outgoing peers | 🔴 |
| `beldexd_synced` | beldexd `get_info` | height behind explorer by more than `MAX_BLOCK_LAG` | 🟠 |
| `beldexd_stalled` | beldexd `get_info` | height unchanged for `STALL_MINUTES` | 🟠 |
| `lws_down` | LWS `/daemon_status` | LWS REST server unreachable | 🔴 |
| `lws_daemon_link` | LWS `/daemon_status` | LWS is up but can't query beldexd (wrong `--daemon`, daemon down) | 🔴 |
| `lws_synced` | LWS `/get_address_info` ¹ | LWS chain tip behind explorer by more than `MAX_BLOCK_LAG` | 🟠 |
| `lws_stalled` | LWS `/get_address_info` ¹ | LWS chain tip unchanged for `STALL_MINUTES` | 🟠 |
| `lws_scan_lag` | LWS `/get_address_info` ¹ | monitor account's scan behind the LWS tip by more than `LWS_SCAN_MAX_LAG` | 🟠 |
| `lws_accounts_lag` | LWS admin `/list_accounts` ² | any active account behind explorer by more than `ACCOUNTS_MAX_LAG` | 🟠 |

### Public (checked per server)

| Check | Source | Fires when | |
|---|---|---|---|
| `lws_public_down:<host>` | `/daemon_status` | unreachable, or not HTTP 200 | 🔴 |
| `lws_public_daemon:<host>` | `/daemon_status` | that server's beldexd behind explorer, or has no peers | 🟠 |
| `lws_public_wallet_api:<host>` | `/get_address_info` ¹ | wallet API call fails | 🔴 |
| `lws_public_synced:<host>` | `/get_address_info` ¹ | that server's LWS tip behind explorer | 🟠 |
| `lws_public_cert:<host>` | TLS handshake | certificate invalid, or expires within `CERT_WARN_DAYS` | 🔴 |
| `beldexd_public_down` / `_synced` / `_cert` | `BELDEXD_PUBLIC_URL` | same as above, for a public beldexd RPC | 🔴 / 🟠 |
| `explorer` | explorer API | reference height unavailable (sync checks skipped) | 🟠 |

¹ Needs the [monitor account](#monitor-account). ² Optional, needs an admin key.

---

## Install

On the LWS host (or any Linux box with systemd and Python 3.8+):

```bash
git clone git@github.com:TechGoku/lws-monitor.git && cd lws-monitor

sudo mkdir -p /opt/lws-monitor
sudo cp lws_monitor.py /opt/lws-monitor/

sudo install -m 600 lws-monitor.env.example /etc/lws-monitor.env
sudo nano /etc/lws-monitor.env          # set SLACK_WEBHOOK_URL and your URLs

python3 /opt/lws-monitor/lws_monitor.py -c /etc/lws-monitor.env --test-alert   # Slack test message
python3 /opt/lws-monitor/lws_monitor.py -c /etc/lws-monitor.env --status       # see every check

sudo cp lws-monitor.service lws-monitor.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lws-monitor.timer
```

The service loads `/etc/lws-monitor.env` with `EnvironmentFile=` (systemd reads it as root, so `chmod 600` is fine) and
runs the check as an unprivileged `DynamicUser`. State is kept in `/var/lib/lws-monitor/state.json`.

Check that it's running:

```bash
systemctl list-timers lws-monitor.timer
journalctl -u lws-monitor.service -n 50
```

**Tip:** run a second copy on a **different machine** with only the public URLs set. A monitor on the LWS host can't
tell you when that whole machine goes offline.

---

## Usage

```bash
lws_monitor.py -c CONFIG              # run all checks once and alert if needed (what the timer does)
lws_monitor.py -c CONFIG --status     # print every check, send nothing; exit code 2 if any check fails
lws_monitor.py -c CONFIG --test-alert # post a test message to Slack
lws_monitor.py -c CONFIG --loop 60    # no systemd: run forever, every 60 s
```

Example `--status` output:

```
OK   explorer         explorer height 5,991,042
OK   lws_public_down:lwsapi.rpcnode.stream https://lwsapi.rpcnode.stream ok
OK   lws_public_daemon:lwsapi.rpcnode.stream lwsapi.rpcnode.stream beldexd at 5,991,042, explorer at 5,991,042, behind by 0 (max 5)
OK   lws_public_down:lwsapi.beldex.io https://lwsapi.beldex.io ok
OK   lws_public_daemon:lwsapi.beldex.io lwsapi.beldex.io beldexd at 5,991,042, explorer at 5,991,042, behind by 0 (max 5)
OK   lws_public_cert:lwsapi.rpcnode.stream TLS certificate for lwsapi.rpcnode.stream expires in 77 days (warn at 14)
OK   lws_public_cert:lwsapi.beldex.io TLS certificate for lwsapi.beldex.io expires in 61 days (warn at 14)
```

---

## Configuration

All settings live in one `KEY=VALUE` file; start from [`lws-monitor.env.example`](lws-monitor.env.example).
Keep comments on their own lines (systemd's `EnvironmentFile` doesn't allow trailing comments).
Environment variables override the file.

| Setting | Default | Meaning |
|---|---|---|
| `LWS_NAME` | hostname | Name shown in alert titles |
| `EXPLORER_URL` | `https://explorer.beldex.io` | Reference height source (`/api/networkinfo`) |
| `MAX_BLOCK_LAG` | `5` | Blocks behind the explorer before "not synced" |
| `BELDEXD_RPC_URL` | `http://127.0.0.1:19091` | Internal beldexd JSON-RPC (testnet 29091, devnet 39091); empty = skip |
| `LWS_URL` | `https://127.0.0.1:8443` | Internal LWS `--rest-server`; empty = skip |
| `INSECURE_TLS` | `0` | `1` = accept a self-signed certificate on internal URLs only |
| `LWS_MONITOR_ADDRESS` / `LWS_MONITOR_VIEW_KEY` | – | [Monitor account](#monitor-account) for LWS sync checks |
| `LWS_SCAN_MAX_LAG` | `20` | Monitor account scan vs LWS tip |
| `LWS_ADMIN_URL` / `LWS_ADMIN_AUTH` | – | Optional `--admin-rest-server` URL and admin account view key |
| `ACCOUNTS_MAX_LAG` | `0` (off) | Alert if any active account is this far behind |
| `LWS_PUBLIC_URL` | – | Public LWS URLs, comma-separated; each is checked separately |
| `BELDEXD_PUBLIC_URL` | – | Public beldexd RPC URL |
| `CERT_WARN_DAYS` | `14` | Certificate expiry warning; `0` = off |
| `STALL_MINUTES` | `10` | Height not moving for this long = stalled; `0` = off |
| `SLACK_WEBHOOK_URL` | – | **Required.** Slack incoming webhook |
| `SLACK_MENTION` | – | Pinged on red/orange alerts: `<!channel>`, `<!here>`, `<@U…>`, `<!subteam^S…>` |
| `LWS_DASHBOARD_URL` | – | Adds an "Open dashboard" button to alerts |
| `FAIL_THRESHOLD` | `2` | Consecutive failed runs before alerting (stops one-off blips) |
| `REPEAT_MINUTES` | `30` | Re-post while still failing; `0` = alert once |
| `STATE_FILE` | `/var/lib/lws-monitor/state.json` | Alert state between runs |

### Monitor account

beldex-lws has no health endpoint that reports its own synced height. The only place it's exposed is
`get_address_info` (`blockchain_height` = the last block the LWS has stored), which needs a wallet. So:

1. Create a **new, empty** Beldex wallet just for monitoring.
2. Register it on each LWS: `/login` with `"create_account": true`, or `beldex-lws-admin add_account`.
3. Put its address and **view key** in `LWS_MONITOR_ADDRESS` and `LWS_MONITOR_VIEW_KEY`.

A view key can only reveal incoming funds, and the wallet is empty, so nothing of value is exposed.
Without it, you still get every beldexd check and the "LWS is up" checks, but not `lws_synced` / `lws_public_synced`.

---

## Slack

### Setup

1. <https://api.slack.com/apps> → **Create New App** → **From scratch** → pick your workspace.
2. **Incoming Webhooks** → turn on → **Add New Webhook to Workspace** → choose the channel (e.g. `#lws-alerts`).
3. Put the URL in `SLACK_WEBHOOK_URL` and run `--test-alert`.

Only the webhook URL is needed: no bot token, scopes or channel ID. Treat it as a secret, since anyone who has it can
post to that channel. Don't use a personal `xoxp-` token: it acts as your whole account and expires.

### What alerts look like

| Colour | Title | When |
|---|---|---|
| 🔴 red | `DOWN — <name>` | a service, URL, certificate or the LWS→beldexd link is broken |
| 🟠 orange | `NOT SYNCED — <name>` | something is behind the explorer or has stalled |
| 🟢 green | `RECOVERED — <name>` | a failing check passes again |
| 🔵 blue | `beldex monitor test` | `--test-alert` |

Each message lists the failing checks with details, then the explorer height, beldexd height, LWS tip and each
public server's heights as fields, plus the host and time.

### Alert timing

- A check must fail `FAIL_THRESHOLD` runs in a row (default 2, about 2 minutes) before Slack hears about it.
- While it keeps failing, a reminder is posted every `REPEAT_MINUTES` (default 30).
- When it passes again, one RECOVERED message is posted.

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `lws_down` but the LWS process is running | wrong `LWS_URL` scheme/port; LWS defaults to `https://0.0.0.0:8443`. Use `INSECURE_TLS=1` for a self-signed certificate |
| `lws_daemon_link` failing | LWS's `--daemon` points at the wrong beldexd, or beldexd RPC is down |
| internal OK, `lws_public_down` failing | DNS, reverse proxy, firewall or certificate on the public side |
| `explorer` failing | explorer.beldex.io is down or unreachable from this host; sync checks are skipped until it's back |
| `lws_public_synced` failing but `lws_public_daemon` OK | the LWS scanner has fallen behind its own beldexd: check the LWS logs |
| no Slack messages | run `--test-alert`; check `journalctl -u lws-monitor.service` for `[notify] slack:` errors |

---

## Files

| File | Purpose |
|---|---|
| `lws_monitor.py` | the monitor |
| `lws-monitor.env.example` | config template; copy to `/etc/lws-monitor.env` |
| `lws-monitor.service` | systemd one-shot service that runs one check |
| `lws-monitor.timer` | systemd timer: every 60 s |

Your real config (`lws-monitor.env`) is git-ignored because it holds the Slack webhook.
