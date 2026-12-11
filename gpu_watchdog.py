#!/usr/bin/env python3
"""IndiaAI GPU Watchdog.

Checks the public Price Calculator on the IndiaAI Compute Portal and alerts you
(on this Mac and on your phone) when a GPU configuration you watch comes into stock.

The capacity request on the portal is encrypted by the page's own scripts, so the
watchdog opens the public calculator page in a headless browser and runs the same
requests the page's "Capacity" button makes. No login is involved.

Commands:
  cloud         check once, send Telegram alerts, update the pinned status message (GitHub Actions)
  run           keep watching on this Mac (what the Mac background service runs)
  once          check one time and print a table (no alerts)
  test          send a test alert to this Mac and your phone
  phone         show the links (and QR codes) to set up your phone
  status        show whether the background watchdog is running and what it last saw
  init-config   fill in a config file with defaults and a private alert channel name
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

PORTAL = "https://compute.indiaai.gov.in"
CALCULATOR_URL = PORTAL + "/indiaaipricecalculator"
HOME = Path(__file__).resolve().parent
CONFIG_PATH = HOME / "config.json"
STATE_PATH = HOME / "state.json"
LOG_PATH = HOME / "logs" / "watchdog.log"

DEFAULT_CONFIG = {
    "watch": ["H100", "H200"],
    "sizes": [],
    "check_every_minutes": 3,
    "ntfy_topic": "",
    "ntfy_server": "https://ntfy.sh",
    "mac_notifications": True,
    "notify_when_sold_out": False,
    "daily_summary_hour": 9,
    "dashboard_port": 8765,
}

CONFIG_HELP = {
    "watch": "GPU types to watch (matched against the portal's GPU type, e.g. 'H100' matches H100 SXM, H100 PCIe, H100 NVL). Empty list = every GPU.",
    "sizes": "GPUs per instance to watch, e.g. [1, 2]. Empty list = every size (1x, 2x, 4x, 8x).",
    "check_every_minutes": "How often to check the portal.",
    "ntfy_topic": "Your private alert channel in the ntfy phone app. Filled in automatically; keep it secret.",
    "ntfy_server": "ntfy server. Leave as https://ntfy.sh unless you run your own.",
    "mac_notifications": "Also show alerts on this Mac.",
    "notify_when_sold_out": "Also alert when something that was in stock sells out.",
    "daily_summary_hour": "Hour of the day (0-23) for a once-a-day 'still watching' message. null = off.",
    "dashboard_port": "Port for the status page you open on your phone.",
}

FAILURES_BEFORE_ALERT = 3
MIN_SECONDS_BETWEEN_MANUAL_CHECKS = 30
MIN_SECONDS_BETWEEN_TEST_ALERTS = 60

log = logging.getLogger("gpu_watchdog")

# Runs inside the portal's calculator page and does exactly what the page's "Capacity"
# button does: ask about the providers the portal lists for each config (using the page's
# own token and chkV()), then report those providers in the portal's order. A listed
# provider with no capacity record is reported as N/A (null), just like the popup.
# Providers the portal does not list for a config are ignored, even if a record exists.
SCAN_JS = r"""
async ({watch, sizes, delayMs}) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  if (window.hybridKeyReady) { await window.hybridKeyReady; }
  if (typeof chkV !== 'function' || typeof token === 'undefined' || !window.aesKey) {
    throw new Error('The portal page did not finish loading its security keys');
  }
  const getJSON = async (path) => {
    const r = await fetch(path, {credentials: 'same-origin', signal: AbortSignal.timeout(30000)});
    if (!r.ok) throw new Error(path + ' returned HTTP ' + r.status);
    return r.json();
  };
  const norm = s => String(s || '').toLowerCase().replace(/\s+/g, '');
  const wanted = g => !watch.length || watch.some(w => norm(g).includes(norm(w)));
  const enc = encodeURIComponent;

  const configs = [];
  for (const {manufacturer} of await getJSON('/getmanufacturers')) {
    for (const {gpu_type} of await getJSON('/getgputype?manufacturer=' + enc(manufacturer))) {
      if (!gpu_type || !wanted(gpu_type)) continue;
      for (const row of await getJSON('/getInstancesForManufacturer?gpu_type=' + enc(gpu_type))) {
        const gpus = Number(row.number_of_gpu) || 0;
        if (sizes.length && !sizes.includes(gpus)) continue;
        configs.push({
          manufacturer, gpu_type, gpus,
          instance: String(row.instance_type).trim(),
          price_per_hour: row.l1_price,
          l1: String(row.l1_bidder || 0).trim(),
          others: String(row.except_l1_bidders || 0).trim(),
        });
      }
    }
  }

  // The same name tables the page's Capacity button uses.
  const requestNames = [["Vensysco", "Vensysco Technologies Ltd"], ["CMS", "CMS Computers India Pvt Ltd"],
    ["Orient", "Orient Technologies Ltd"], ["Sify", "Sify Digital Services"], ["Tata", "Tata Communications Limited"],
    ["Jio", "Jio Platforms Ltd"], ["E2E", "E2E Networks Limited"], ["Yotta", "Yotta Data Services Private Limited"],
    ["NxtGen", "NxtGen Datacenter and Cloud Technologies Private Limited"], ["Neysa", "Neysa"],
    ["Ishan Infotech Ltd", "Ishan Infotech Ltd"], ["Cyfuture India Pvt. Ltd.", "Cyfuture India Pvt. Ltd."],
    ["Locuz", "Locuz Enterprise Solutions Ltd"]];
  const displayNames = {"Vensysco": "Vensysco Technologies Ltd", "CMS": "CMS Computers India Pvt Ltd",
    "Orient": "Orient Technologies Ltd", "Sify": "Sify Digital Services", "Tata": "Tata Communications Limited",
    "Jio": "Jio Platforms Ltd", "E2E": "E2E Networks Limited", "Yotta": "Yotta Data Services Private Limited",
    "NxtGen": "NxtGen Datacenter and Cloud Technologies Private Limited", "Neysa": "Neysa",
    "Ishan": "Ishan Infotech Ltd", "Cyfuture": "Cyfuture India Pvt. Ltd.", "Locuz": "Locuz Enterprise Solutions Ltd"};
  const toDisplay = b => { b = b.trim(); for (const k in displayNames) if (b.includes(k)) return displayNames[k]; return b; };

  for (const c of configs) {
    const asked = ["'" + c.l1 + "'"];
    c.others.split(',').forEach(b => {
      b = b.trim();
      requestNames.forEach(([key, full]) => { if (b.match(key)) asked.push("'" + full + "'"); });
    });
    const capdata = {l1Bidder: c.l1, l2Bidder: asked.join(','), instanceType: c.instance};
    const body = new URLSearchParams({_csrf: token, data: chkV(JSON.stringify(capdata))});
    const r = await fetch('/getCapacity', {method: 'POST', body, credentials: 'same-origin', signal: AbortSignal.timeout(30000)});
    if (!r.ok) throw new Error('/getCapacity returned HTTP ' + r.status + ' for ' + c.instance);
    const capacity = {};
    (await r.json()).forEach(x => { capacity[String(x.bidder_name).trim()] = x; });

    // Providers the popup shows, in its order (on-demand ranking first, then the others).
    const info = await getJSON('/getInstanceData?instancename=' + enc(c.instance));
    info.sort((a, b) => (b.category === 'OnDemand') - (a.category === 'OnDemand'));
    const listed = [];
    info.forEach(cat => [cat.l1bidder, cat.l2bidder, cat.l3bidder, cat.l4bidder, cat.l5bidder, cat.l6bidder, cat.l7bidder]
      .filter(Boolean).map(toDisplay).forEach(n => { if (!listed.includes(n)) listed.push(n); }));
    if (!listed.length) asked.map(s => s.slice(1, -1)).filter(n => n && n !== '0').forEach(n => listed.push(n));

    const num = v => (v === null || v === undefined || v === '' || isNaN(parseInt(v, 10))) ? null : parseInt(v, 10);
    c.providers = listed.map(name => {
      const row = capacity[name.trim()];
      return {name, available: row ? num(row.availablecapacity) : null, total: row ? num(row.totalcapacity) : null};
    });
    delete c.l1; delete c.others;
    await sleep(delayMs);
  }
  return configs;
}
"""


# ---------------------------------------------------------------- config & state

def load_config(path: Path = CONFIG_PATH) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if path.exists():
        user = json.loads(path.read_text())
        cfg.update({k: v for k, v in user.items() if not k.startswith("_")})
    cfg["watch"] = [str(w).strip() for w in cfg.get("watch") or [] if str(w).strip()]
    cfg["sizes"] = [int(s) for s in cfg.get("sizes") or []]
    cfg["check_every_minutes"] = max(1.0, float(cfg.get("check_every_minutes") or 3))
    return cfg


def init_config(path: Path) -> dict:
    """Fill a config file with any missing defaults and a private ntfy topic."""
    current = json.loads(path.read_text()) if path.exists() else {}
    changed = False
    for key, value in DEFAULT_CONFIG.items():
        if key not in current:
            current[key] = value
            changed = True
    if not current.get("ntfy_topic"):
        current["ntfy_topic"] = "gpuwatch-" + secrets.token_hex(6)
        changed = True
    if "_help" not in current:
        current["_help"] = CONFIG_HELP
        changed = True
    if changed:
        path.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n")
    return current


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except (OSError, ValueError):
            log.warning("state.json was unreadable; starting fresh")
    return {}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    tmp.replace(STATE_PATH)


# ---------------------------------------------------------------- scanning

def scan_portal(cfg: dict) -> list[dict]:
    """Return every watched config with each provider's available/total capacity."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        # In the cloud the runner's own Google Chrome is used (GPU_WATCHDOG_BROWSER=chrome),
        # so no browser download is needed on every run.
        channel = os.environ.get("GPU_WATCHDOG_BROWSER") or None
        try:
            browser = p.chromium.launch(headless=True, channel=channel)
        except Exception:  # noqa: BLE001 - fall back to Playwright's own browser
            if not channel:
                raise
            browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context()

            # Skip images, video, fonts and styles: only the page's scripts are needed.
            def lighten(route):
                if route.request.resource_type in ("image", "media", "font", "stylesheet"):
                    return route.abort()
                return route.continue_()

            context.route("**/*", lighten)
            page = context.new_page()
            page.set_default_timeout(60_000)
            page.goto(CALCULATOR_URL, wait_until="domcontentloaded")
            page.wait_for_function("() => typeof chkV === 'function' && !!window.hybridKeyReady")
            configs = page.evaluate(SCAN_JS, {
                "watch": cfg["watch"],
                "sizes": cfg["sizes"],
                "delayMs": 250,
            })
        finally:
            browser.close()

    if not configs:
        raise RuntimeError(f"No GPU configs on the portal matched your watch list {cfg['watch']}")
    configs.sort(key=lambda c: (c["gpu_type"], c["gpus"], c["instance"]))
    return configs


