#!/usr/bin/env python3
"""Slack watchdog for beldexd + beldex-lws (Beldex-Coin/beldex, branch lws-implementation).

Reference height: the Beldex explorer ({EXPLORER_URL}/api/networkinfo -> data.height).
Anything more than MAX_BLOCK_LAG blocks (default 5) behind the explorer counts as NOT SYNCED;
the slack absorbs normal propagation delay between nodes.

internal (same host / private network)
  beldexd_down           beldexd RPC (get_info) unreachable or status != OK
  beldexd_peers          beldexd has no peers
  beldexd_synced         beldexd height behind explorer by > MAX_BLOCK_LAG
  beldexd_stalled        beldexd height unchanged for STALL_MINUTES
  lws_down               LWS /daemon_status unreachable
  lws_daemon_link        LWS is up but its call to beldexd fails (wrong --daemon, daemon down)
  lws_synced             LWS chain tip behind explorer by > MAX_BLOCK_LAG         (monitor account)
  lws_stalled            LWS chain tip unchanged for STALL_MINUTES                (monitor account)
  lws_scan_lag           monitor account scan behind LWS tip by > LWS_SCAN_MAX_LAG (monitor account)
  lws_accounts_lag       any active account behind explorer by > ACCOUNTS_MAX_LAG (admin, optional)

public (what wallets reach from the internet; TLS always verified). LWS_PUBLIC_URL may list several servers.
  beldexd_public_down    BELDEXD_PUBLIC_URL get_info fails
  beldexd_public_synced  public beldexd behind explorer by > MAX_BLOCK_LAG
  lws_public_down        LWS /daemon_status unreachable or not 200 (DNS, proxy, firewall, LWS->beldexd)
  lws_public_daemon      that LWS's beldexd behind explorer by > MAX_BLOCK_LAG, or no peers
  lws_public_wallet_api  get_address_info for the monitor account fails            (monitor account)
  lws_public_synced      that LWS's chain tip behind explorer by > MAX_BLOCK_LAG   (monitor account)
  *_public_cert          TLS certificate invalid or expiring within CERT_WARN_DAYS

Monitor account (LWS_MONITOR_ADDRESS + LWS_MONITOR_VIEW_KEY): any wallet registered on the LWS, ideally a
dedicated empty one. It is the only way this LWS exposes its own synced height.

Alerts go to Slack (incoming webhook). They fire after FAIL_THRESHOLD consecutive failures, repeat every
REPEAT_MINUTES while still failing, and a RECOVERED message is posted when a check passes again.

Python 3.8+, standard library only.
"""
import argparse
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


# ---------------------------------------------------------------- config
def load_env_file(path):
    """KEY=VALUE lines; values already in the environment win."""
    if not path or not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.split(" #", 1)[0]
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def cfg(key, default=""):
    return os.environ.get(key, default)


def cfg_int(key, default):
    try:
        return int(os.environ.get(key, default))
    except ValueError:
        return default


# ---------------------------------------------------------------- http
TIMEOUT = 10


