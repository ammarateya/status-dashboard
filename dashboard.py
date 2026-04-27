#!/usr/bin/env python3
"""Status page for ammarateya.com — Claude-status-page styling with uptime."""

import json
import os
import socket
import subprocess
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.request import urlopen, Request
from urllib.error import URLError

HISTORY_PATH = "/home/ammarateya/server/uptime_history.json"
HISTORY_DAYS = 90
SAMPLE_INTERVAL = 60  # seconds between samples written to history

SERVICES = [
    {"id": "web",          "name": "ammarateya.com",    "check": "http",   "target": "https://ammarateya.com"},
    {"id": "dashboard",    "name": "Status Dashboard",  "check": "self"},
    {"id": "cloudflared",  "name": "Cloudflare Tunnel", "check": "systemd","target": "cloudflared.service"},
    {"id": "watchdog",     "name": "Network Watchdog",  "check": "systemd","target": "network-watchdog.service"},
    {"id": "tailscale",    "name": "Tailscale",         "check": "systemd","target": "tailscaled.service"},
]

# ---------------------------------------------------------------------------
# Live metrics
# ---------------------------------------------------------------------------

_prev_cpu = None


def read_cpu():
    global _prev_cpu
    lines = open("/proc/stat").readlines()
    cores = {}
    for line in lines:
        if line.startswith("cpu"):
            parts = line.split()
            label = parts[0]
            nums = list(map(int, parts[1:]))
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            cores[label] = (idle, total)
    result = {}
    if _prev_cpu:
        for label, (idle, total) in cores.items():
            prev_idle, prev_total = _prev_cpu.get(label, (idle, total))
            d_total = total - prev_total
            d_idle = idle - prev_idle
            usage = ((d_total - d_idle) / d_total * 100) if d_total > 0 else 0.0
            result[label] = round(usage, 1)
    else:
        for label in cores:
            result[label] = 0.0
    _prev_cpu = cores
    overall = result.pop("cpu", 0.0)
    per_core = [result[k] for k in sorted(result.keys(), key=lambda x: int(x[3:]))]
    load = open("/proc/loadavg").read().split()
    return {
        "overall": overall,
        "per_core": per_core,
        "load_avg": {"1m": load[0], "5m": load[1], "15m": load[2]},
    }


def read_memory():
    info = {}
    for line in open("/proc/meminfo"):
        parts = line.split()
        info[parts[0].rstrip(":")] = int(parts[1])
    total = info.get("MemTotal", 0)
    available = info.get("MemAvailable", 0)
    used = total - available
    swap_total = info.get("SwapTotal", 0)
    swap_used = swap_total - info.get("SwapFree", 0)
    gb = lambda kb: round(kb / 1048576, 1)
    return {
        "total_gb": gb(total),
        "used_gb": gb(used),
        "available_gb": gb(available),
        "percent": round(used / total * 100, 1) if total else 0,
        "swap_total_gb": gb(swap_total),
        "swap_used_gb": gb(swap_used),
    }


def read_disks():
    out = subprocess.check_output(["df", "-h"], text=True)
    disks = []
    for line in out.strip().splitlines()[1:]:
        parts = line.split()
        if len(parts) < 6 or not parts[0].startswith("/dev/") or "/loop" in parts[0]:
            continue
        disks.append({
            "device": parts[0], "size": parts[1], "used": parts[2],
            "available": parts[3], "percent": parts[4], "mount": parts[5],
        })
    return disks


def read_temperatures():
    temps = []
    base = "/sys/class/thermal"
    try:
        zones = sorted(os.listdir(base))
    except OSError:
        return temps
    for z in zones:
        if not z.startswith("thermal_zone"):
            continue
        try:
            name = open(f"{base}/{z}/type").read().strip()
            raw = open(f"{base}/{z}/temp").read().strip()
            temps.append({"name": name, "temp_c": round(int(raw) / 1000, 1)})
        except (OSError, ValueError):
            continue
    return temps