def scan_with_retry(cfg: dict) -> list[dict]:
    try:
        return scan_portal(cfg)
    except Exception as first:  # noqa: BLE001 - one retry for flaky government servers
        log.warning("Check failed (%s); retrying in 20 s", first)
        time.sleep(20)
        return scan_portal(cfg)


# ---------------------------------------------------------------- formatting

_DROP_WORDS = re.compile(
    r"\b(private|pvt\.?|limited|ltd\.?|india|platforms|technologies|enterprise|solutions|"
    r"datacenter|and|cloud|data|services|digital|communications|networks|computers|infotech)\b\.?",
    re.IGNORECASE,
)


def short_name(provider: str) -> str:
    s = _DROP_WORDS.sub(" ", provider)
    s = re.sub(r"\s+", " ", s).strip(" ,.")
    return s or provider


def in_stock(configs: list[dict]) -> list[tuple[dict, dict]]:
    return [(c, p) for c in configs for p in c["providers"] if (p["available"] or 0) > 0]


def compare(before: dict[str, int], configs: list[dict]):
    """Return (availability now, newly in stock [(config, provider)], keys that sold out)."""
    now = {f"{c['instance']}|{p['name']}": p["available"] or 0 for c in configs for p in c["providers"]}
    newly = [(c, p) for c, p in in_stock(configs) if before.get(f"{c['instance']}|{p['name']}", 0) == 0]
    sold_out = [k for k, v in before.items() if v > 0 and now.get(k, 0) == 0]
    return now, newly, sold_out