def http_json(url, method="GET", body=None, insecure=False):
    """Returns (status_code, parsed_json_or_None, error_string_or_None)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "lws-monitor/1.0")
    ctx = None
    if url.startswith("https://") and insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as r:
            raw = r.read()
            code = r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read(), e.code
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        return None, None, str(getattr(e, "reason", e))
    try:
        return code, json.loads(raw or b"null"), None
    except ValueError:
        return code, None, None


# ---------------------------------------------------------------- checks
def insecure_local():
    """INSECURE_TLS only ever applies to the internal URLs; public URLs always verify certificates."""
    return cfg("INSECURE_TLS", "0").lower() in ("1", "true", "yes")


def get_info(base, insecure=False):
    """beldexd get_info -> (result_dict, error)."""
    code, body, err = http_json(f"{base}/json_rpc", "POST", {"jsonrpc": "2.0", "id": "0", "method": "get_info"}, insecure=insecure)
    if err:
        return None, err
    r = body.get("result") if isinstance(body, dict) else None
    if code != 200 or not isinstance(r, dict):
        return None, f"HTTP {code}: {(body or {}).get('error') if isinstance(body, dict) else body}"
    return r, None


def stall(state, key, value, minutes):
    """Minutes since `value` last changed (tracked in state)."""
    now = time.time()
    s = state.setdefault("tips", {}).setdefault(key, {})
    if s.get("v") != value:
        s.update(v=value, t=now)
    return (now - s["t"]) / 60


def explorer_height():
    """Chain height (block count) from the explorer -> (height, error)."""
    url = cfg("EXPLORER_URL", "https://explorer.beldex.io").rstrip("/")
    code, body, err = http_json(f"{url}/api/networkinfo")
    if err:
        return None, f"{url} unreachable: {err}"
    try:
        h = int(body["data"]["height"])
        if h <= 0:
            raise ValueError
        return h, None
    except (TypeError, KeyError, ValueError):
        return None, f"{url}/api/networkinfo returned HTTP {code} without a height"


def behind(exp, height, is_tip=False):
    """Blocks `height` is behind the explorer. daemon height = block count; LWS tip = last block index."""
    return max(0, (exp - 1 if is_tip else exp) - height)


def sync_result(name, height, exp, is_tip=False):
    mx = cfg_int("MAX_BLOCK_LAG", 5)
    lag = behind(exp, height, is_tip)
    return (lag <= mx, f"{name} at {height:,}, explorer at {exp:,}, behind by {lag} (max {mx})")


def lws_tip(base, insecure=False):
    """Monitor account get_address_info -> (body, error)."""
    addr, vk = cfg("LWS_MONITOR_ADDRESS"), cfg("LWS_MONITOR_VIEW_KEY")
    code, body, err = http_json(f"{base}/get_address_info", "POST", {"address": addr, "view_key": vk}, insecure=insecure)
    if err or code != 200 or not isinstance(body, dict) or "blockchain_height" not in body:
        return None, err or f"HTTP {code} {body if isinstance(body, dict) else ''}".strip()
    return body, None


def run_internal(state, res, info, exp):
    d_url = cfg("BELDEXD_RPC_URL", "http://127.0.0.1:19091").rstrip("/")
    lws = cfg("LWS_URL", "https://127.0.0.1:8443").rstrip("/")
    stall_min = cfg_int("STALL_MINUTES", 10)
    insecure = insecure_local()

    # ---------------- beldexd
    if d_url:
        r, err = get_info(d_url, insecure)
        if err:
            res["beldexd_down"] = (False, f"beldexd RPC {d_url} failed: {err}")
        else:
            st = r.get("status", "OK")
            res["beldexd_down"] = (st == "OK" and not r.get("offline"), f"beldexd status '{st}'" + (" (offline)" if r.get("offline") else ""))
            h = r.get("height", 0)
            out_c, in_c = r.get("outgoing_connections_count", 0), r.get("incoming_connections_count", 0)
            info.update(daemon_height=h, peers=(out_c, in_c))
            res["beldexd_peers"] = (out_c + in_c > 0, f"beldexd has {out_c} outgoing / {in_c} incoming peers")
            if exp:
                res["beldexd_synced"] = sync_result("beldexd", h, exp)
            if stall_min > 0:
                idle = stall(state, "beldexd", h, stall_min)
                res["beldexd_stalled"] = (idle < stall_min, f"beldexd height {h:,} unchanged for {idle:.0f} min (limit {stall_min})")

    # ---------------- beldex-lws
    if not lws:
        return
    code, body, err = http_json(f"{lws}/daemon_status", "POST", {}, insecure=insecure)
    if err:
        res["lws_down"] = (False, f"LWS {lws} unreachable: {err}")
        return
    res["lws_down"] = (True, f"LWS responding (HTTP {code})")
    res["lws_daemon_link"] = (code == 200 and isinstance(body, dict) and "height" in body,
                              f"LWS daemon_status HTTP {code}" + ("" if code == 200 else " — LWS can't query beldexd, check its --daemon setting"))

    tip = None
    if cfg("LWS_MONITOR_ADDRESS") and cfg("LWS_MONITOR_VIEW_KEY"):
        body, err = lws_tip(lws, insecure)
        if err:
            res["lws_synced"] = (False, f"get_address_info for monitor account failed: {err}")
        else:
            tip, scanned = int(body["blockchain_height"]), int(body.get("scanned_block_height", 0))
            info.update(lws_tip=tip, monitor_scanned=scanned)
            if exp:
                res["lws_synced"] = sync_result("LWS tip", tip, exp, is_tip=True)
            if stall_min > 0:
                idle = stall(state, "lws", tip, stall_min)
                res["lws_stalled"] = (idle < stall_min, f"LWS tip {tip:,} unchanged for {idle:.0f} min (limit {stall_min})")
            mx = cfg_int("LWS_SCAN_MAX_LAG", 20)
            res["lws_scan_lag"] = (tip - scanned <= mx, f"monitor account scanned to {scanned:,}, LWS tip {tip:,}, behind {max(0, tip - scanned)} (max {mx})")

    admin, auth = cfg("LWS_ADMIN_URL").rstrip("/"), cfg("LWS_ADMIN_AUTH")
    mx = cfg_int("ACCOUNTS_MAX_LAG", 0)
    if admin and auth and mx > 0 and exp:
        code, body, err = http_json(f"{admin}/list_accounts", "POST", {"auth": auth}, insecure=insecure)
        active = (body or {}).get("active") if isinstance(body, dict) else None
        if err or code != 200 or active is None:
            res["lws_accounts_lag"] = (False, f"admin list_accounts failed: {err or f'HTTP {code} {body}'}")
        elif active:
            slow = min(active, key=lambda a: a.get("scan_height", 0))
            info.update(accounts=len(active), slowest_scan=slow.get("scan_height"))
            late = [a for a in active if behind(exp, a.get("scan_height", 0), is_tip=True) > mx]
            res["lws_accounts_lag"] = (not late, f"{len(late)}/{len(active)} active accounts more than {mx} blocks behind explorer; "
                                                 f"slowest {str(slow.get('address'))[:12]}… at {slow.get('scan_height')}")


def cert_days_left(url):
    """Days until the TLS certificate of an https URL expires -> (days, error)."""
    u = urllib.parse.urlsplit(url)
    host, port = u.hostname, u.port or 443
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=TIMEOUT) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                not_after = tls.getpeercert()["notAfter"]
        return int((ssl.cert_time_to_seconds(not_after) - time.time()) // 86400), None
    except (OSError, ssl.SSLError, KeyError, ValueError) as e:
        return None, str(e)


def public_lws_urls():
    """LWS_PUBLIC_URL: one or more base URLs, comma-separated. A pasted endpoint path is stripped."""
    out = []
    for u in cfg("LWS_PUBLIC_URL").split(","):
        u = u.strip().rstrip("/")
        for suffix in ("/get_address_info", "/daemon_status", "/login", "/get_unspent_outs"):
            if u.endswith(suffix):
                u = u[: -len(suffix)]
        if u:
            out.append(u)
    return out


def run_public(state, res, info, exp):
    pub_d = cfg("BELDEXD_PUBLIC_URL").rstrip("/")
    if pub_d:
        r, err = get_info(pub_d)
        if err:
            res["beldexd_public_down"] = (False, f"public beldexd {pub_d} failed: {err}")
        else:
            h = r.get("height", 0)
            info["public_daemon_height"] = h
            res["beldexd_public_down"] = (True, f"public beldexd {pub_d} ok")
            if exp:
                res["beldexd_public_synced"] = sync_result("public beldexd", h, exp)

    pub_ls = public_lws_urls()
    for pub_l in pub_ls:
        host = urllib.parse.urlsplit(pub_l).netloc or pub_l
        code, body, err = http_json(f"{pub_l}/daemon_status", "POST", {})
        if err:
            res[f"lws_public_down:{host}"] = (False, f"{pub_l} unreachable: {err}")
            continue
        if code != 200 or not isinstance(body, dict) or "height" not in body:
            res[f"lws_public_down:{host}"] = (False, f"{pub_l}/daemon_status returned HTTP {code} (proxy, or LWS can't reach its beldexd)")
        else:
            res[f"lws_public_down:{host}"] = (True, f"{pub_l} ok")
            h = int(body["height"])
            peers = body.get("outgoing_connections_count", 0) + body.get("incoming_connections_count", 0)
            info[f"daemon@{host}"] = h
            if peers == 0:
                res[f"lws_public_daemon:{host}"] = (False, f"{host} beldexd has no peers (height {h:,})")
            elif exp:
                ok, msg = sync_result(f"{host} beldexd", h, exp)
                res[f"lws_public_daemon:{host}"] = (ok, msg)
        if cfg("LWS_MONITOR_ADDRESS") and cfg("LWS_MONITOR_VIEW_KEY"):
            body, e2 = lws_tip(pub_l)
            res[f"lws_public_wallet_api:{host}"] = (not e2, f"{host} get_address_info " + (f"failed: {e2}" if e2 else "ok"))
            if not e2:
                tip = int(body["blockchain_height"])
                info[f"lws_tip@{host}"] = tip
                if exp:
                    res[f"lws_public_synced:{host}"] = sync_result(f"{host} LWS tip", tip, exp, is_tip=True)

    warn_days = cfg_int("CERT_WARN_DAYS", 14)
    if warn_days > 0:
        for key, url in [("lws_public_cert", u) for u in pub_ls] + [("beldexd_public_cert", pub_d)]:
            if url.startswith("https://"):
                days, err = cert_days_left(url)
                host = urllib.parse.urlsplit(url).hostname
                if err:
                    res[f"{key}:{host}"] = (False, f"TLS certificate for {host} invalid: {err}")
                else:
                    info[f"cert_days@{host}"] = days
                    res[f"{key}:{host}"] = (days > warn_days, f"TLS certificate for {host} expires in {days} days (warn at {warn_days})")


def run_checks(state):
    """Returns (results, info). results: {check: (ok, message)}."""
    res, info = {}, {}
    exp, err = explorer_height()
    if err:
        res["explorer"] = (False, f"explorer {err} — sync checks skipped this run")
    else:
        res["explorer"] = (True, f"explorer height {exp:,}")
        info["explorer_height"] = exp
    run_internal(state, res, info, exp)
    run_public(state, res, info, exp)
    return res, info


# ---------------------------------------------------------------- notifiers
COLORS = {"down": "#D92D20", "sync": "#F79009", "ok": "#12B76A", "test": "#2E90FA"}
LABELS = {"explorer": "Explorer (reference height)",
          "beldexd_down": "beldexd RPC", "beldexd_peers": "beldexd peers", "beldexd_synced": "beldexd sync",
          "beldexd_stalled": "beldexd stalled", "lws_down": "LWS server", "lws_daemon_link": "LWS → beldexd link",
          "lws_synced": "LWS sync", "lws_stalled": "LWS tip stalled", "lws_scan_lag": "LWS scanner (monitor acct)",
          "lws_accounts_lag": "LWS scanner (all accts)",
          "beldexd_public_down": "beldexd public URL", "beldexd_public_synced": "beldexd public sync",
          "lws_public_down": "LWS public URL", "lws_public_daemon": "LWS public → beldexd sync",
          "lws_public_wallet_api": "LWS public wallet API", "lws_public_synced": "LWS public sync",
          "lws_public_cert": "LWS TLS certificate", "beldexd_public_cert": "beldexd TLS certificate"}
DOWN_CHECKS = {"beldexd_down", "beldexd_peers", "lws_down", "lws_daemon_link", "beldexd_public_down",
               "lws_public_down", "lws_public_wallet_api", "lws_public_cert", "beldexd_public_cert"}


def label(key):
    base, _, host = key.partition(":")
    return LABELS.get(base, base) + (f" ({host})" if host else "")


def slack_payload(title, items, info, level):
    """items: list of (check_key, message, note). Builds a Slack Block Kit message."""
    name = cfg("LWS_NAME", socket.gethostname())
    mention = cfg("SLACK_MENTION") if level in ("down", "sync") else ""
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": title[:150], "emoji": True}}]
    for key, msg, note in items:
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
                       "text": f"*{label(key)}*" + (f"  _{note}_" if note else "") + f"\n{msg}"}})
    fields = []
    per_host = [(k, ("beldexd @ " if k.startswith("daemon@") else "LWS tip @ ") + k.split("@", 1)[1])
                for k in info if k.startswith(("daemon@", "lws_tip@"))]
    for k, lab in [("explorer_height", "Explorer height"), ("daemon_height", "beldexd height"), ("lws_tip", "LWS tip"),
                   ("peers", "beldexd peers out/in"), ("public_daemon_height", "Public beldexd height")] + per_host + [
                   ("monitor_scanned", "Monitor acct scanned"), ("slowest_scan", "Slowest account"), ("accounts", "Active accounts")]:
        v = info.get(k)
        if v is not None:
            v = f"{v[0]}/{v[1]}" if isinstance(v, (list, tuple)) else f"{v:,}" if isinstance(v, int) else v
            fields.append({"type": "mrkdwn", "text": f"*{lab}*\n{v}"})
    if fields:
        blocks.append({"type": "section", "fields": fields[:10]})
    ctx = f"`{name}` · {socket.gethostname()} · <!date^{int(time.time())}^{{date_short_pretty}} {{time_secs}}|now>"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": ctx}]})
    if cfg("LWS_DASHBOARD_URL"):
        blocks.append({"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Open dashboard"},
                       "url": cfg("LWS_DASHBOARD_URL")}]})
    fallback = f"{title}: " + "; ".join(f"{label(k)} - {m}" for k, m, _ in items)
    return {"text": (f"{mention} " if mention else "") + fallback,
            "attachments": [{"color": COLORS[level], "blocks": blocks}]}


def notify(title, items, info=None, level="down"):
    url = cfg("SLACK_WEBHOOK_URL")
    if not url:
        print("[notify] SLACK_WEBHOOK_URL is not set", file=sys.stderr)
        return False
    code, body, err = http_json(url, "POST", slack_payload(title, items, info or {}, level))
    if err or (code and code >= 300):
        print(f"[notify] slack: {err or f'HTTP {code} {body}'}", file=sys.stderr)
        return False
    return True


# ---------------------------------------------------------------- state + alert logic
def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def evaluate(state, results, info):
    name = cfg("LWS_NAME", socket.gethostname())
    threshold = max(1, cfg_int("FAIL_THRESHOLD", 2))
    repeat = cfg_int("REPEAT_MINUTES", 30) * 60
    now = time.time()
    checks = state.setdefault("checks", {})
    newly_bad, still_bad, recovered = [], [], []

    for key, (ok, msg) in results.items():
        c = checks.setdefault(key, {"fails": 0, "alerting": False, "last_alert": 0})
        if ok:
            if c["alerting"]:
                recovered.append((key, msg, ""))
            c.update(fails=0, alerting=False)
            continue
        c["fails"] += 1
        if c["fails"] < threshold:
            continue
        if not c["alerting"]:
            c.update(alerting=True, last_alert=now, since=now)
            newly_bad.append((key, msg, ""))
        elif repeat > 0 and now - c["last_alert"] >= repeat:
            c["last_alert"] = now
            mins = (now - c.get("since", now)) / 60
            still_bad.append((key, msg, f"still failing, {mins:.0f} min"))

    # checks that disappeared (e.g. admin down -> no height checks) keep their alert state

    if newly_bad or still_bad:
        down = {k.split(":")[0] for k, _, _ in newly_bad + still_bad} & DOWN_CHECKS
        level = "down" if down else "sync"
        notify(f"🔴 {'DOWN' if down else 'NOT SYNCED'} — {name}", newly_bad + still_bad, info, level)
    if recovered:
        notify(f"🟢 RECOVERED — {name}", recovered, info, "ok")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default=os.environ.get("LWS_MONITOR_CONFIG", "/etc/lws-monitor.env"))
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="run forever, checking every N seconds")
    ap.add_argument("--status", action="store_true", help="print check results, send nothing")
    ap.add_argument("--test-alert", action="store_true", help="send a test message to every configured channel")
    a = ap.parse_args()

    load_env_file(a.config)
    state_path = cfg("STATE_FILE", "/var/lib/lws-monitor/state.json")

    if a.test_alert:
        ok = notify(f"✅ beldex monitor test — {cfg('LWS_NAME', socket.gethostname())}",
                    [("test", "Slack alerts are wired up.", "")], {}, "test")
        print("sent to Slack" if ok else "failed to send")
        return 0 if ok else 1

    while True:
        state = load_state(state_path)
        results, info = run_checks(state)
        if a.status:
            for k, (ok, msg) in results.items():
                print(f"{'OK  ' if ok else 'FAIL'} {k:16} {msg}")
            print(json.dumps(info))
            return 0 if all(ok for ok, _ in results.values()) else 2
        evaluate(state, results, info)
        os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)
        save_state(state_path, state)
        if not a.loop:
            return 0
        time.sleep(a.loop)


if __name__ == "__main__":
    sys.exit(main())