def read_uptime():
    secs = float(open("/proc/uptime").read().split()[0])
    days = int(secs // 86400)
    hours = int((secs % 86400) // 3600)
    mins = int((secs % 3600) // 60)
    return {"seconds": int(secs), "formatted": f"{days}d {hours}h {mins}m"}


def read_system():
    kernel = open("/proc/version").read().split()[2]
    return {"hostname": socket.gethostname(), "kernel": kernel}


# ---------------------------------------------------------------------------
# Network connection (wifi vs ethernet)
# ---------------------------------------------------------------------------

def read_network():
    """Determine primary connection type via the default route."""
    try:
        out = subprocess.check_output(["ip", "-4", "route", "show", "default"], text=True)
    except subprocess.CalledProcessError:
        return {"type": "unknown", "interface": None, "ssid": None, "connected": False}

    primary_iface = None
    best_metric = None
    for line in out.strip().splitlines():
        parts = line.split()
        if "dev" not in parts:
            continue
        iface = parts[parts.index("dev") + 1]
        metric = int(parts[parts.index("metric") + 1]) if "metric" in parts else 0
        try:
            if open(f"/sys/class/net/{iface}/carrier").read().strip() != "1":
                continue
        except OSError:
            continue
        if best_metric is None or metric < best_metric:
            best_metric = metric
            primary_iface = iface

    if primary_iface is None:
        return {"type": "offline", "interface": None, "ssid": None, "connected": False}

    is_wireless = os.path.isdir(f"/sys/class/net/{primary_iface}/wireless")
    conn_type = "wifi" if is_wireless else "ethernet"

    ssid = None
    if is_wireless:
        try:
            ssid = subprocess.check_output(["iwgetid", "-r"], text=True, timeout=2).strip() or None
        except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
            try:
                out = subprocess.check_output(["iw", "dev", primary_iface, "link"], text=True, timeout=2)
                for line in out.splitlines():
                    line = line.strip()
                    if line.startswith("SSID:"):
                        ssid = line.split(":", 1)[1].strip()
                        break
            except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
                pass

    return {
        "type": conn_type,
        "interface": primary_iface,
        "ssid": ssid,
        "connected": True,
    }


# ---------------------------------------------------------------------------
# Service health checks
# ---------------------------------------------------------------------------

def check_http(url, timeout=5):
    try:
        req = Request(url, headers={"User-Agent": "status-dashboard/1.0"})
        with urlopen(req, timeout=timeout) as r:
            return r.status < 500
    except (URLError, socket.timeout, ConnectionError, OSError):
        return False


def check_tcp(host, port, timeout=3):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_systemd(unit):
    try:
        out = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True, text=True, timeout=3,
        )
        return out.stdout.strip() == "active"
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def check_service(svc):
    kind = svc["check"]
    if kind == "self":
        return True
    if kind == "http":
        return check_http(svc["target"])
    if kind == "tcp":
        host, port = svc["target"]
        return check_tcp(host, port)
    if kind == "systemd":
        return check_systemd(svc["target"])
    return False


# ---------------------------------------------------------------------------
# Uptime history (per-day, per-service)
# ---------------------------------------------------------------------------

_history = None
_last_sample = 0


def load_history():
    global _history
    if _history is not None:
        return _history
    try:
        with open(HISTORY_PATH) as f:
            _history = json.load(f)
    except (OSError, ValueError):
        _history = {"services": {}}
    _history.setdefault("services", {})
    return _history


def save_history():
    if _history is None:
        return
    tmp = HISTORY_PATH + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(_history, f)
        os.replace(tmp, HISTORY_PATH)
    except OSError:
        pass


def today_key():
    return time.strftime("%Y-%m-%d", time.gmtime())


def record_sample(service_results):
    global _last_sample
    now = time.time()
    if now - _last_sample < SAMPLE_INTERVAL:
        return
    _last_sample = now
    h = load_history()
    day = today_key()
    cutoff = time.time() - HISTORY_DAYS * 86400
    cutoff_day = time.strftime("%Y-%m-%d", time.gmtime(cutoff))
    for sid, ok in service_results.items():
        days = h["services"].setdefault(sid, {})
        bucket = days.setdefault(day, {"up": 0, "total": 0})
        bucket["total"] += 1
        if ok:
            bucket["up"] += 1
        # prune
        for d in list(days.keys()):
            if d < cutoff_day:
                del days[d]
    save_history()


def history_bars(sid):
    """Return list of {date, ratio|None} for last HISTORY_DAYS days."""
    h = load_history()
    days = h["services"].get(sid, {})
    bars = []
    now = time.time()
    for i in range(HISTORY_DAYS - 1, -1, -1):
        day = time.strftime("%Y-%m-%d", time.gmtime(now - i * 86400))
        bucket = days.get(day)
        if not bucket or bucket["total"] == 0:
            bars.append({"date": day, "ratio": None})
        else:
            bars.append({"date": day, "ratio": bucket["up"] / bucket["total"]})
    return bars


def uptime_percent(sid):
    bars = history_bars(sid)
    valid = [b["ratio"] for b in bars if b["ratio"] is not None]
    if not valid:
        return None
    return round(sum(valid) / len(valid) * 100, 3)


# ---------------------------------------------------------------------------
# Aggregate
# ---------------------------------------------------------------------------

def collect_services():
    results = {}
    out = []
    for svc in SERVICES:
        ok = check_service(svc)
        results[svc["id"]] = ok
        out.append({
            "id": svc["id"],
            "name": svc["name"],
            "operational": ok,
            "uptime_percent": uptime_percent(svc["id"]),
            "history": history_bars(svc["id"]),
        })
    record_sample(results)
    # uptime% may be None on first call before sample; recompute after record
    for s in out:
        s["uptime_percent"] = uptime_percent(s["id"])
        s["history"] = history_bars(s["id"])
    return out


def collect_all():
    services = collect_services()
    all_ok = all(s["operational"] for s in services)
    return {
        "overall_operational": all_ok,
        "services": services,
        "network": read_network(),
        "cpu": read_cpu(),
        "memory": read_memory(),
        "disks": read_disks(),
        "temperatures": read_temperatures(),
        "uptime": read_uptime(),
        "system": read_system(),
        "timestamp": time.time(),
    }


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ammarateya.com Status</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Source+Serif+4:opsz,wght@8..60,400;8..60,500;8..60,600&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#faf9f6;
  --card:#ffffff;
  --border:#e8e6df;
  --text:#1a1a19;
  --muted:#6b6a66;
  --faint:#a8a6a0;
  --green:#1faa5b;
  --green-soft:#cbe9d7;
  --yellow:#d49b2f;
  --red:#d04a3d;
  --gray:#e3e1da;
  --accent:#cc785c;
}
*{margin:0;padding:0;box-sizing:border-box}
html,body{background:var(--bg);color:var(--text);font-family:'Söhne','Söhne Buch','sohne-var',ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI','Inter','Helvetica Neue',Arial,sans-serif;-webkit-font-smoothing:antialiased;font-feature-settings:'ss01','cv11';font-synthesis:none}
.serif{font-family:'Tiempos Text','Tiempos','Copernicus','Source Serif 4',ui-serif,Georgia,Cambria,'Times New Roman',serif}
body{min-height:100vh;padding:32px 20px 64px}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:880px;margin:0 auto}

/* header */
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:28px}
.brand{font-weight:600;font-size:1.05rem;letter-spacing:-.01em}
.brand .dot{display:inline-block;width:8px;height:8px;background:var(--accent);border-radius:50%;margin-right:8px;vertical-align:middle}
.top-meta{font-size:.78rem;color:var(--muted)}