def capacity_text(p: dict) -> str:
    """'3/88' like the portal popup, or 'N/A' when the portal has no figure."""
    if p["available"] is None:
        return "N/A"
    return f"{p['available']}/{p['total'] if p['total'] is not None else 'N/A'}"


def describe(c: dict, p: dict) -> str:
    gpu_word = "GPU" if c["gpus"] == 1 else "GPUs"
    return f"{c['instance']} ({c['gpus']} {gpu_word}) - {short_name(p['name'])}: {p['available']} available"


def watch_label(cfg: dict) -> str:
    label = ", ".join(cfg["watch"]) if cfg["watch"] else "all GPUs"
    if cfg["sizes"]:
        label += " (" + ", ".join(f"{s}x" for s in cfg["sizes"]) + ")"
    return label


def time_ago(iso: str | None) -> str:
    if not iso:
        return "never"
    secs = int((datetime.now() - datetime.fromisoformat(iso)).total_seconds())
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60} min ago"
    if secs < 86400:
        return f"{secs // 3600} h ago"
    return f"{secs // 86400} days ago"


# ---------------------------------------------------------------- notifications

def mac_notify(title: str, message: str) -> None:
    def q(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    body = message if len(message) <= 240 else message[:237] + "..."
    script = f"display notification {q(body)} with title {q(title)} sound name \"Glass\""
    try:
        subprocess.run(["osascript", "-e", script], check=False, timeout=15,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("Mac notification failed: %s", e)


def phone_notify(cfg: dict, title: str, message: str, priority: int, tags: list[str]) -> bool:
    topic = cfg.get("ntfy_topic")
    if not topic:
        return False
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "priority": priority,
        "tags": tags,
        "click": CALCULATOR_URL,
        "actions": [{"action": "view", "label": "Open portal", "url": CALCULATOR_URL}],
    }
    req = urllib.request.Request(
        cfg["ntfy_server"].rstrip("/") + "/",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "gpu-watchdog/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return 200 <= resp.status < 300
    except OSError as e:
        log.warning("Phone notification failed: %s", e)
        return False


def notify(cfg: dict, title: str, message: str, priority: int = 3, tags: list[str] | None = None) -> bool:
    log.info("ALERT %s | %s", title, message.replace("\n", " | "))
    if cfg.get("mac_notifications", True):
        mac_notify(title, message)
    return phone_notify(cfg, title, message, priority, tags or [])


# ---------------------------------------------------------------- the watchdog

class Watchdog:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.state = load_state()
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.configs: list[dict] = self.state.get("configs", [])
        self.checking = False
        self.last_test_alert = 0.0

    # -- one check ---------------------------------------------------------
    def check(self) -> None:
        cfg, state = self.cfg, self.state
        with self.lock:
            self.checking = True
        started = datetime.now()
        try:
            configs = scan_with_retry(cfg)
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.checking = False
                state["last_check"] = started.isoformat(timespec="seconds")
                state["last_error"] = str(e).splitlines()[0][:300]
                state["fail_count"] = state.get("fail_count", 0) + 1
            log.error("Check failed: %s", e)
            if state["fail_count"] == FAILURES_BEFORE_ALERT:
                notify(cfg, "GPU Watchdog can't check the portal",
                       f"The last {FAILURES_BEFORE_ALERT} checks failed: {state['last_error']}\n"
                       "It keeps trying and will tell you when it works again.",
                       priority=3, tags=["warning"])
            save_state(state)
            return

        first_run = "available" not in state
        now, newly, sold_out = compare(state.get("available", {}), configs)

        if state.get("fail_count", 0) >= FAILURES_BEFORE_ALERT:
            notify(cfg, "GPU Watchdog is working again", "Checks are succeeding again.", priority=2,
                   tags=["white_check_mark"])

        if first_run:
            self._send_summary(configs, "GPU Watchdog is running")
            state["last_summary_date"] = started.date().isoformat()
        elif newly:
            title = (f"In stock: {newly[0][0]['instance']}" if len(newly) == 1
                     else f"{len(newly)} GPU configs just came into stock")
            notify(cfg, title, "\n".join(describe(c, p) for c, p in newly) + "\nTap to open the IndiaAI portal.",
                   priority=4, tags=["rotating_light"])
        if sold_out and cfg.get("notify_when_sold_out") and not first_run:
            notify(cfg, "Sold out", "\n".join(k.replace("|", " - ") for k in sold_out), priority=2, tags=["no_entry"])

        hour = cfg.get("daily_summary_hour")
        today = started.date().isoformat()
        if (hour is not None and not first_run and started.hour >= int(hour)
                and state.get("last_summary_date") != today):
            self._send_summary(configs, "GPU Watchdog daily check-in", priority=2)
            state["last_summary_date"] = today

        with self.lock:
            self.configs = configs
            self.checking = False
            state.update({
                "available": now,
                "configs": configs,
                "last_check": started.isoformat(timespec="seconds"),
                "last_ok": started.isoformat(timespec="seconds"),
                "last_error": None,
                "fail_count": 0,
            })
        save_state(state)
        stock = in_stock(configs)
        log.info("Checked %d configs in %.0f s: %d in stock, %d new",
                 len(configs), (datetime.now() - started).total_seconds(), len(stock), len(newly))

    def _send_summary(self, configs: list[dict], title: str, priority: int = 3) -> None:
        stock = in_stock(configs)
        head = f"Watching {watch_label(self.cfg)}: {len(configs)} configs, checked every {self.cfg['check_every_minutes']:g} min."
        if stock:
            body = head + "\nIn stock right now:\n" + "\n".join(describe(c, p) for c, p in stock[:12])
            if len(stock) > 12:
                body += f"\n...and {len(stock) - 12} more"
        else:
            body = head + "\nNothing in stock right now. You'll get an alert the moment that changes."
        notify(self.cfg, title, body, priority=priority, tags=["eyes"])

    # -- loop --------------------------------------------------------------
    def run_forever(self) -> None:
        start_dashboard(self)
        interval = self.cfg["check_every_minutes"] * 60
        log.info("Watching %s every %g min", watch_label(self.cfg), self.cfg["check_every_minutes"])
        while True:
            self.check()
            self.wake.wait(timeout=interval)
            self.wake.clear()

    def request_check(self) -> str:
        with self.lock:
            if self.checking:
                return "A check is already running."
            last = self.state.get("last_check")
            if last and (datetime.now() - datetime.fromisoformat(last)).total_seconds() < MIN_SECONDS_BETWEEN_MANUAL_CHECKS:
                return "Checked less than 30 seconds ago."
        self.wake.set()
        return "Checking now. This page refreshes in a few seconds."

    def send_test_alert(self) -> str:
        if time.time() - self.last_test_alert < MIN_SECONDS_BETWEEN_TEST_ALERTS:
            return "A test alert was sent less than a minute ago."
        self.last_test_alert = time.time()
        ok = notify(self.cfg, "GPU Watchdog test", "Alerts are reaching this phone.", priority=3, tags=["bell"])
        return "Test alert sent." if ok else "Couldn't reach the phone alert service. Check the Mac's internet."


# ---------------------------------------------------------------- phone status page

def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent; this only picks the outgoing interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def dashboard_url(cfg: dict) -> str:
    return f"http://{lan_ip()}:{cfg['dashboard_port']}"


def ntfy_url(cfg: dict) -> str:
    return f"{cfg['ntfy_server'].rstrip('/')}/{cfg['ntfy_topic']}"


PAGE_CSS = """
:root{--bg:#f5f6f8;--card:#fff;--text:#15171b;--muted:#5d646e;--line:#e2e5e9;--ok:#0c7a3e;--okbg:#e5f4eb;
--warn:#8a5800;--warnbg:#fff3d9;--chip:#eef0f3;--accent:#1d4ed8}
@media (prefers-color-scheme:dark){:root{--bg:#0e1014;--card:#171a1f;--text:#e7e9ec;--muted:#9aa1aa;--line:#2a2e35;
--ok:#5fd394;--okbg:#123020;--warn:#f1c265;--warnbg:#33270c;--chip:#22262d;--accent:#86a8ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:640px;margin:0 auto;padding:16px 14px 40px}
h1{font-size:20px;margin:4px 0 2px}h2{font-size:15px;margin:22px 0 8px;color:var(--muted);font-weight:600;
text-transform:uppercase;letter-spacing:.04em}
.sub{color:var(--muted);font-size:14px;margin:0}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin:10px 0}
.big{font-size:22px;font-weight:700;margin:0 0 2px}.ok{color:var(--ok)}
.banner{background:var(--warnbg);color:var(--warn);border-radius:12px;padding:10px 12px;margin:10px 0;font-size:14px}
.msg{background:var(--okbg);color:var(--ok);border-radius:12px;padding:10px 12px;margin:10px 0;font-size:14px}
.stock{display:flex;justify-content:space-between;gap:10px;padding:10px 0;border-top:1px solid var(--line)}
.stock:first-of-type{border-top:0}.stock b{font-size:16px}.stock .n{color:var(--ok);font-weight:700;white-space:nowrap}
.cfg{padding:10px 0;border-top:1px solid var(--line)}.cfg:first-of-type{border-top:0}
.cfg .top{display:flex;justify-content:space-between;gap:8px}.cfg .price{color:var(--muted);font-size:14px;white-space:nowrap}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.chip{background:var(--chip);color:var(--muted);border-radius:999px;padding:3px 10px;font-size:13px}
.chip.on{background:var(--okbg);color:var(--ok);font-weight:600}
.btns{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0}
button,.btn{appearance:none;border:1px solid var(--line);background:var(--card);color:var(--text);border-radius:12px;
padding:11px 14px;font:inherit;font-weight:600;text-decoration:none;cursor:pointer;flex:1 1 auto;text-align:center}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
code{background:var(--chip);padding:2px 6px;border-radius:6px;font-size:14px;word-break:break-all}
ol{padding-left:20px;margin:6px 0}li{margin:4px 0}.foot{color:var(--muted);font-size:13px;margin-top:24px}
"""


def render_page(dog: Watchdog, msg: str = "") -> str:
    cfg, state = dog.cfg, dog.state
    with dog.lock:
        configs = list(dog.configs)
        checking = dog.checking
    esc = html.escape
    stock = in_stock(configs)
    parts = [
        "<!doctype html><html lang=en><head><meta charset=utf-8>",
        '<meta name=viewport content="width=device-width,initial-scale=1">',
        f'<meta http-equiv=refresh content="{8 if checking else 60};url=/">',
        "<title>GPU Watchdog</title><style>", PAGE_CSS, "</style></head><body><main>",
        "<h1>GPU Watchdog</h1>",
        f'<p class=sub>IndiaAI Compute Portal · watching {esc(watch_label(cfg))}</p>',
    ]
    if msg:
        parts.append(f"<div class=msg>{esc(msg)}</div>")
    if state.get("last_error"):
        parts.append(f"<div class=banner>Last check failed ({esc(time_ago(state.get('last_check')))}): "
                     f"{esc(state['last_error'])}. Still trying every {cfg['check_every_minutes']:g} min.</div>")

    status = "Checking now…" if checking else f"Checked {time_ago(state.get('last_ok'))}"
    if not configs:
        headline = "Waiting for the first check…"
    elif stock:
        headline = f'<span class=ok>{len(stock)} in stock</span>'
    else:
        headline = "Nothing in stock right now"
    parts.append(f'<div class=card><p class=big>{headline}</p>'
                 f'<p class=sub>{esc(status)} · every {cfg["check_every_minutes"]:g} min · '
                 f'{len(configs)} configs</p></div>')

    parts.append('<div class=btns><form method=post action=/check style="display:contents">'
                 '<button class=primary>Check now</button></form>'
                 '<form method=post action=/test style="display:contents"><button>Send test alert</button></form>'
                 f'<a class=btn href="{CALCULATOR_URL}">Open portal</a></div>')

    if stock:
        parts.append("<h2>In stock now</h2><div class=card>")
        for c, p in stock:
            gpu_word = "GPU" if c["gpus"] == 1 else "GPUs"
            parts.append(f'<div class=stock><div><b>{esc(c["instance"])}</b><br>'
                         f'<span class=sub>{c["gpus"]} {gpu_word} · {esc(short_name(p["name"]))}</span></div>'
                         f'<div class=n>{p["available"]} available</div></div>')
        parts.append("</div>")

    groups: dict[str, list[dict]] = {}
    for c in configs:
        groups.setdefault(c["gpu_type"], []).append(c)
    for gpu_type, items in groups.items():
        parts.append(f"<h2>{esc(gpu_type)}</h2><div class=card>")
        for c in items:
            price = f"₹{c['price_per_hour']}/hr" if c.get("price_per_hour") else ""
            chips = "".join(
                f'<span class="chip{" on" if (p["available"] or 0) > 0 else ""}">'
                f'{esc(short_name(p["name"]))} {capacity_text(p)}</span>'
                for p in c["providers"]) or '<span class=chip>no provider listed</span>'
            parts.append(f'<div class=cfg><div class=top><b>{esc(c["instance"])}</b>'
                         f'<span class=price>{esc(price)}</span></div><div class=chips>{chips}</div></div>')
        parts.append("</div>")

    parts.append(
        "<h2>Alerts on this phone</h2><div class=card><ol>"
        "<li>Install the free <b>ntfy</b> app (Play Store or App Store).</li>"
        f"<li>Tap <b>+</b> and subscribe to <code>{esc(cfg['ntfy_topic'])}</code></li>"
        "<li>Tap <b>Send test alert</b> above to check it works.</li></ol>"
        f'<p class=sub>Or open <a href="{esc(ntfy_url(cfg))}">{esc(ntfy_url(cfg))}</a> to get alerts in the browser. '
        "Keep this channel name private.</p></div>"
        "<p class=foot>Numbers are available/total, exactly as the Capacity popup in the portal's public "
        "Price Calculator shows them for each listed provider (N/A = the portal has no figure). "
        "The page refreshes every minute.</p></main></body></html>"
    )
    return "".join(parts)


def start_dashboard(dog: Watchdog) -> None:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8") -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            path, _, query = self.path.partition("?")
            if path == "/":
                msg = urllib.parse.parse_qs(query).get("msg", [""])[0]
                self._send(200, render_page(dog, msg))
            elif path == "/api/status":
                with dog.lock:
                    body = {k: dog.state.get(k) for k in ("last_check", "last_ok", "last_error", "fail_count")}
                    body.update(watching=watch_label(dog.cfg), checking=dog.checking, configs=dog.configs)
                self._send(200, json.dumps(body), "application/json")
            else:
                self._send(404, "Not found", "text/plain")

        def do_POST(self):  # noqa: N802
            if self.path == "/check":
                msg = dog.request_check()
            elif self.path == "/test":
                msg = dog.send_test_alert()
            else:
                return self._send(404, "Not found", "text/plain")
            self.send_response(303)
            self.send_header("Location", "/?msg=" + urllib.parse.quote(msg))
            self.end_headers()

        def log_message(self, *args):  # keep the log quiet
            pass

    try:
        server = ThreadingHTTPServer(("0.0.0.0", int(dog.cfg["dashboard_port"])), Handler)
    except OSError as e:
        log.error("Status page could not start on port %s: %s", dog.cfg["dashboard_port"], e)
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Status page: %s", dashboard_url(dog.cfg))


# ---------------------------------------------------------------- cloud mode (Telegram)
#
# `gpu_watchdog.py cloud` runs one check and exits. GitHub Actions runs it every few
# minutes. Alerts go to a Telegram bot, and one pinned message in the chat is edited on
# every check so it always shows the latest counts. state.json (committed back to the
# repository) remembers what was in stock last time.

IST = timezone(timedelta(hours=5, minutes=30))


class TelegramError(Exception):
    pass


class Telegram:
    """Minimal Telegram Bot API client. The token never appears in logs or error messages."""

    def __init__(self, token: str, chat_id: str):
        self.token, self.chat_id = token, chat_id

    @classmethod
    def from_env(cls) -> Telegram | None:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        return cls(token, chat) if token and chat else None

    def call(self, method: str, **params):
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read())
            except ValueError:
                body = {"description": f"HTTP {e.code}"}
        except OSError as e:
            raise TelegramError(f"network problem ({e.__class__.__name__})") from None
        if not body.get("ok"):
            raise TelegramError(body.get("description", "unknown error"))
        return body["result"]

    def _params(self, text: str, buttons: list[dict] | None) -> dict:
        params = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [[b] for b in buttons]}
        return params

    def send(self, text: str, buttons: list[dict] | None = None, silent: bool = False) -> int:
        return self.call("sendMessage", disable_notification=silent, **self._params(text, buttons))["message_id"]

    def edit(self, message_id: int, text: str, buttons: list[dict] | None = None) -> None:
        self.call("editMessageText", message_id=message_id, **self._params(text, buttons))

    def pin(self, message_id: int) -> None:
        self.call("pinChatMessage", chat_id=self.chat_id, message_id=message_id, disable_notification=True)


class PrintOnly:
    """Stand-in for Telegram when no bot is configured: prints what would be sent."""

    def __init__(self):
        self.count = 0

    @staticmethod
    def _plain(text: str) -> str:
        return html.unescape(re.sub(r"<[^>]+>", "", text))

    def send(self, text, buttons=None, silent=False):
        self.count += 1
        print(f"\n--- Telegram message #{self.count}{' (silent)' if silent else ''} ---\n{self._plain(text)}")
        if buttons:
            print("[buttons] " + " | ".join(b["text"] for b in buttons))
        return self.count

    def edit(self, message_id, text, buttons=None):
        print(f"\n--- pinned message #{message_id} updated ---\n{self._plain(text)}")

    def pin(self, message_id):
        print(f"(message #{message_id} pinned)")


def nice_name(c: dict) -> str:
    return f"{c['gpu_type']} {c['gpus']}x"


def ist_text(dt: datetime) -> str:
    return f"{dt.day} {dt:%b}, {int(dt.strftime('%I'))}:{dt:%M} {dt:%p}"


def status_message(cfg: dict, configs: list[dict], checked: datetime) -> str:
    esc = html.escape
    have, empty = [], {}
    for c in configs:
        avail = [p for p in c["providers"] if (p["available"] or 0) > 0]
        if avail:
            have.append(f"{esc(nice_name(c))} · " + ", ".join(
                f"{esc(short_name(p['name']))} <b>{p['available']}</b>" for p in avail))
        else:
            empty.setdefault(c["gpu_type"], []).append(f"{c['gpus']}x")
    lines = [f"<b>{esc(watch_label(cfg))} on IndiaAI</b>", f"Checked {ist_text(checked)} IST", ""]
    if have:
        lines += [f"✅ <b>In stock ({len(have)})</b>", *have]
    else:
        lines.append("Nothing in stock right now.")
    if empty:
        lines += ["", "<b>Not available</b>", *(f"{esc(g)} {' '.join(s)}" for g, s in empty.items())]
    lines += ["", "<i>Numbers = instances available, as the portal's Capacity popup shows them. "
                  "This message updates itself every few minutes.</i>"]
    return "\n".join(lines)