/* status banner */
.banner{background:var(--green);color:#fff;border-radius:10px;padding:20px 24px;display:flex;align-items:center;gap:14px;margin-bottom:24px}
.banner.degraded{background:var(--yellow)}
.banner.down{background:var(--red)}
.banner .check{width:28px;height:28px;background:rgba(255,255,255,.22);border-radius:50%;display:flex;align-items:center;justify-content:center;flex-shrink:0}
.banner .check svg{width:16px;height:16px;fill:#fff}
.banner h1{font-size:1.15rem;font-weight:600;letter-spacing:-.01em}

/* network pill */
.netrow{display:flex;align-items:center;justify-content:space-between;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px 18px;margin-bottom:24px}
.netrow .label{font-size:.78rem;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}
.netpill{display:inline-flex;align-items:center;gap:8px;font-size:.85rem;font-weight:500;color:var(--text)}
.netpill .glyph{width:18px;height:18px;color:var(--text)}
.netpill .glyph svg{width:100%;height:100%;fill:currentColor}
.netpill .ssid{color:var(--muted);font-weight:400;margin-left:4px}

/* services group */
.group{background:var(--card);border:1px solid var(--border);border-radius:12px;margin-bottom:24px}
.group-head{padding:16px 20px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center}
.group-head h2{font-size:.92rem;font-weight:600;letter-spacing:-.005em}
.group-head .meta{font-size:.72rem;color:var(--faint)}

.svc{padding:16px 20px;border-bottom:1px solid var(--border)}
.svc:last-child{border-bottom:none}
.svc-row{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}
.svc-name{font-size:.92rem;font-weight:500}
.svc-status{font-size:.78rem;font-weight:500;display:inline-flex;align-items:center;gap:6px}
.svc-status.up{color:var(--green)}
.svc-status.down{color:var(--red)}
.svc-status .sdot{width:8px;height:8px;border-radius:50%;background:currentColor}

.bars{display:flex;gap:2px;height:30px;align-items:stretch}
.bar{flex:1;border-radius:1.5px;background:var(--gray);min-width:2px;position:relative;cursor:pointer;transition:transform .12s}
.bar.up{background:var(--green)}
.bar.partial{background:var(--yellow)}
.bar.down{background:var(--red)}
.bar:hover{transform:scaleY(1.08)}
.bar:hover::after{
  content:attr(data-tip);
  position:absolute;bottom:calc(100% + 6px);left:50%;transform:translateX(-50%);
  background:#1a1a19;color:#fff;font-size:.7rem;padding:5px 8px;border-radius:5px;
  white-space:nowrap;z-index:10;pointer-events:none;font-weight:500
}
.bar-meta{display:flex;justify-content:space-between;font-size:.7rem;color:var(--faint);margin-top:6px}

/* live metrics */
.metrics{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-bottom:24px}
@media(max-width:640px){.metrics{grid-template-columns:1fr}}
.metric{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px 18px}
.metric .lbl{font-size:.72rem;color:var(--muted);text-transform:uppercase;letter-spacing:.06em;margin-bottom:8px}
.metric .val{font-size:1.6rem;font-weight:600;letter-spacing:-.02em}
.metric .sub{font-size:.74rem;color:var(--faint);margin-top:4px}
.metric .pbar{margin-top:10px;height:5px;background:var(--gray);border-radius:3px;overflow:hidden}
.metric .pbar > div{height:100%;background:var(--green);transition:width .4s}
.metric .pbar > div.warn{background:var(--yellow)}
.metric .pbar > div.crit{background:var(--red)}

.kvgrid{display:grid;grid-template-columns:1fr 1fr;gap:10px 18px;font-size:.82rem;margin-top:6px}
.kvgrid .k{color:var(--muted)}
.kvgrid .v{color:var(--text);font-weight:500;text-align:right;font-variant-numeric:tabular-nums}

footer{text-align:center;color:var(--faint);font-size:.72rem;margin-top:40px}
footer a{color:var(--faint)}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div class="brand"><span class="dot"></span>ammarateya.com</div>
    <div class="top-meta" id="updated">—</div>
  </div>

  <div class="banner __BANNER_CLASS__" id="banner">
    <div class="check"><svg viewBox="0 0 24 24"><path d="M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z"/></svg></div>
    <h1 id="banner-text">__BANNER_TEXT__</h1>
  </div>

  <div class="netrow">
    <span class="label">Connection</span>
    <span class="netpill" id="netpill">—</span>
  </div>

  <div class="group">
    <div class="group-head">
      <h2>Services</h2>
      <span class="meta">Uptime over the past 90 days</span>
    </div>
    <div id="services"></div>
  </div>

  <div class="metrics" id="metrics"></div>

  <div class="group">
    <div class="group-head"><h2>System</h2></div>
    <div style="padding:16px 20px"><div class="kvgrid" id="sysinfo"></div></div>
  </div>

  <footer>
    Polling every 5s · <a href="https://ammarateya.com">ammarateya.com</a>
  </footer>
</div>

<script>
const ICON_WIFI = '<svg viewBox="0 0 24 24"><path d="M12 21l3.5-4.4a4.5 4.5 0 0 0-7 0L12 21zm0-9a8 8 0 0 0-6.3 3.1l1.6 1.2a6 6 0 0 1 9.4 0l1.6-1.2A8 8 0 0 0 12 12zm0-4a12 12 0 0 0-9.4 4.5l1.6 1.2a10 10 0 0 1 15.6 0l1.6-1.2A12 12 0 0 0 12 8z"/></svg>';
const ICON_ETH  = '<svg viewBox="0 0 24 24"><path d="M20 6h-3V3H7v3H4a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h2v5h2v-5h2v5h2v-5h2v5h2v-5h2v5h2v-5h1a1 1 0 0 0 1-1V7a1 1 0 0 0-1-1z"/></svg>';
const ICON_OFF  = '<svg viewBox="0 0 24 24"><path d="M3.3 2.3 2 3.6l3.4 3.4A12 12 0 0 0 2.6 9.5l1.6 1.2a10 10 0 0 1 3.4-2.1l1.7 1.7A8 8 0 0 0 5.7 11l1.6 1.2a6 6 0 0 1 3-1.5l1.7 1.7a4.5 4.5 0 0 0-3.5 1.8L12 18l1.7-2.1 7 7 1.3-1.3z"/></svg>';

function fmtPct(p){ return p==null ? '—' : p.toFixed(p>=99.99?2:3) + '%'; }
function classifyBar(r){
  if(r==null) return '';
  if(r>=0.999) return 'up';
  if(r>0) return 'partial';
  return 'down';
}
function metricClass(p){ if(p<70) return ''; if(p<88) return 'warn'; return 'crit'; }

async function poll(){
  try{
    const r = await fetch('/api/stats');
    const d = await r.json();

    // banner
    const banner = document.getElementById('banner');
    banner.classList.remove('degraded','down');
    if(!d.overall_operational){
      const downCount = d.services.filter(s=>!s.operational).length;
      banner.classList.add(downCount === d.services.length ? 'down' : 'degraded');
      document.getElementById('banner-text').textContent =
        downCount === d.services.length ? 'Major Outage' : `Partial Outage — ${downCount} service${downCount>1?'s':''} affected`;
    }else{
      document.getElementById('banner-text').textContent = 'All Systems Operational';
    }

    document.getElementById('updated').textContent =
      'Updated ' + new Date(d.timestamp*1000).toLocaleTimeString();

    // network
    const np = document.getElementById('netpill');
    const n = d.network;
    if(n.type === 'wifi'){
      np.innerHTML = `<span class="glyph">${ICON_WIFI}</span> Wi-Fi <span class="ssid">${n.ssid?('· '+n.ssid):''} · ${n.interface}</span>`;
    }else if(n.type === 'ethernet'){
      np.innerHTML = `<span class="glyph">${ICON_ETH}</span> Ethernet <span class="ssid">· ${n.interface}</span>`;
    }else{
      np.innerHTML = `<span class="glyph">${ICON_OFF}</span> Offline`;
    }

    // services
    const sc = document.getElementById('services');
    sc.innerHTML = d.services.map(s => {
      const bars = s.history.map(b => {
        const cls = classifyBar(b.ratio);
        const tip = b.ratio==null ? `${b.date} · no data`
                  : b.ratio>=0.999 ? `${b.date} · operational`
                  : b.ratio>0 ? `${b.date} · ${(b.ratio*100).toFixed(1)}% up`
                  : `${b.date} · outage`;
        return `<div class="bar ${cls}" data-tip="${tip}"></div>`;
      }).join('');
      const firstDay = s.history[0]?.date || '';
      return `
        <div class="svc">
          <div class="svc-row">
            <span class="svc-name">${s.name}</span>
            <span class="svc-status ${s.operational?'up':'down'}">
              <span class="sdot"></span>${s.operational?'Operational':'Down'}
            </span>
          </div>
          <div class="bars">${bars}</div>
          <div class="bar-meta">
            <span>${firstDay}</span>
            <span>${fmtPct(s.uptime_percent)} uptime</span>
            <span>Today</span>
          </div>
        </div>`;
    }).join('');

    // metrics
    const cpu = d.cpu.overall;
    const mem = d.memory.percent;
    const disk = d.disks[0];
    const diskPct = disk ? parseInt(disk.percent) : 0;
    const tempMain = (d.temperatures.find(t=>t.name.includes('x86')) || d.temperatures[0])?.temp_c;
    document.getElementById('metrics').innerHTML = `
      <div class="metric">
        <div class="lbl">CPU</div>
        <div class="val">${cpu.toFixed(1)}%</div>
        <div class="sub">Load ${d.cpu.load_avg['1m']} · ${d.cpu.per_core.length} cores</div>
        <div class="pbar"><div class="${metricClass(cpu)}" style="width:${cpu}%"></div></div>
      </div>
      <div class="metric">
        <div class="lbl">Memory</div>
        <div class="val">${mem}%</div>
        <div class="sub">${d.memory.used_gb} / ${d.memory.total_gb} GB</div>
        <div class="pbar"><div class="${metricClass(mem)}" style="width:${mem}%"></div></div>
      </div>
      <div class="metric">
        <div class="lbl">Disk · ${disk?disk.mount:'—'}</div>
        <div class="val">${disk?disk.percent:'—'}</div>
        <div class="sub">${disk?(disk.used+' / '+disk.size):''}</div>
        <div class="pbar"><div class="${metricClass(diskPct)}" style="width:${diskPct}%"></div></div>
      </div>
      <div class="metric">
        <div class="lbl">Temperature</div>
        <div class="val">${tempMain!=null?tempMain+' °C':'—'}</div>
        <div class="sub">${d.temperatures.length} sensors</div>
        <div class="pbar"><div class="${tempMain>80?'crit':tempMain>65?'warn':''}" style="width:${Math.min((tempMain||0),100)}%"></div></div>
      </div>`;

    // system
    document.getElementById('sysinfo').innerHTML = `
      <span class="k">Hostname</span><span class="v">${d.system.hostname}</span>
      <span class="k">Kernel</span><span class="v">${d.system.kernel}</span>
      <span class="k">Uptime</span><span class="v">${d.uptime.formatted}</span>
      <span class="k">Load average</span><span class="v">${d.cpu.load_avg['1m']} / ${d.cpu.load_avg['5m']} / ${d.cpu.load_avg['15m']}</span>`;
  }catch(e){ console.error('poll error', e); }
}
poll();
setInterval(poll, 5000);
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/stats":
            data = json.dumps(collect_all()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path in ("/", ""):
            data = collect_all()
            services = data["services"]
            if data["overall_operational"]:
                banner_class = ""
                banner_text = "All Systems Operational"
            else:
                down_count = sum(1 for s in services if not s["operational"])
                if down_count == len(services):
                    banner_class = "down"
                    banner_text = "Major Outage"
                else:
                    banner_class = "degraded"
                    banner_text = f"Partial Outage — {down_count} service{'s' if down_count > 1 else ''} affected"
            page = (HTML_PAGE
                    .replace("__BANNER_CLASS__", banner_class)
                    .replace("__BANNER_TEXT__", banner_text)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):
        pass


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def main():
    read_cpu()
    time.sleep(0.1)
    read_cpu()
    addr = ("127.0.0.1", 3000)
    server = ThreadedHTTPServer(addr, Handler)
    print(f"Status page running on http://{addr[0]}:{addr[1]}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