def cloud_buttons() -> list[dict]:
    buttons = [{"text": "Open IndiaAI portal", "url": CALCULATOR_URL}]
    repo = os.environ.get("GITHUB_REPOSITORY")
    if repo:
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        buttons.append({"text": "Check now (opens GitHub)", "url": f"{server}/{repo}/actions/workflows/watchdog.yml"})
    return buttons


def cloud_check(cfg: dict) -> int:
    bot = Telegram.from_env()
    if bot is None:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            log.error("The TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID secrets are missing. Run the setup again.")
            return 1
        log.info("No Telegram bot configured here, so the messages are printed instead of sent.")
        bot = PrintOnly()
    esc = html.escape
    state = load_state()
    checked = datetime.now(IST)

    try:
        configs = scan_with_retry(cfg)
    except Exception as e:  # noqa: BLE001
        state["fail_count"] = state.get("fail_count", 0) + 1
        state["last_error"] = str(e).splitlines()[0][:200]
        log.error("Check failed: %s", state["last_error"])
        if state["fail_count"] == FAILURES_BEFORE_ALERT:
            try:
                bot.send(f"⚠️ <b>GPU Watchdog can't reach the IndiaAI portal</b>\n{esc(state['last_error'])}\n"
                         "It keeps trying and will tell you when it works again.")
            except TelegramError as te:
                log.error("Telegram: %s", te)
        save_state(state)
        return 0  # a failed check is not a broken workflow; GitHub would e-mail you every 5 minutes

    first_run = "available" not in state
    now, newly, sold_out = compare(state.get("available", {}), configs)
    portal = [{"text": "Open IndiaAI portal", "url": CALCULATOR_URL}]
    try:
        if state.get("fail_count", 0) >= FAILURES_BEFORE_ALERT:
            bot.send("✅ GPU Watchdog can reach the portal again.", silent=True)
        if first_run:
            bot.send(f"👋 <b>GPU Watchdog is connected</b>\nI check the IndiaAI portal about every 5 minutes "
                     f"for {esc(watch_label(cfg))}, every size. You'll get a message here the moment one comes "
                     "into stock.\n\nThe <b>pinned message</b> at the top always shows the latest counts.")
        elif newly:
            lines = [f"{esc(nice_name(c))} ({c['gpus']} GPU{'s' if c['gpus'] != 1 else ''}) · "
                     f"{esc(short_name(p['name']))}: <b>{p['available']} available</b>" for c, p in newly]
            bot.send("🟢 <b>In stock on IndiaAI</b>\n" + "\n".join(lines), buttons=portal)
        if sold_out and cfg.get("notify_when_sold_out") and not first_run:
            bot.send("⚪ Sold out: " + ", ".join(esc(k.replace("|", " · ")) for k in sold_out), silent=True)
    except TelegramError as e:
        # Keep the old state so the next run sends this alert again.
        log.error("Telegram: %s", e)
        return 1

    text = status_message(cfg, configs, checked)
    message_id = state.get("status_message_id")
    try:
        if not message_id:
            raise TelegramError("no pinned status message yet")
        bot.edit(message_id, text, cloud_buttons())
    except TelegramError as e:
        if "not modified" not in str(e):
            try:
                message_id = bot.send(text, cloud_buttons(), silent=True)
                bot.pin(message_id)
            except TelegramError as e2:
                log.error("Telegram (pinned status): %s", e2)

    state.update(available=now, fail_count=0, last_error=None, status_message_id=message_id,
                 last_day=checked.date().isoformat())
    save_state(state)
    log.info("Checked %d configs: %d in stock, %d new", len(configs), len(in_stock(configs)), len(newly))
    return 0


# ---------------------------------------------------------------- CLI

def print_table(cfg: dict, configs: list[dict]) -> None:
    print(f"\nIndiaAI Compute Portal, {datetime.now():%d %b %Y %H:%M}, watching {watch_label(cfg)}\n")
    current = None
    for c in configs:
        if c["gpu_type"] != current:
            current = c["gpu_type"]
            print(current)
        cells = "  ".join(f"{short_name(p['name'])} {capacity_text(p)}" + (" ✅" if (p["available"] or 0) > 0 else "")
                          for p in c["providers"]) or "no provider listed"
        price = f"₹{c['price_per_hour']}/hr" if c.get("price_per_hour") else ""
        print(f"  {c['instance']:<16} {price:<11} {cells}")
    stock = in_stock(configs)
    print(f"\n{len(stock)} in stock" + (":" if stock else ""))
    for c, p in stock:
        print("  " + describe(c, p))
    print("\n(available/total, as the portal's Capacity popup shows them; N/A = portal has no figure)")


def show_qr(text: str) -> None:
    try:
        import qrcode
    except ImportError:
        return
    qr = qrcode.QRCode(border=1)
    qr.add_data(text)
    qr.print_ascii(invert=True)


def print_phone_info(cfg: dict) -> None:
    url = dashboard_url(cfg)
    print("\n1) Phone alerts (works anywhere):")
    print("   Install the free 'ntfy' app (Play Store / App Store), tap +, and subscribe to:")
    print(f"      {cfg['ntfy_topic']}")
    print(f"   (or open {ntfy_url(cfg)} in the phone's browser)")
    show_qr(ntfy_url(cfg))
    print("\n2) Status page (phone on the same Wi-Fi as this Mac):")
    print(f"      {url}")
    show_qr(url)
    print()


def print_status(cfg: dict) -> None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{cfg['dashboard_port']}/api/status", timeout=5) as r:
            s = json.loads(r.read())
    except OSError:
        print("The watchdog is NOT running (start it with ./watchdog.sh start).")
        return
    stock = in_stock(s.get("configs") or [])
    print(f"The watchdog is running, watching {s['watching']}.")
    print(f"Last successful check: {time_ago(s.get('last_ok'))}" + (" (checking now)" if s.get("checking") else ""))
    if s.get("last_error"):
        print(f"Last error: {s['last_error']}")
    print(f"In stock: {len(stock)}")
    for c, p in stock:
        print("  " + describe(c, p))
    print(f"Status page: {dashboard_url(cfg)}")


def setup_logging(to_file: bool) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if to_file:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def main() -> None:
    ap = argparse.ArgumentParser(description="IndiaAI GPU stock watchdog")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("cloud")
    once = sub.add_parser("once")
    once.add_argument("--watch", help="comma-separated GPU types for this check only, e.g. 'H100,L40S'; '' = all")
    sub.add_parser("test")
    sub.add_parser("phone")
    sub.add_parser("status")
    init = sub.add_parser("init-config")
    init.add_argument("path", type=Path)
    args = ap.parse_args()

    if args.cmd == "init-config":
        init_config(args.path)
        return

    cfg = load_config()
    setup_logging(to_file=args.cmd == "run")
    if args.cmd == "run":
        Watchdog(cfg).run_forever()
    elif args.cmd == "cloud":
        sys.exit(cloud_check(cfg))
    elif args.cmd == "once":
        if args.watch is not None:
            cfg["watch"] = [w.strip() for w in args.watch.split(",") if w.strip()]
        print_table(cfg, scan_with_retry(cfg))
    elif args.cmd == "test":
        ok = notify(cfg, "GPU Watchdog test", "Alerts are reaching this phone.", priority=3, tags=["bell"])
        print("Test alert sent to this Mac" + (" and to your phone." if ok else ". Phone alert FAILED (see above)."))
    elif args.cmd == "phone":
        print_phone_info(cfg)
    elif args.cmd == "status":
        print_status(cfg)


if __name__ == "__main__":
    main()
