#!/usr/bin/env python3
"""Homelab dashboard collector.

Runs on one always-on machine in your network. Once a minute it:
  * checks every service (HTTP, TCP port or ping) and records up/down and
    response time,
  * reads host health from the agent on each Linux host (or node_exporter,
    or just a ping for gear that can't run an agent),
  * reads power from a UPS (NUT) and smart plugs (Shelly, Tasmota, Home
    Assistant),
  * sends alerts when something goes down or comes back,
and serves the dashboard page plus a small JSON API.

Python 3.11+ standard library only. Configuration is a TOML file; see
config.example.toml.

Usage
  python3 collector.py [--config config.toml]
  python3 collector.py --once          # run one round of checks and print it
  python3 collector.py --test-alert    # send a test notification and exit
"""
import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import random
import re
import smtplib
import socket
import sqlite3
import ssl
import statistics
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import datetime
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "2026.12.31.1"   # bump together with the VERSION file on every release (agent/agent.py has its own)
UA = f"homelab-dash/{VERSION}"
LATEST_URL = "https://raw.githubusercontent.com/AreaMonster/homelab_status/master/VERSION"
AGENT_URL = "https://raw.githubusercontent.com/AreaMonster/homelab_status/master/agent/agent.py"
AGENT_VER_RE = re.compile(r'^VERSION = "([0-9.]+)"', re.M)


def bundled_agent_version():
    """The agent version shipped next to this collector (the newest this copy knows of)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "agent", "agent.py"), os.path.join(here, "..", "agent", "agent.py")):
        try:
            with open(p) as f:
                m = AGENT_VER_RE.search(f.read(8000))
            if m:
                return m.group(1)
        except OSError:
            pass
    return ""


def ver_key(v):
    """'2026.12.12.2' -> (2026, 12, 12, 2); anything unknown sorts first."""
    try:
        return tuple(int(x) for x in str(v or "").split("."))
    except ValueError:
        return ()
DISCORD_UA = "DiscordBot (https://github.com/AreaMonster/homelab_status, 1)"
RANGES = {"1h": (3600, 60), "24h": (86400, 300), "7d": (7 * 86400, 1800), "30d": (30 * 86400, 7200)}


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-") or "item"


def human_dur(sec):
    sec = int(sec)
    if sec < 90:
        return f"{sec} s"
    if sec < 5400:
        return f"{round(sec / 60)} min"
    if sec < 172800:
        return f"{sec / 3600:.1f} h"
    return f"{sec / 86400:.1f} days"


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def load_config(path):
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    g = cfg.setdefault("general", {})
    g.setdefault("title", "Homelab")
    g.setdefault("listen", "0.0.0.0:8088")
    g.setdefault("interval", 60)
    g.setdefault("update_check", True)     # ask GitHub every 6 hours which version is newest
    g.setdefault("heartbeat_url", "")      # e.g. a healthchecks.io ping URL, called after every round
    g.setdefault("retention_days", 35)
    g.setdefault("data_dir", os.environ.get("HOMELAB_DASH_DATA", os.path.join(HERE, "data")))
    g.setdefault("password", "")
    g.setdefault("mode", "server")
    g["interval"] = max(10, int(g["interval"]))
    if g["mode"] not in ("server", "probe"):
        raise SystemExit('config: mode must be "server" (shows the page) or "probe" (reports to a server)')

    # A server can take reports from probes in other networks.
    probes = cfg.setdefault("probes", [])
    for p in probes:
        if not p.get("name") or not p.get("token"):
            raise SystemExit("config: every [[probes]] needs a name and a token")
        if not re.fullmatch(r"[a-z0-9-]+", p["name"]):
            raise SystemExit(f"config: probe name '{p['name']}' may only use a-z, 0-9 and -")
        if len(p["token"]) < 16:
            raise SystemExit(f"config: the token for probe '{p['name']}' is too short; use 16+ random characters")
        p.setdefault("label", p["name"].replace("-", " ").title())
    g.setdefault("location", "This server" if probes else "")
    if g["mode"] == "probe":
        pr = cfg.get("probe", {})
        if not pr.get("server") or not pr.get("token") or not pr.get("name"):
            raise SystemExit("config: mode = \"probe\" needs a [probe] section with server, name and token")

    g.setdefault("timezone", os.environ.get("TZ") or "UTC")
    pt = cfg.get("pterodactyl")
    if pt is not None:
        if not pt.get("url") or not pt.get("api_key"):
            raise SystemExit("config: [pterodactyl] needs url and api_key (a Client API key from the panel)")
        pt["url"] = _clean_url(pt["url"], "Pterodactyl panel url").rstrip("/")
        if pt.get("link"):
            pt["link"] = _clean_url(pt["link"], "Pterodactyl link").rstrip("/")
    sol = cfg.get("solar")
    if sol is not None:
        if not sol.get("url"):
            raise SystemExit('config: [solar] needs url, the inverter\'s local address, like "http://192.168.1.50"')
        sol["url"] = _clean_url(sol["url"], "Solar inverter url").rstrip("/")
        sol.setdefault("type", "fronius")
        sol.setdefault("name", "Solar")
        if sol["type"] != "fronius":
            raise SystemExit('config: [solar] type can only be "fronius" for now')
    net = cfg.setdefault("internet", {})
    net.setdefault("enabled", "auto")      # auto: on for a probe, and for a server without probes (it is the home)
    net.setdefault("loss_warn", 10)        # % packet loss, averaged over 5 checks
    net.setdefault("latency_warn", 150)    # ms, averaged over 5 checks
    a = cfg.setdefault("alerts", {})
    a.setdefault("weekly_report", True)
    a.setdefault("report_day", "monday")
    a.setdefault("report_time", "09:00")
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    if str(a["report_day"]).lower() not in days:
        raise SystemExit("config: report_day must be a weekday name, like monday")
    if not re.fullmatch(r"\d{1,2}:\d{2}", str(a["report_time"])):
        raise SystemExit('config: report_time must look like "09:00"')
    a.setdefault("fail_threshold", 2)
    a.setdefault("disk_warn", 90)
    a.setdefault("temp_warn", 80)

    def uniq(items, kind):
        seen = set()
        for it in items:
            if "name" not in it:
                raise SystemExit(f"config: every [[{kind}]] needs a name")
            base = it.get("id") or slug(it["name"])
            i, nid = 2, base
            while nid in seen:
                nid = f"{base}-{i}"
                i += 1
            it["id"] = nid
            seen.add(nid)
        return items

    g.setdefault("allow_edit", bool(g["password"]))
    hosts = uniq(cfg.setdefault("hosts", []), "hosts")
    for h in hosts:
        norm_host(h, a)
    host_ids = {h["id"] for h in hosts}
    svcs = uniq(cfg.setdefault("services", []), "services")
    for s in svcs:
        try:
            norm_service(s, host_ids)
        except ValueError as e:
            raise SystemExit(f"config: {e}")
    uniq(cfg.setdefault("ups", []), "ups")
    return cfg


POWER_KEYS = ("power_base", "power_idle", "power_max")


def norm_host(h, a):
    h.setdefault("disk_warn", a["disk_warn"])
    h.setdefault("temp_warn", a["temp_warn"])
    h.setdefault("drive_temp_warn", a.get("drive_temp_warn", 55))
    h.setdefault("guest_alerts", True)
    h.setdefault("alert", True)
    for k in POWER_KEYS:
        if h.get(k) is not None and (_num(h[k]) is None or not 0 <= _num(h[k]) <= 3000):
            raise ValueError(f"host {h.get('name')}: {k} should be watts between 0 and 3000")
    h["has_power"] = bool(h.get("power"))
    h["kind"] = ("local" if h.get("local") else "agent" if h.get("agent") else
                 "exporter" if h.get("exporter") else "ping" if h.get("ping") else "none")
    h["addr"] = host_addr(h)
    return h


def host_addr(h):
    for k in ("agent", "exporter"):
        if h.get(k):
            try:
                return urllib.parse.urlsplit(str(h[k])).hostname or ""
            except ValueError:
                return ""
    return str(h.get("ping") or "")


CONTAINER_RE = re.compile(r"(compose:)?[A-Za-z0-9][A-Za-z0-9_.-]{0,59}")


def container_list(s):
    """A service's containers: `containers = [...]`, or the older single `container`."""
    raw = s.get("containers")
    if raw is None:
        raw = [s["container"]] if s.get("container") else []
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for c in raw if isinstance(raw, list) else []:
        c = str(c).strip()
        if c and CONTAINER_RE.fullmatch(c) and c not in out:
            out.append(c)
    return out[:20]


def norm_service(s, host_ids):
    if "check" not in s:
        s["check"] = "http" if s.get("url") else "tcp" if s.get("port") else "docker" if s.get("containers") else "ping"
    if s["check"] not in CHECK_TYPES:
        raise ValueError(f"service {s['name']} has an unknown check '{s['check']}' (use http, tcp, ping, minecraft or docker)")
    s["containers"] = container_list(s)
    s.pop("container", None)
    if s["check"] == "docker":
        if not s.get("host") or not s["containers"]:
            raise ValueError(f"service {s['name']} is a docker check: it needs host = \"...\" and containers = [\"...\"]")
    if s["check"] == "http" and not s.get("url"):
        raise ValueError(f"service {s['name']} is an http check without a url")
    if s["check"] == "minecraft":
        s.setdefault("port", 25565)
    if s["check"] in ("tcp", "ping", "minecraft") and not s.get("address"):
        raise ValueError(f"service {s['name']} needs an address")
    if s["check"] == "tcp" and not s.get("port"):
        raise ValueError(f"service {s['name']} is a tcp check without a port")
    if s.get("host") and s["host"] not in host_ids:
        raise ValueError(f"service {s['name']} names host '{s['host']}', which is not in [[hosts]]")
    s.setdefault("timeout", 5)
    s.setdefault("expect", "200-399,401,403")
    s.setdefault("verify_tls", False)
    s.setdefault("alert", True)
    s.setdefault("group", "")
    s["target"] = (s["url"] if s["check"] == "http" else
                   f"{s['address']}:{s['port']}" if s["check"] in ("tcp", "minecraft") else
                   ", ".join(c.replace("compose:", "compose project ") for c in s["containers"]) if s["check"] == "docker" else s["address"])
    s.setdefault("link", s["url"] if s["check"] == "http" else "")
    if s.get("public_url"):
        try:
            s["public_url"] = _clean_public(s["public_url"], s["check"], s.get("port"))
        except ValueError as e:
            raise ValueError(f"public_url of {s['name']}: {e}") from None
    return s


CHECK_TYPES = ("http", "tcp", "ping", "minecraft", "docker")


# --------------------------------------------------------------------------
# Hosts and services added in the page
# --------------------------------------------------------------------------
# They're kept in data/managed.json on the server, next to whatever config.toml
# lists. Each has a "site": "" for the server itself, or a probe's name. A probe
# gets its own share in the reply to every report, keeps a copy in its own
# data/managed.json (so it still works while the server is unreachable), and
# checks them alongside its config.toml.

def valid_address(a):
    try:
        ipaddress.ip_address(a)
        return True
    except ValueError:
        return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]{0,252}", a))


def _clean_url(v, what, default_port=None, default_path=""):
    v = str(v or "").strip()
    if not v:
        raise ValueError(f"Enter the {what}.")
    if "://" not in v:
        v = "http://" + v
    u = urllib.parse.urlsplit(v)
    if u.scheme not in ("http", "https") or not u.hostname or any(c.isspace() for c in v) or len(v) > 500:
        raise ValueError(f"The {what} doesn't look like a web address.")
    if default_port and u.port is None and not u.path.strip("/"):
        v = f"{u.scheme}://{u.netloc}:{default_port}{default_path}"
    return v


def _clean_public(v, check, port=None):
    """The public side of a service: a web address for web checks, host:port for
    Minecraft and port checks (checked from the server, over the internet)."""
    if check not in ("tcp", "minecraft"):
        return _clean_url(v, "public URL")
    v = re.sub(r"^[a-z]+://", "", str(v or "").strip()).rstrip("/")
    host, sep, p = v.rpartition(":")
    if not sep or not p.isdigit():
        host, p = v, str(port or (25565 if check == "minecraft" else ""))
    if not p.isdigit() or not 1 <= int(p) <= 65535:
        raise ValueError("Add the port to the public address, like play.example.com:25565.")
    if not valid_address(host):
        raise ValueError("The public address should be a host name or IP, like play.example.com:25565.")
    return f"{host}:{int(p)}"


def _clean_text(raw, key, limit):
    v = str(raw.get(key) or "").strip()
    if len(v) > limit:
        raise ValueError(f"{key.capitalize()} is too long (at most {limit} characters).")
    return v


def clean_item(kind, raw, sites, site_hosts):
    """Check one host or service typed in the page. Returns it in config.toml shape, plus "site".
    Raises ValueError with a message for the person."""
    if not isinstance(raw, dict):
        raise ValueError("Nothing to save.")
    name = _clean_text(raw, "name", 60)
    if not name:
        raise ValueError("Give it a name.")
    site = str(raw.get("site") or "")
    if site not in sites:
        raise ValueError("Pick where it's checked from.")
    out = {"name": name, "site": site, "alert": raw.get("alert") is not False}
    link = str(raw.get("link") or "").strip()
    if link:
        out["link"] = _clean_url(link, "link")
    if kind == "hosts":
        typ = raw.get("type")
        if typ == "agent":
            out["agent"] = _clean_url(raw.get("address"), "agent address", 9101)
            token = _clean_text(raw, "token", 200)
            if token:
                out["token"] = token
            out["guest_alerts"] = raw.get("guest_alerts") is not False
        elif typ == "exporter":
            out["exporter"] = _clean_url(raw.get("address"), "node_exporter address", 9100, "/metrics")
        elif typ == "ping":
            addr = str(raw.get("address") or "").strip()
            if not valid_address(addr):
                raise ValueError("Enter an IP address or host name to ping.")
            out["ping"] = addr
        else:
            raise ValueError("Pick how the host is checked.")
        dw = raw.get("disk_warn")
        if dw not in (None, ""):
            dw = _num(dw)
            if dw is None or not 50 <= dw <= 100:
                raise ValueError("The disk warning level should be between 50 and 100 %.")
            out["disk_warn"] = int(dw)
        for k, what in zip(POWER_KEYS, ("base load", "idle power", "full-load power")):
            if raw.get(k) not in (None, ""):
                w = _num(raw[k])
                if w is None or not 0 <= w <= 3000:
                    raise ValueError(f"The {what} should be watts between 0 and 3000.")
                out[k] = round(w, 1)
        if out.get("power_max") is not None and out.get("power_idle") is None:
            raise ValueError("Set the idle power too, not only the full-load power.")
        if out.get("power_max") is not None and out["power_max"] <= out["power_idle"]:
            raise ValueError("The full-load power should be higher than the idle power.")
        return out
    check = raw.get("check")
    if check == "http":
        out["url"] = _clean_url(raw.get("url"), "URL")
        kw = _clean_text(raw, "keyword", 100)
        if kw:
            out["keyword"] = kw
        exp = str(raw.get("expect") or "").strip()
        if exp:
            if not re.fullmatch(r"\d{3}(-\d{3})?(\s*,\s*\d{3}(-\d{3})?)*", exp):
                raise ValueError("OK status codes should look like 200-399,401.")
            out["expect"] = exp.replace(" ", "")
    elif check == "docker":
        pass  # checked below, once host and containers are known
    elif check in ("tcp", "ping", "minecraft"):
        pub = str(raw.get("public_url") or "").strip()
        if check != "ping" and not str(raw.get("address") or "").strip() and pub:
            # Only a public address: check that one, from the server over the internet.
            host, _, port = _clean_public(pub, check, raw.get("port") or None).rpartition(":")
            raw = {**raw, "address": host, "port": int(port), "public_url": ""}
            if "" in sites and not raw.get("host"):
                out["site"] = site = ""
        addr = str(raw.get("address") or "").strip()
        if not valid_address(addr):
            raise ValueError("Enter an IP address or host name.")
        out["address"] = addr
        if check == "minecraft" and raw.get("port") in (None, ""):
            raw = {**raw, "port": 25565}
        if check in ("tcp", "minecraft"):
            port = _num(raw.get("port"))
            if port is None or port != int(port) or not 1 <= port <= 65535:
                raise ValueError("Enter a port between 1 and 65535.")
            out["port"] = int(port)
    else:
        raise ValueError("Pick a check type.")
    out["check"] = check
    pub = str(raw.get("public_url") or "").strip()
    if pub:
        if check == "docker":
            raise ValueError("A Docker check has no public address. Leave it empty.")
        out["public_url"] = _clean_public(pub, check, out.get("port"))
    host = str(raw.get("host") or "")
    if host:
        if host not in site_hosts.get(site, {}):
            raise ValueError("That host isn't checked from the same place. Pick another host or none.")
        out["host"] = host
    cons = raw.get("containers")
    if cons is None and raw.get("container"):
        cons = [raw.get("container")]
    if cons is not None:
        if not isinstance(cons, list) or len(cons) > 20:
            raise ValueError("Pick up to 20 containers.")
        for c in cons:
            if not isinstance(c, str) or not CONTAINER_RE.fullmatch(c.strip()):
                raise ValueError("That isn't a Docker container name.")
        if cons:
            out["containers"] = list(dict.fromkeys(c.strip() for c in cons))
    if check == "docker" and (not out.get("host") or not out.get("containers")):
        raise ValueError("A Docker check needs a host and at least one of its containers.")
    out["group"] = _clean_text(raw, "group", 40)
    return out


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS checks (ts INTEGER, sid TEXT, up INTEGER, ms REAL);
CREATE INDEX IF NOT EXISTS checks_sid_ts ON checks (sid, ts);
CREATE TABLE IF NOT EXISTS metrics (ts INTEGER, hid TEXT, online INTEGER, cpu REAL, mem REAL,
                                    disk REAL, temp REAL, watts REAL, ping REAL);
CREATE INDEX IF NOT EXISTS metrics_hid_ts ON metrics (hid, ts);
CREATE TABLE IF NOT EXISTS ups (ts INTEGER, uid TEXT, load REAL, watts REAL, charge REAL,
                                runtime REAL, onbatt INTEGER);
CREATE INDEX IF NOT EXISTS ups_uid_ts ON ups (uid, ts);
CREATE TABLE IF NOT EXISTS events (ts INTEGER, level TEXT, ref TEXT, title TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS guests (ts INTEGER, hid TEXT, gid INTEGER, cpu REAL, mem REAL, netin REAL, netout REAL);
CREATE INDEX IF NOT EXISTS guests_hid_ts ON guests (hid, gid, ts);
CREATE TABLE IF NOT EXISTS diskuse (ts INTEGER, hid TEXT, mount TEXT, used REAL, total REAL);
CREATE INDEX IF NOT EXISTS diskuse_hid_ts ON diskuse (hid, ts);
CREATE TABLE IF NOT EXISTS inet (ts INTEGER, site TEXT, ms REAL, loss REAL, jitter REAL);
CREATE INDEX IF NOT EXISTS inet_site_ts ON inet (site, ts);
CREATE TABLE IF NOT EXISTS solar (ts INTEGER, site TEXT, pv REAL, grid REAL, load REAL);
CREATE INDEX IF NOT EXISTS solar_site_ts ON solar (site, ts);
CREATE TABLE IF NOT EXISTS speed (ts INTEGER, site TEXT, down REAL, up REAL, ms REAL, err TEXT);
CREATE INDEX IF NOT EXISTS speed_site_ts ON speed (site, ts);
"""
# Columns added after the first release. Old databases get them on start.
NEW_COLUMNS = {
    "metrics": ["rx REAL", "tx REAL", "rd REAL", "wr REAL", "load REAL", "iowait REAL", "swap REAL"],
    "checks": ["players REAL"],
}


class Store:
    def __init__(self, path):
        self.path = path
        self.local = threading.local()
        self.lock = threading.Lock()
        self.db().executescript(SCHEMA)
        c = self.db()
        for table, cols in NEW_COLUMNS.items():
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            for col in cols:
                if col.split()[0] not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
        c.commit()

    def db(self):
        c = getattr(self.local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30)
            c.execute("PRAGMA busy_timeout=30000")
            self.local.c = c
        return c

    def write(self, sql, rows):
        with self.lock:
            c = self.db()
            c.executemany(sql, rows)
            c.commit()

    def q(self, sql, args=()):
        return self.db().execute(sql, args).fetchall()

    def prune(self, days):
        cut = int(time.time()) - days * 86400
        with self.lock:
            c = self.db()
            for t in ("checks", "metrics", "ups", "events", "guests", "diskuse", "inet"):
                c.execute(f"DELETE FROM {t} WHERE ts < ?", (cut,))
            c.execute("DELETE FROM speed WHERE ts < ?", (int(time.time()) - max(days, 365) * 86400,))  # tiny, kept a year
            # solar: a year, so you can compare months; about 50 MB at a 60 s interval
            c.execute("DELETE FROM solar WHERE ts < ?", (int(time.time()) - max(days, 366) * 86400,))
            c.commit()


# --------------------------------------------------------------------------
# Probes
# --------------------------------------------------------------------------

def _ssl_ctx(verify):
    if verify:
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _expect_ok(code, spec):
    for part in str(spec).split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            if int(lo) <= code <= int(hi):
                return True
        elif part and int(part) == code:
            return True
    return False


def _short_err(e):
    if isinstance(e, urllib.error.URLError) and not isinstance(e, urllib.error.HTTPError):
        e = e.reason
    if isinstance(e, socket.timeout) or isinstance(e, TimeoutError):
        return "Timed out"
    if isinstance(e, ConnectionRefusedError):
        return "Connection refused"
    if isinstance(e, socket.gaierror):
        return "Name not found"
    if isinstance(e, ssl.SSLError):
        return "TLS error"
    if isinstance(e, OSError) and e.errno in (113, 101, 65):
        return "Host unreachable"
    return (str(e) or e.__class__.__name__)[:120]


def http_get(url, timeout=5, verify=False, headers=None, limit=1 << 20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx(verify)) as r:
        return r.status, r.read(limit)


def check_http(s):
    req = urllib.request.Request(s["url"], method=s.get("method", "GET"),
                                 headers={"User-Agent": UA, **s.get("headers", {})})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=s["timeout"], context=_ssl_ctx(s["verify_tls"])) as r:
            ms = (time.perf_counter() - t0) * 1000
            code = r.status
            body = r.read(256 * 1024) if s.get("keyword") else b""
    except urllib.error.HTTPError as e:
        ms = (time.perf_counter() - t0) * 1000
        code, body = e.code, b""
    except Exception as e:  # noqa: BLE001 - any failure means down
        return False, None, _short_err(e)
    info = {}
    u = urllib.parse.urlsplit(s["url"])
    if u.scheme == "https" and u.hostname:
        days = cert_days(u.hostname, u.port or 443)
        if days is not None:
            info["cert_days"] = days
    if not _expect_ok(code, s["expect"]):
        return False, ms, f"HTTP {code}", info
    if s.get("keyword") and s["keyword"].encode() not in body:
        return False, ms, f"'{s['keyword']}' not found on the page", info
    return True, ms, "", info


_cert_cache = {}


def cert_days(host, port, timeout=5):
    """Days until the certificate at host:port expires (negative: expired). None when it
    can't be checked, e.g. a self-signed certificate on the LAN. Cached for 6 hours."""
    key = (host, port)
    hit = _cert_cache.get(key)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                not_after = tls.getpeercert().get("notAfter")
        days = round((ssl.cert_time_to_seconds(not_after) - time.time()) / 86400, 1) if not_after else None
    except ssl.SSLCertVerificationError as e:
        days = -1.0 if "expired" in str(e).lower() else None
    except (OSError, ValueError):
        return hit[1] if hit else None   # a network blip: keep what we knew, try again next round
    _cert_cache[key] = (time.time(), days)
    return days


def check_tcp(s):
    t0 = time.perf_counter()
    try:
        with socket.create_connection((s["address"], int(s["port"])), timeout=s["timeout"]):
            return True, (time.perf_counter() - t0) * 1000, ""
    except Exception as e:  # noqa: BLE001
        return False, None, _short_err(e)


def ping(address, timeout=3):
    try:
        ipaddress.ip_address(address)
    except ValueError:
        if not valid_address(address):
            return False, None, "Not a valid address"
    try:
        p = subprocess.run(["ping", "-c", "1", "-W", str(max(1, int(timeout))), address],
                           capture_output=True, text=True, timeout=timeout + 2)
    except FileNotFoundError:
        return False, None, "ping is not installed"
    except subprocess.TimeoutExpired:
        return False, None, "Timed out"
    m = re.search(r"time[=<]([\d.]+)\s*ms", p.stdout)
    if p.returncode == 0:
        return True, float(m.group(1)) if m else None, ""
    return False, None, "No reply to ping"


def check_ping(s):
    return ping(s["address"], s["timeout"])


# --------------------------------------------------------------------------
# Internet connection (measured at home, by a probe or a server with local hosts)
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Solar: a Fronius inverter's local Solar API (read only, no cloud, no key)
# --------------------------------------------------------------------------

def _fronius_site(body):
    """The "Site" block, from the Solar API or from the GEN24 web page's own status feed."""
    j = json.loads(body)
    if isinstance(j, dict) and isinstance(j.get("Body"), dict):
        return j["Body"]["Data"]["Site"]
    site = j.get("site") or j.get("Site") if isinstance(j, dict) else None
    if not isinstance(site, dict):
        raise KeyError("site")
    return site


def read_fronius(url, timeout=6):
    """Power now (W) and energy (Wh). grid > 0 means buying from the grid.

    Tries the official Solar API first. A GEN24 has it off until someone logs in to
    the inverter and turns it on, so then it falls back to the feed the inverter's
    own start page uses, which needs no login."""
    base, site, last = url.rstrip("/"), None, None
    for path in ("/solar_api/v1/GetPowerFlowRealtimeData.fcgi", "/api/status/powerflow", "/status/powerflow"):
        try:
            _, body = http_get(base + path, timeout)
            site = _fronius_site(body)
            break
        except urllib.error.HTTPError as e:
            last = e
        except (ValueError, KeyError, TypeError) as e:
            last = e
    if site is None:
        if isinstance(last, urllib.error.HTTPError) and last.code in (401, 403, 404):
            raise ValueError("The inverter doesn't share its data at this address. On a GEN24, turn on "
                             "Communication > Solar API in the inverter's web page.") from None
        if isinstance(last, (ValueError, KeyError, TypeError)):
            raise ValueError("The inverter answered, but not with power data. Check the address.") from None
        raise last
    n = lambda k: _num(site.get(k))  # noqa: E731
    load, grid = n("P_Load"), n("P_Grid")
    meter = (site.get("Meter_Location") or site.get("MLoc")) not in (None, "unknown") and grid is not None
    return {"pv": max(0.0, n("P_PV") or 0.0), "grid": grid, "load": None if load is None else abs(load),
            "akku": n("P_Akku"), "e_day": n("E_Day"), "e_year": n("E_Year"), "e_total": n("E_Total"),
            "autonomy": n("rel_Autonomy"), "selfcons": n("rel_SelfConsumption"), "meter": meter or grid is not None}


def _fmt_ms(v):
    return "–" if v is None else f"{v:.1f} ms" if v < 10 else f"{v:.0f} ms"


def ping_many(address, count=5, timeout=1):
    """Several pings in one go: (average ms, loss %, jitter ms)."""
    try:
        p = subprocess.run(["ping", "-n", "-q", "-c", str(count), "-i", "0.2", "-W", str(timeout), address],
                           capture_output=True, text=True, timeout=count * (timeout + 0.3) + 3)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None, 100.0, None
    m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", p.stdout)
    if not m:
        return None, 100.0, None
    sent, got = int(m.group(1)), int(m.group(2))
    loss = round(100.0 * (sent - got) / sent, 1) if sent else 100.0
    r = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms", p.stdout)
    return (float(r.group(2)) if r else None), loss, (float(r.group(4)) if r else None)


class InternetMonitor:
    """Latency and packet loss every round, the public IP every few minutes,
    and a speed test now and then (in the background, so rounds stay fast)."""

    def __init__(self, cfg):
        self.targets = [str(t) for t in (cfg.get("targets") or ["1.1.1.1", "8.8.8.8"])][:4]
        self.ip_url = str(cfg.get("ip_url", "https://api.ipify.org"))
        self.speed_hours = float(cfg.get("speedtest_hours", 24) or 0)
        self.down_url = str(cfg.get("speedtest_download", "https://speed.cloudflare.com/__down?bytes={bytes}"))
        self.up_url = str(cfg.get("speedtest_upload", "https://speed.cloudflare.com/__up"))
        self.mb = max(5, min(200, int(cfg.get("speedtest_mb", 25))))
        self.ip, self._ip_at = None, 0
        self.speed_next = time.time() + 300 if self.speed_hours else None   # first test 5 min after start
        self.speed_result = None    # waits here until the next round carries it
        self._speed_running = False
        self._speed_lock = threading.Lock()

    def read(self, pool):
        futs = [pool.submit(ping_many, t) for t in self.targets]
        per = {}
        for t, f in zip(self.targets, futs):
            ms, loss, jit = f.result()
            per[t] = {"ms": ms, "loss": loss, "jitter": jit}
        oks = [v for v in per.values() if v["ms"] is not None]
        out = {"targets": per,
               "loss": round(sum(v["loss"] for v in per.values()) / len(per), 1) if per else 100.0,
               "ms": round(sum(v["ms"] for v in oks) / len(oks), 1) if oks else None,
               "jitter": round(sum(v["jitter"] or 0 for v in oks) / len(oks), 1) if oks else None}
        online = bool(oks)
        now = time.time()
        if online and self.ip_url and now - self._ip_at > 600:
            self._ip_at = now
            try:
                req = urllib.request.Request(self.ip_url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=8) as r:
                    ip = r.read(100).decode().strip()
                ipaddress.ip_address(ip)
                self.ip = ip
            except Exception:  # noqa: BLE001
                self._ip_at = now - 480   # try again in two minutes
        if self.ip:
            out["ip"] = self.ip
        if online and self.speed_next and now >= self.speed_next:
            self.start_speedtest()
        with self._speed_lock:
            if self.speed_result:
                out["speed"], self.speed_result = self.speed_result, None
        out["testing"] = self._speed_running
        return out

    def start_speedtest(self):
        with self._speed_lock:
            if self._speed_running:
                return False
            self._speed_running = True
        if self.speed_hours:
            self.speed_next = time.time() + self.speed_hours * 3600
        threading.Thread(target=self._speedtest, daemon=True).start()
        return True

    def _speedtest(self):
        try:
            res = speedtest(self.down_url, self.up_url, self.mb)
            log(f"speed test: {res['down']:.0f} Mbit/s down, {res['up']:.0f} Mbit/s up" if res.get("down") is not None
                else f"speed test failed: {res.get('error')}")
        except Exception as e:  # noqa: BLE001
            res = {"ts": int(time.time()), "down": None, "up": None, "error": _short_err(e)}
        with self._speed_lock:
            self.speed_result = res
            self._speed_running = False


def speedtest(down_url, up_url, mb=25):
    """Download and upload a test file and time it. Returns Mbit/s."""
    res = {"ts": int(time.time()), "down": None, "up": None, "ms": None}
    n = mb * 1_000_000
    # latency to the test server: time to first byte of a tiny download
    try:
        t = time.perf_counter()
        req = urllib.request.Request(down_url.format(bytes=0), headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        res["ms"] = round((time.perf_counter() - t) * 1000, 1)
    except Exception:  # noqa: BLE001
        pass
    try:
        req = urllib.request.Request(down_url.format(bytes=n), headers={"User-Agent": UA})
        t = time.perf_counter()
        got = 0
        with urllib.request.urlopen(req, timeout=30) as r:
            t = time.perf_counter()   # count from the first byte, not the TLS handshake
            while True:
                chunk = r.read(256 << 10)
                if not chunk:
                    break
                got += len(chunk)
                if time.perf_counter() - t > 40:
                    break
        dt = time.perf_counter() - t
        if got > 1_000_000 and dt > 0:
            res["down"] = round(got * 8 / dt / 1e6, 1)
    except Exception as e:  # noqa: BLE001
        res["error"] = "download: " + _short_err(e)
        return res
    try:
        size = max(2_000_000, n // 2)
        body = os.urandom(1 << 20) * (size >> 20)
        req = urllib.request.Request(up_url, data=body, method="POST",
                                     headers={"User-Agent": UA, "Content-Type": "application/octet-stream"})
        t = time.perf_counter()
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
        dt = time.perf_counter() - t
        if dt > 0:
            res["up"] = round(len(body) * 8 / dt / 1e6, 1)
    except Exception as e:  # noqa: BLE001
        res["error"] = "upload: " + _short_err(e)
    return res


def _mc_varint(n):
    n &= 0xFFFFFFFF
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def _mc_read_varint(read):
    n = shift = 0
    for _ in range(5):
        b = read(1)[0]
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n
        shift += 7
    raise ValueError("bad varint")


def _mc_text(d):
    """A server description (plain string or chat component) as plain text."""
    if isinstance(d, str):
        txt = d
    elif isinstance(d, dict):
        txt = str(d.get("text", "")) + "".join(_mc_text(x) for x in d.get("extra") or [])
    elif isinstance(d, list):
        txt = "".join(_mc_text(x) for x in d)
    else:
        txt = ""
    return re.sub(r"\u00a7.", "", txt)


def check_minecraft(s):
    """Minecraft Java server list ping. Works for Paper, Velocity, BungeeCord and the like."""
    host, port = s["address"], int(s.get("port") or 25565)
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=s["timeout"]) as sk:
            sk.settimeout(s["timeout"])
            hb = host.encode()
            data = _mc_varint(0) + _mc_varint(767) + _mc_varint(len(hb)) + hb + port.to_bytes(2, "big") + _mc_varint(1)
            sk.sendall(_mc_varint(len(data)) + data + _mc_varint(1) + _mc_varint(0))
            buf = bytearray()

            def read(n):
                while len(buf) < n:
                    chunk = sk.recv(65536)
                    if not chunk:
                        raise ConnectionError("closed the connection")
                    buf.extend(chunk)
                out = bytes(buf[:n])
                del buf[:n]
                return out
            _mc_read_varint(read)                  # packet length
            if _mc_read_varint(read) != 0:
                raise ValueError("not a Minecraft status reply")
            ln = _mc_read_varint(read)
            if ln > 1 << 20:
                raise ValueError("status reply too large")
            st = json.loads(read(ln))
            ms = (time.perf_counter() - t0) * 1000
    except Exception as e:  # noqa: BLE001
        return False, None, _short_err(e)
    pl = st.get("players") or {}
    info = {"players": _num(pl.get("online")), "max": _num(pl.get("max")),
            "version": str((st.get("version") or {}).get("name") or "")[:40],
            "motd": re.sub(r"\s+", " ", _mc_text(st.get("description"))).strip()[:120]}
    return True, ms, "", info


class Pterodactyl:
    """Reads game servers from a Pterodactyl panel with a Client API key (read only).
    The server list is refreshed every 10 minutes, live usage every round."""

    def __init__(self, cfg):
        self.url, self.key = cfg["url"], cfg["api_key"]
        self.link = cfg.get("link") or self.url   # where your browser opens the panel
        self.servers, self.listed = [], 0

    def _get(self, path):
        req = urllib.request.Request(self.url + path, headers={
            "Authorization": f"Bearer {self.key}", "Accept": "Application/vnd.pterodactyl.v1+json", "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=10, context=_ssl_ctx(True)) as r:
                return json.loads(r.read(4 << 20))
        except urllib.error.HTTPError as e:
            hint = {401: "the API key was refused (wrong key, or Allowed IPs doesn't include this machine)",
                    403: "the API key may not do this", 404: "no Pterodactyl API there: url should be the panel's base address"}
            raise ValueError(f"{self.url + path.split('?')[0]} answered {e.code}: {hint.get(e.code, e.reason)}") from None
        except json.JSONDecodeError:
            raise ValueError(f"{self.url + path.split('?')[0]} didn't answer with JSON: is url the panel's base address?") from None

    def _list(self):
        out = []
        for typ in ("?type=admin-all&", "?"):
            try:
                page = 1
                while page <= 5:
                    d = self._get(f"/api/client{typ}per_page=100&page={page}")
                    out += [x.get("attributes") or {} for x in d.get("data") or []]
                    if page >= ((d.get("meta") or {}).get("pagination") or {}).get("total_pages", 1):
                        break
                    page += 1
                if out or not typ.startswith("?type"):
                    return out
                # a non-admin key gets an empty list for admin-all: ask for its own servers
            except ValueError as e:
                if (" 401:" in str(e) or " 403:" in str(e)) and typ.startswith("?type"):
                    out = []
                    continue   # not an admin key: just the servers this account can see
                raise
        return out

    def read(self):
        now = time.time()
        if now - self.listed > 600 or not self.servers:
            self.servers, self.listed = self._list()[:80], now
        def one(a):
            allocs = [x.get("attributes") or {} for x in ((a.get("relationships") or {}).get("allocations") or {}).get("data") or []]
            main = next((x for x in allocs if x.get("is_default")), allocs[0] if allocs else {})
            srv = {"id": str(a.get("identifier") or "")[:20], "uuid": str(a.get("uuid") or "")[:40], "name": str(a.get("name") or "")[:80],
                   "node": str(a.get("node") or "")[:60], "suspended": bool(a.get("is_suspended")),
                   "status": str(a.get("status") or "")[:20],
                   "limits": {k: _num((a.get("limits") or {}).get(k)) for k in ("memory", "disk", "cpu")},
                   "ip": str(main.get("ip_alias") or main.get("ip") or "")[:60], "port": int(_num(main.get("port")) or 0) or None}
            try:
                r = (self._get(f"/api/client/servers/{srv['id']}/resources").get("attributes") or {})
                res = r.get("resources") or {}
                srv.update(state=str(r.get("current_state") or "")[:20], cpu=_num(res.get("cpu_absolute")),
                           mem=_num(res.get("memory_bytes")), disk=_num(res.get("disk_bytes")),
                           uptime=(_num(res.get("uptime")) or 0) / 1000)
            except Exception:  # noqa: BLE001  one server (installing, node down) shouldn't hide the rest
                srv["state"] = "unknown"
            return srv
        with ThreadPoolExecutor(max_workers=8) as ex:
            out = list(ex.map(one, self.servers))
        return {"panel": self.link, "servers": out}


BACKUP_STALE_DAYS = 3


def stale_backups(data, now):
    """Running VMs/LXCs that a backup job covers but whose newest backup is old or missing."""
    b = data.get("backups") if isinstance(data.get("backups"), dict) else None
    if not b or not (b.get("jobs") or b.get("latest")):
        return []
    latest, out = b.get("latest") or {}, []
    covered, excl = set(b.get("covered") or []), set(b.get("exclude") or [])
    for g in data.get("guests") or []:
        if not isinstance(g, dict) or g.get("status") != "running":
            continue
        gid = g.get("id")
        if b.get("jobs") and not ((b.get("all") and gid not in excl) or gid in covered):
            continue
        last = _num((latest.get(str(gid)) or {}).get("last"))
        if not last or now - last > BACKUP_STALE_DAYS * 86400:
            out.append((g, last))
    return out


def _clean_ptero(d):
    if not isinstance(d, dict):
        return None
    if d.get("error"):
        return {"error": str(d["error"])[:200]}
    out = {"panel": str(d.get("panel") or "")[:200] if re.match(r"https?://", str(d.get("panel") or "")) else "", "servers": []}
    for x in (d.get("servers") or [])[:80]:
        if isinstance(x, dict):
            out["servers"].append({k: (_num(x.get(k)) if k in ("cpu", "mem", "disk", "uptime", "port") else
                                       bool(x.get(k)) if k == "suspended" else
                                       {kk: _num(vv) for kk, vv in (x.get(k) or {}).items()} if k == "limits" and isinstance(x.get(k), dict) else
                                       str(x.get(k) or "")[:80]) for k in
                                   ("id", "uuid", "name", "node", "suspended", "status", "limits", "ip", "port", "state", "cpu", "mem", "disk", "uptime")})
    return out


def expand_containers(wanted, cons):
    """Names and compose:project entries -> (container dicts found, names missing)."""
    found, missing, seen = [], [], set()
    for w in wanted:
        if w.startswith("compose:"):
            hits = [c for c in cons if c.get("project") == w[8:]]
            if not hits:
                missing.append(f"compose project {w[8:]}")
        else:
            hits = [c for c in cons if c.get("name") == w]
            if not hits:
                missing.append(w)
        for c in hits:
            if c.get("name") not in seen:
                seen.add(c.get("name"))
                found.append(c)
    return found, missing


def check_docker(s, data):
    """Up when every container of the service runs and none is unhealthy."""
    if data is None:
        return False, None, "Host is offline", {}
    cons = [c for c in data.get("containers") or [] if isinstance(c, dict)]
    if not cons and data.get("docker_error"):
        return False, None, str(data["docker_error"])[:200], {}
    found, missing = expand_containers(s.get("containers") or [], cons)
    info = {"containers": [{"name": c.get("name"), "state": c.get("state"), "health": c.get("health") or "",
                            "cpu": c.get("cpu_pct"), "mem": c.get("mem"), "restarts": c.get("restarts")} for c in found]}
    bad = [c for c in found if c.get("state") != "running" or c.get("health") == "unhealthy"]
    if missing:
        return False, None, "Not found: " + ", ".join(missing), info
    if bad:
        c = bad[0]
        why = "unhealthy" if c.get("state") == "running" else str(c.get("status") or c.get("state"))
        more = f" (and {len(bad) - 1} more)" if len(bad) > 1 else ""
        return False, None, f"{c.get('name')} is {why}{more}", info
    return True, None, "", info


CHECKS = {"http": check_http, "tcp": check_tcp, "ping": check_ping, "minecraft": check_minecraft, "docker": check_docker}


# --------------------------------------------------------------------------
# Host metrics
# --------------------------------------------------------------------------

_PROM_LINE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(\S+)')
_PROM_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def parse_prom(text):
    out = {}
    for line in text.splitlines():
        if not line or line[0] == "#":
            continue
        m = _PROM_LINE.match(line)
        if not m:
            continue
        try:
            v = float(m.group(3))
        except ValueError:
            continue
        labels = dict(_PROM_LABEL.findall(m.group(2) or ""))
        out.setdefault(m.group(1), []).append((labels, v))
    return out


# --------------------------------------------------------------------------
# Power per host
# --------------------------------------------------------------------------

LOSS = 1.1          # power supply and voltage converter losses, until calibrated
BASE_W = 25.0       # board, fans, SSDs, network, until calibrated or set by hand
HDD_W = 5.0


def host_power(h, data, plug_w=None, cal=None):
    """(watts, how) for one host, from the best source it has.

    how = {"kind": "measured" | "calibrated" | "estimated", "source": ..., parts...}"""
    data = data or {}
    pw = data.get("power") if isinstance(data.get("power"), dict) else {}
    cpu, ram = _num(pw.get("cpu")), _num(pw.get("ram"))
    gpus = [g for g in pw.get("gpu") or [] if isinstance(g, dict) and _num(g.get("w")) is not None]
    gpu = sum(_num(g["w"]) for g in gpus) if gpus else None
    parts = {k: round(v, 1) for k, v in (("cpu", cpu), ("ram", ram), ("gpu", gpu)) if v is not None}

    def done(w, kind, source, **kw):
        rest = w - sum(parts.values())
        return round(w, 1), {"kind": kind, "source": source, **parts,
                             **({"rest": round(rest, 1)} if parts and rest > 0 else {}), **kw}

    if plug_w is not None:
        return done(plug_w, "measured", "plug")
    if _num(pw.get("ipmi")):
        return done(_num(pw["ipmi"]), "measured", "ipmi")
    if data.get("profile") == "vm":
        return None, None      # its host's reading already includes it
    own, cal = sum(parts.values()), cal or {}
    base, idle, top = _num(h.get("power_base")), _num(h.get("power_idle")), _num(h.get("power_max"))
    if cpu is not None:
        k = _num(cal.get("k")) or LOSS
        if base is None and _num(cal.get("base")) is not None:
            return done(k * own + cal["base"], "calibrated", "sensors", base=round(cal["base"], 1),
                        err=_num(cal.get("err")), cal_ts=cal.get("ts"))
        guess = base is None
        if guess:
            base = BASE_W + HDD_W * (_num(pw.get("hdds")) or 0)
        return done(k * own + base, "estimated", "sensors", base=round(base, 1), guess=guess)
    if idle is not None:
        load = _num(data.get("cpu_pct"))
        if top is not None and top > idle and load is not None:
            return done(idle + (top - idle) * min(100.0, max(0.0, load)) / 100 + (gpu or 0), "estimated", "load")
        return done(idle + (gpu or 0), "estimated", "fixed")
    return None, None


class PowerCalibration:
    """The house meter's side of agent/calibrate.py.

    The script on the machine finds the loss factor with a load test, then asks
    ("armed") for someone to watch the meter while the machine turns itself off.
    This watches, and works out the base load from how far the house total drops,
    and again from how far it climbs when the machine is back."""

    PING_GAP = 2

    def __init__(self, data_dir, solar_url, speed=1.0):
        self.file = os.path.join(data_dir, "power_cal.json")
        self.url, self.speed = solar_url, speed
        self.lock = threading.Lock()
        self.active = None      # the run being watched
        self.done = {}
        try:
            with open(self.file) as f:
                d = json.load(f)
            self.done = {k: v for k, v in d.items() if isinstance(v, dict)}
        except (OSError, ValueError, AttributeError):
            pass

    def header(self, hid):
        """Told to the agent with every request, for calibrate.py to read."""
        if not self.url:
            return {}
        a = self.active
        state = f"sampling:{a['run']}" if a and a["hid"] == hid and a["samples"] else "busy" if a else "idle"
        return {"X-Homelab-Meter": f"{state} {self.url}"}

    def get(self, hid):
        return self.done.get(hid)

    def _store(self, hid, **kw):
        with self.lock:
            old = self.done.get(hid) or {}
            # a failed or load-only run keeps an earlier base load
            self.done[hid] = {**{k: old[k] for k in ("k", "k_err", "base", "err") if old.get(k) is not None},
                              "ts": int(time.time()), **kw}
            try:
                with open(self.file + ".tmp", "w") as f:
                    json.dump(self.done, f, indent=1)
                os.replace(self.file + ".tmp", self.file)
            except OSError as e:
                log("could not save the power calibration:", e)

    def seen(self, h, data):
        """Called with every answer of an agent."""
        pw = (data or {}).get("power")
        cal = pw.get("cal") if isinstance(pw, dict) else None
        if not isinstance(cal, dict) or not cal.get("run"):
            return
        hid, run, phase, now = h["id"], str(cal["run"])[:40], cal.get("phase"), time.time()
        a = self.active
        if a and a["hid"] == hid and a["run"] == run:
            own = sum(x for x in (_num(pw.get("cpu")), _num(pw.get("ram")),
                                  sum(_num(g.get("w")) or 0 for g in pw.get("gpu") or [] if isinstance(g, dict))) if x)
            a["own"].append((now, own))
            if phase == "off" and not a["off_seen"]:
                a.update(off_seen=now, idle_own=_num(cal.get("own")))
            if phase == "failed":
                a["stop"] = True
        if (self.done.get(hid) or {}).get("run") == run:
            return
        good = {k: _num(cal.get(k)) for k in ("k", "k_err")}
        good = good if good["k"] and 0.8 <= good["k"] <= 2 else {}
        if phase == "failed":
            self._store(hid, run=run, failed=str(cal.get("error") or "unknown reason")[:200])
        elif phase == "done" and good:
            self._store(hid, run=run, **good)
        elif phase == "armed" and good and not a and self.url and h.get("addr"):
            self.active = {"hid": hid, "run": run, "addr": h["addr"], "samples": [], "own": [],
                           "off_seen": None, "idle_own": None, "stop": False, **good}
            threading.Thread(target=self._watch, args=(self.active,), daemon=True).start()
        elif phase == "back" and not a:
            self._store(hid, run=run, failed="the dashboard restarted while it was watching the meter", **good)

    def _watch(self, a):
        log(f"power calibration: watching the house meter for {a['hid']}")
        try:
            self._sample(a)
            if not a["stop"]:
                base, err = self.solve(a["samples"], a["own"], a, self.speed)
                self._store(a["hid"], run=a["run"], k=a["k"], k_err=a["k_err"], base=round(base, 1), err=round(err, 1))
                log(f"power calibration: {a['hid']} base load {base:.1f} W (+/- {err:.1f})")
        except ValueError as e:
            log(f"power calibration of {a['hid']} failed: {e}")
            self._store(a["hid"], run=a["run"], k=a["k"], k_err=a["k_err"], failed=str(e))
        except Exception as e:  # noqa: BLE001
            log("power calibration failed:", repr(e))
            self._store(a["hid"], run=a["run"], k=a["k"], k_err=a["k_err"], failed="an error on the dashboard's side")
        finally:
            self.active = None

    def _sample(self, a):
        """Fill samples until the machine has been back for a while. Sets a["down"] and a["up"]."""
        sp, t0, misses, hits = self.speed, time.time(), [], []
        a["down"] = a["up"] = None
        while not a["stop"]:
            now = time.time()
            if now - t0 > 2700 / sp or (not a["off_seen"] and now - t0 > 900 / sp):
                break
            if a["down"] and not a["up"] and now - a["down"] > 1500 / sp:
                break       # still off; the normal offline alert takes over
            if a["up"] and now - a["up"] > 345 / sp:
                break
            try:
                r = read_fronius(self.url, 4)
                if r["pv"] > 20:
                    raise ValueError("the solar panels started producing")
                if r["grid"] is not None:
                    a["samples"].append((time.time(), r["grid"] + r["pv"]))
            except (OSError, KeyError):
                pass
            if a["off_seen"]:
                ok = ping(a["addr"], 1)[0]
                now = time.time()
                if ok:
                    hits, misses = hits + [now], []
                else:
                    misses, hits = misses + [now], []
                if not a["down"] and len(misses) >= 3:
                    a["down"] = misses[0]
                if a["down"] and not a["up"] and len(hits) >= 2:
                    a["up"] = hits[0]
            time.sleep(self.PING_GAP / sp)
        if not a["stop"] and not a["down"]:
            raise ValueError("the machine never turned off")

    @staticmethod
    def solve(samples, own, a, sp=1.0):
        """Base load in watts and how far off it may be, from the drop and the climb."""
        med = statistics.median

        def window(t0, t1, near_end):
            """(level, unsteadiness) of the house. If something switched inside the window,
            only the part next to the machine's own change counts."""
            w = [v for t, v in samples if t0 <= t <= t1]
            for _ in range(3):
                if len(w) < 12:
                    break
                step, at = max((abs(med(w[:i]) - med(w[i:])), i) for i in range(6, len(w) - 5))
                if step <= 12:
                    break
                w = w[at + 1:] if near_end else w[:at - 1]
            if len(w) < 6:
                return None
            half = len(w) // 2
            return med(w), abs(med(w[:half]) - med(w[half:])) / 2

        k, off, down, up = a["k"], a["off_seen"], a["down"], a["up"]
        found = []
        before, after = window(off - 80 / sp, off + 6 / sp, True), window(down + 15 / sp, down + 105 / sp, False)
        if before and after and a["idle_own"] is not None:
            found.append((before[0] - after[0] - k * a["idle_own"], max(before[1], after[1])))
        if up:
            # the clock was set about 8 s after "off" was seen and starts the machine 420 s later
            wake = min(off + 420 / sp, up - 5 / sp)
            dark = window(max(down + 15 / sp, wake - 90 / sp), wake, True)
            back = window(up + 120 / sp, up + 345 / sp, False)
            mine = [w for t, w in own if up + 150 / sp <= t <= up + 360 / sp]
            if dark and back and mine:
                found.append((back[0] - dark[0] - k * statistics.mean(mine), max(dark[1], back[1])))
        if not found:
            raise ValueError("the house meter gave too few readings")
        busy = "something in the house switched on or off at the same moment. Try again on a quieter evening"
        found = [f for f in found if f[1] <= 12]
        if not found:
            raise ValueError(busy)
        lone = len(found) == 1
        if len(found) == 2 and abs(found[0][0] - found[1][0]) > 24:
            # something else switched while the machine was between on and off. Usually only
            # one of the two answers is possible for a single computer without its processor.
            likely = [f for f in found if 8 <= f[0] <= 100]
            if len(likely) == 1:
                found, lone = likely, True
        weight = [1 / max(e, 2.0) ** 2 for _, e in found]
        base = sum(b * w for (b, _), w in zip(found, weight)) / sum(weight)
        err = max([8.0 if lone else 1.5] + [abs(b - base) for b, _ in found] + [min(e for _, e in found)])
        if err > 12 or -300 < base < 2:
            raise ValueError(busy)
        if not 2 <= base <= 300:
            raise ValueError(f"the result makes no sense ({base:.0f} W). Is this machine behind the solar system's meter?")
        return base, err


class HostReader:
    def __init__(self, cal=None):
        self.prev_cpu = {}
        self.local_cpu = None
        self.cal = cal

    def read(self, h):
        kind = h["kind"]
        if kind == "agent":
            hdr = {"Authorization": f"Bearer {h['token']}"} if h.get("token") else {}
            if self.cal:
                hdr.update(self.cal.header(h["id"]))
            url = h["agent"].rstrip("/")
            if not url.endswith(".json"):
                url += "/metrics.json"
            _, body = http_get(url, timeout=h.get("timeout", 5), headers=hdr)
            return json.loads(body)
        if kind == "exporter":
            return self._exporter(h)
        if kind == "local":
            return self._local()
        return {}

    def _local(self):
        for d in (os.path.join(HERE, "agent"), os.path.join(HERE, "..", "agent")):
            if os.path.exists(os.path.join(d, "agent.py")):
                sys.path.insert(0, d)
                break
        import agent  # noqa: E402 - optional, only when a host is marked local
        if self.local_cpu is None:
            self.local_cpu = getattr(agent, "Sampler", None) or agent.CpuSampler
            self.local_cpu = self.local_cpu()
            self.local_cpu.start()
            if hasattr(agent, "SYSINFO") and hasattr(agent, "system_info"):
                agent.SYSINFO.update(agent.system_info())
        return agent.snapshot(self.local_cpu)

    def _exporter(self, h):
        _, body = http_get(h["exporter"], timeout=h.get("timeout", 5), limit=8 << 20)
        m = parse_prom(body.decode("utf-8", "replace"))

        def one(name):
            v = m.get(name)
            return v[0][1] if v else None

        total = idle = 0.0
        for labels, v in m.get("node_cpu_seconds_total", []):
            total += v
            if labels.get("mode") in ("idle", "iowait"):
                idle += v
        cpu = None
        prev = self.prev_cpu.get(h["id"])
        if prev and total > prev[0]:
            dt, di = total - prev[0], idle - prev[1]
            cpu = round(max(0.0, min(100.0, 100.0 * (dt - di) / dt)), 1)
        self.prev_cpu[h["id"]] = (total, idle)

        mt, ma = one("node_memory_MemTotal_bytes"), one("node_memory_MemAvailable_bytes")
        disks, seen = [], set()
        sizes = {(l.get("device"), l.get("mountpoint")): (l, v) for l, v in m.get("node_filesystem_size_bytes", [])}
        avail = {(l.get("device"), l.get("mountpoint")): v for l, v in m.get("node_filesystem_avail_bytes", [])}
        free = {(l.get("device"), l.get("mountpoint")): v for l, v in m.get("node_filesystem_free_bytes", [])}
        for key, (l, size) in sizes.items():
            if l.get("fstype") in ("tmpfs", "ramfs", "squashfs", "overlay", "nsfs") or size < 1 << 30:
                continue
            mp = l.get("mountpoint", "")
            if mp.startswith(("/boot", "/run", "/snap", "/var/lib/docker")) or key[0] in seen:
                continue
            seen.add(key[0])
            used = size - free.get(key, 0)
            denom = used + avail.get(key, 0)
            disks.append({"mount": mp, "total": size, "used": used,
                          "pct": round(100 * used / denom, 1) if denom else None})
        temps = [v for l, v in m.get("node_hwmon_temp_celsius", []) if 0 < v < 150]
        boot, now = one("node_boot_time_seconds"), one("node_time_seconds")
        return {
            "cpu_pct": cpu,
            "cores": len({l.get("cpu") for l, _ in m.get("node_cpu_seconds_total", [])}) or None,
            "load1": one("node_load1"),
            "mem_total": mt,
            "mem_used": (mt - ma) if mt and ma is not None else None,
            "mem_pct": round(100 * (mt - ma) / mt, 1) if mt and ma is not None else None,
            "temp_c": round(max(temps), 1) if temps else None,
            "uptime_s": int(now - boot) if boot and now else None,
            "disks": sorted(disks, key=lambda d: d["mount"]),
        }


# --------------------------------------------------------------------------
# Power: smart plugs and UPS
# --------------------------------------------------------------------------

def read_plug(p, timeout=5):
    """Return watts from a smart plug or meter, or None."""
    t = p.get("type", "shelly")
    url = p.get("url", "").rstrip("/")
    if t == "shelly":  # Gen 2+ (Plus, Pro, Gen 3/4)
        _, b = http_get(f"{url}/rpc/Switch.GetStatus?id={int(p.get('channel', 0))}", timeout)
        return float(json.loads(b)["apower"])
    if t == "shelly_gen1":
        _, b = http_get(f"{url}/status", timeout)
        return float(json.loads(b)["meters"][int(p.get("channel", 0))]["power"])
    if t == "tasmota":
        _, b = http_get(f"{url}/cm?cmnd=Status%2010", timeout)
        return float(json.loads(b)["StatusSNS"]["ENERGY"]["Power"])
    if t == "homeassistant":
        ent = urllib.parse.quote(p["entity"])
        _, b = http_get(f"{url}/api/states/{ent}", timeout,
                        headers={"Authorization": f"Bearer {p['token']}"})
        return float(json.loads(b)["state"])
    raise ValueError(f"unknown power type {t}")


def nut_vars(addr, ups_name, timeout=5, user="", password=""):
    host, _, port = addr.rpartition(":") if ":" in addr else (addr, "", "3493")
    with socket.create_connection((host or addr, int(port or 3493)), timeout=timeout) as s:
        f = s.makefile("rwb")
        if user:
            f.write(f"USERNAME {user}\nPASSWORD {password}\n".encode())
            f.flush()
            f.readline()
            f.readline()
        f.write(f"LIST VAR {ups_name}\n".encode())
        f.flush()
        out = {}
        while True:
            line = f.readline().decode("utf-8", "replace").strip()
            if not line:
                raise ConnectionError("NUT closed the connection")
            if line.startswith("ERR"):
                raise ConnectionError(f"NUT: {line}")
            if line.startswith("END LIST"):
                break
            m = re.match(r'VAR \S+ (\S+) "(.*)"', line)
            if m:
                out[m.group(1)] = m.group(2)
        try:
            f.write(b"LOGOUT\n")
            f.flush()
        except OSError:
            pass
        return out


def read_ups(u):
    v = nut_vars(u["nut"], u.get("ups", "ups"), u.get("timeout", 5), u.get("username", ""), u.get("password", ""))

    def num(k):
        try:
            return float(v[k])
        except (KeyError, ValueError):
            return None

    load = num("ups.load")
    watts = num("ups.realpower")
    nominal = num("ups.realpower.nominal") or u.get("nominal_watts")
    if watts is None and load is not None and nominal:
        watts = round(load / 100 * float(nominal), 1)
    status = v.get("ups.status", "")
    return {
        "status": status,
        "onbatt": "OB" in status.split(),
        "lowbatt": "LB" in status.split(),
        "load": load,
        "watts": watts,
        "charge": num("battery.charge"),
        "runtime_s": num("battery.runtime"),
        "model": v.get("device.model") or v.get("ups.model", ""),
    }


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------

class Alerter:
    muted = None   # set by the Monitor: ref -> True while alerts for it are paused

    def __init__(self, cfg, store):
        self.a = cfg["alerts"]
        self.store = store
        self.quiet = False  # --once: record and print, but don't notify

    def channels(self):
        a, out = self.a, []
        if a.get("ntfy_url"):
            out.append("ntfy")
        if a.get("gotify_url") and a.get("gotify_token"):
            out.append("gotify")
        if a.get("webhook_url"):
            out.append("webhook")
        if a.get("discord_bot_token") and a.get("discord_user_id"):
            out.append("discord")
        if a.get("telegram_bot_token") and a.get("telegram_chat_id"):
            out.append("telegram")
        if a.get("email", {}).get("smtp_host"):
            out.append("email")
        return out

    batch = None   # while a round is being taken in: alerts wait here, then go out grouped

    def send(self, level, ref, title, body, record=True, kind=None):
        paused = bool(self.muted and self.muted(ref))
        if paused:
            body += " Not sent: alerts are paused for this."
        if record:
            self.store.write("INSERT INTO events VALUES (?,?,?,?,?)", [(int(time.time()), level, ref, title, body)])
        log(f"[{level}] {title} - {body}")
        if self.quiet or paused:
            return
        if self.batch is not None:
            self.batch.append({"level": level, "ref": str(ref or ""), "title": title, "body": body, "kind": kind})
            return
        self.notify(level, title, body, ref)

    def notify(self, level, title, body, ref=None):
        threading.Thread(target=self._send_all, args=(level, title, body, ref), daemon=True).start()

    target = None   # set by the Monitor: alert ref -> item id that a Mute button can pause, or None

    def _send_all(self, level, title, body, ref=None):
        for ch in self.channels():
            try:
                if ch == "discord":
                    self._discord(level, title, body, ref)
                    continue
                getattr(self, "_" + ch)(level, title, body)
            except Exception as e:  # noqa: BLE001
                log(f"alert via {ch} failed: {_short_err(e)}")

    def _post(self, url, data, headers=None, timeout=10):
        if isinstance(data, (dict, list)):
            data = json.dumps(data).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()

    def _ntfy(self, level, title, body):
        # Header values must be latin-1, so non-ASCII titles (emoji) go RFC 2047 encoded,
        # which ntfy decodes.
        enc = title if title.isascii() else "=?UTF-8?B?" + base64.b64encode(title.encode()).decode() + "?="
        h = {"Title": enc,
             "Priority": {"critical": "5", "warning": "4"}.get(level, "3"),
             "Tags": {"critical": "rotating_light", "warning": "warning", "ok": "white_check_mark"}.get(level, "information_source")}
        if self.a.get("ntfy_token"):
            h["Authorization"] = f"Bearer {self.a['ntfy_token']}"
        if self.a.get("dashboard_url"):
            h["Click"] = self.a["dashboard_url"]
        self._post(self.a["ntfy_url"], body.encode(), h)

    def _gotify(self, level, title, body):
        url = self.a["gotify_url"].rstrip("/") + "/message"
        self._post(url, {"title": title, "message": body,
                         "priority": {"critical": 8, "warning": 6}.get(level, 4)},
                   {"X-Gotify-Key": self.a["gotify_token"]})

    def _discord_embed(self, level, title, body):
        e = {"title": title, "description": body,
             "color": {"critical": 0xDC3C3D, "warning": 0xFBB315, "ok": 0x0AAC23}.get(level, 0x8F7AA8),
             "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if self.a.get("dashboard_url"):
            e["url"] = self.a["dashboard_url"]
        return {"embeds": [e]}

    def _discord(self, level, title, body, ref=None):
        """Direct message from your own bot. See README, "Discord DMs"."""
        # Discord asks API clients for a "DiscordBot (url, version)" user agent.
        hdr, api = self._discord_hdr(), self._discord_base()
        self._discord_dm()
        self._discord_step = "sending the message"
        msg = self._discord_embed(level, title, body)
        iid = self.target(ref) if self.target and ref and level != "ok" else None
        if iid and self.a.get("discord_commands", True):
            msg["components"] = [{"type": 1, "components": [
                {"type": 2, "style": 2, "label": "Mute 1 h", "custom_id": f"mute:{iid}:1h"},
                {"type": 2, "style": 2, "label": "Mute 1 day", "custom_id": f"mute:{iid}:1d"},
                {"type": 2, "style": 2, "label": "Details", "custom_id": f"show:{iid}"}]}]
        self._post(f"{api}/channels/{self._dm_channel}/messages", msg, hdr)

    def _discord_hdr(self):
        return {"Authorization": f"Bot {self.a['discord_bot_token']}", "User-Agent": DISCORD_UA}

    def _discord_base(self):
        return getattr(self, "discord_api", "https://discord.com/api/v10")

    def _discord_dm(self):
        hdr, api = self._discord_hdr(), self._discord_base()
        if not getattr(self, "_dm_channel", None):
            self._discord_step = "opening a DM with you"
            req = urllib.request.Request(f"{api}/users/@me/channels", method="POST",
                                         data=json.dumps({"recipient_id": str(self.a["discord_user_id"]).strip()}).encode(),
                                         headers={"Content-Type": "application/json", **hdr})
            with urllib.request.urlopen(req, timeout=10) as r:
                self._dm_channel = json.loads(r.read())["id"]
        return self._dm_channel

    def discord_reply(self, res, ref_id=None):
        body = discord_payload(res)
        if ref_id:
            body["message_reference"] = {"message_id": ref_id, "fail_if_not_exists": False}
        self._post(f"{self._discord_base()}/channels/{self._discord_dm()}/messages", body, self._discord_hdr())

    def _webhook(self, level, title, body):
        url = self.a["webhook_url"]
        host = urllib.parse.urlparse(url).hostname or ""
        if host.endswith(("discord.com", "discordapp.com")):
            payload = self._discord_embed(level, title, body)
            return self._post(url, payload, {"User-Agent": DISCORD_UA})
        elif host.endswith("slack.com"):
            payload = {"text": f"*{title}*\n{body}"}
        else:
            payload = {"level": level, "title": title, "message": body, "time": int(time.time())}
        self._post(url, payload)

    def _telegram(self, level, title, body):
        url = f"https://api.telegram.org/bot{self.a['telegram_bot_token']}/sendMessage"
        self._post(url, {"chat_id": self.a["telegram_chat_id"], "text": f"{title}\n{body}"})

    def _email(self, level, title, body):
        e = self.a["email"]
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = e.get("from", e.get("username", ""))
        to = e.get("to", [])
        msg["To"] = ", ".join(to if isinstance(to, list) else [to])
        msg.set_content(body + ("\n\n" + self.a["dashboard_url"] if self.a.get("dashboard_url") else ""))
        port = int(e.get("smtp_port", 587))
        if port == 465:
            s = smtplib.SMTP_SSL(e["smtp_host"], port, timeout=15)
        else:
            s = smtplib.SMTP(e["smtp_host"], port, timeout=15)
            if e.get("starttls", True):
                s.starttls()
        with s:
            if e.get("username"):
                s.login(e["username"], e.get("password", ""))
            s.send_message(msg)


class WebSocket:
    """A small WebSocket client (standard library only), enough for Discord's gateway."""

    def __init__(self, host, port=443, tls=True, path="/?v=10&encoding=json", timeout=15):
        raw = socket.create_connection((host, port), timeout=timeout)
        self.s = ssl.create_default_context().wrap_socket(raw, server_hostname=host) if tls else raw
        self.buf, self.lock = b"", threading.Lock()
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
                        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                        f"User-Agent: {UA}\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buf:
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("gateway closed during handshake")
            self.buf += chunk
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("gateway refused the WebSocket upgrade")

    def settimeout(self, t):
        self.s.settimeout(t)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("gateway closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        data = b""
        while True:
            b1, b2 = self._read(2)
            ln = b2 & 0x7F
            if ln == 126:
                ln = int.from_bytes(self._read(2), "big")
            elif ln == 127:
                ln = int.from_bytes(self._read(8), "big")
            mask = self._read(4) if b2 & 0x80 else None
            payload = self._read(ln)
            if mask:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            op = b1 & 0x0F
            if op == 8:
                code = int.from_bytes(payload[:2], "big") if len(payload) >= 2 else 0
                e = ConnectionError(f"gateway closed ({code}): " + {4004: "the bot token is wrong"}.get(
                    code, payload[2:].decode("utf-8", "replace")))
                e.code = code
                raise e
            if op == 9:
                self.send(payload, op=10)   # ping -> pong
                continue
            if op == 10:
                continue
            data += payload
            if b1 & 0x80:
                return json.loads(data)

    def send(self, obj, op=1):
        payload = json.dumps(obj).encode() if op == 1 else obj
        mask, ln = os.urandom(4), len(payload)
        if ln < 126:
            hdr = bytes([0x80 | op, 0x80 | ln])
        elif ln < 65536:
            hdr = bytes([0x80 | op, 0x80 | 126]) + ln.to_bytes(2, "big")
        else:
            hdr = bytes([0x80 | op, 0x80 | 127]) + ln.to_bytes(8, "big")
        with self.lock:
            self.s.sendall(hdr + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(payload)))

    def close(self):
        try:
            self.send((1000).to_bytes(2, "big"), op=8)
        except OSError:
            pass
        try:
            self.s.close()
        except OSError:
            pass


def discord_gateway_identify(token, timeout=15, host="gateway.discord.gg", port=443, tls=True):
    """Log the bot in to Discord's gateway once and return its username.
    Discord only lets a bot send messages after it has connected to the gateway at least once."""
    ws = WebSocket(host, port, tls, timeout=timeout)
    try:
        hello = ws.recv()
        if hello.get("op") != 10:
            raise ConnectionError("unexpected first message from the gateway")
        ws.send({"op": 2, "d": {"token": token, "intents": 0,
                                "properties": {"os": "linux", "browser": UA, "device": UA}}})
        while True:
            m = ws.recv()
            if m.get("t") == "READY":
                u = m["d"]["user"]
                return u.get("global_name") or u.get("username", "bot")
    finally:
        ws.close()


def discord_payload(res):
    """A command's answer (text or card) as a Discord message body."""
    if not isinstance(res, dict):
        return {"content": str(res)[:1990], "allowed_mentions": {"parse": []}}
    e = {"title": str(res.get("title") or "")[:256], "description": str(res.get("description") or "")[:4000],
         "color": res.get("color") or 0x8F7AA8}
    if res.get("url"):
        e["url"] = res["url"]
    if res.get("fields"):
        e["fields"] = [{"name": str(n)[:256], "value": (str(v) or "–")[:1024], "inline": bool(inl)} for n, v, inl in res["fields"][:25]]
    out = {"embeds": [e], "allowed_mentions": {"parse": []}, "components": []}
    btns = [{"type": 2, "style": 2, "label": str(lab)[:80], "custom_id": str(cid)[:100]} for lab, cid in (res.get("buttons") or [])]
    if res.get("url"):
        btns.append({"type": 2, "style": 5, "label": "Open dashboard", "url": res["url"]})
    for i in range(0, min(len(btns), 25), 5):
        out["components"].append({"type": 1, "components": btns[i:i + 5]})
    return out


DURATIONS = [("15 minutes", "15m"), ("30 minutes", "30m"), ("1 hour", "1h"), ("2 hours", "2h"), ("6 hours", "6h"),
             ("12 hours", "12h"), ("1 day", "1d"), ("3 days", "3d"), ("1 week", "7d")]
_NAME = {"type": 3, "name": "name", "description": "Start typing a name", "required": True, "autocomplete": True}
SLASH_COMMANDS = [
    {"name": "status", "description": "What's down, offline or needs a look"},
    {"name": "host", "description": "One machine: CPU, memory, disks, updates, VMs, containers", "options": [_NAME]},
    {"name": "service", "description": "One service: state, response time, uptime, last problem", "options": [_NAME]},
    {"name": "players", "description": "Who's online on your Minecraft servers"},
    {"name": "containers", "description": "Docker containers, stopped ones first",
     "options": [{**_NAME, "required": False, "description": "Only this host (all if left out)"}]},
    {"name": "vms", "description": "Proxmox VMs and LXCs"},
    {"name": "backups", "description": "Last backup run and VMs without a recent backup"},
    {"name": "internet", "description": "Your home internet: latency, packet loss, speed, outages"},
    {"name": "solar", "description": "Your solar panels: power now, today's energy, the grid"},
    {"name": "alerts", "description": "The last alerts"},
    {"name": "mute", "description": "Pause alerts for a host, a service or everything",
     "options": [{"type": 3, "name": "what", "description": "Start typing a name", "required": True, "autocomplete": True},
                 {"type": 3, "name": "for", "description": "How long (1 hour if left out)",
                  "choices": [{"name": n, "value": v} for n, v in DURATIONS]}]},
    {"name": "unmute", "description": "Turn alerts back on",
     "options": [{"type": 3, "name": "what", "description": "What to unmute, or everything", "required": True, "autocomplete": True}]},
    {"name": "mutes", "description": "What's paused, and for how long"},
    {"name": "updates", "description": "Machines running an older version, with the command for each"},
    {"name": "help", "description": "What the bot can do"},
]
for _c in SLASH_COMMANDS:
    _c.update(type=1, contexts=[0, 1, 2], integration_types=[0, 1])


class DiscordGateway:
    """Stays connected to Discord so slash commands and DMs get answered right away.
    Only interactions and DMs are received (no privileged intents needed)."""

    def __init__(self, mon, host="gateway.discord.gg", port=443, tls=True):
        self.mon, self.a = mon, mon.cfg["alerts"]
        self.token, self.me = self.a["discord_bot_token"], str(self.a["discord_user_id"]).strip()
        self.host, self.port, self.tls = host, port, tls
        self.seq, self.registered, self.app_id = None, False, None

    def _api(self, method, path, body=None):
        al = self.mon.alerter
        req = urllib.request.Request(al._discord_base() + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", **al._discord_hdr()})
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return json.loads(raw) if raw else None

    def run(self):
        delay = 5
        while True:
            t0 = time.time()
            try:
                self._session()
            except Exception as e:  # noqa: BLE001
                if getattr(e, "code", None) in (4004, 4010, 4011, 4012, 4013, 4014):
                    log(f"Discord commands stopped: {e}")
                    return
                if time.time() - t0 > 120:
                    delay = 5
                else:
                    log(f"Discord connection dropped ({_short_err(e)}), reconnecting in {delay} s")
                    delay = min(delay * 2, 300)
            time.sleep(delay)

    def _session(self):
        ws = WebSocket(self.host, self.port, self.tls)
        stop = threading.Event()
        try:
            hello = ws.recv()
            interval = hello["d"]["heartbeat_interval"] / 1000
            ws.settimeout(interval + 30)

            def beat():
                if stop.wait(interval * random.random()):
                    return
                while not stop.is_set():
                    try:
                        ws.send({"op": 1, "d": self.seq})
                    except OSError:
                        return
                    if stop.wait(interval):
                        return
            threading.Thread(target=beat, daemon=True).start()
            ws.send({"op": 2, "d": {"token": self.token, "intents": 1 << 12,   # DIRECT_MESSAGES
                                    "properties": {"os": "linux", "browser": UA, "device": UA}}})
            while True:
                m = ws.recv()
                op = m.get("op")
                if m.get("s") is not None:
                    self.seq = m["s"]
                if op == 1:
                    ws.send({"op": 1, "d": self.seq})
                elif op in (7, 9):
                    return   # Discord asks for a new connection
                elif op == 0:
                    try:
                        self._dispatch(m.get("t"), m.get("d") or {})
                    except Exception as e:  # noqa: BLE001
                        log(f"Discord command failed: {_short_err(e)}")
        finally:
            stop.set()
            ws.close()

    def _dispatch(self, t, d):
        if t == "READY":
            self.app_id = (d.get("application") or {}).get("id")
            if not self.registered and self.app_id:
                try:
                    # guild and user install: as a user-installed app the commands show in DMs with the bot
                    self._api("PUT", f"/applications/{self.app_id}/commands", SLASH_COMMANDS)
                    note = ""
                except urllib.error.HTTPError as e:
                    if e.code != 400:
                        raise
                    self._api("PUT", f"/applications/{self.app_id}/commands",
                              [{**c, "integration_types": [0]} for c in SLASH_COMMANDS])
                    note = (" (only in servers: to get them in DMs too, turn on User Install in the Developer Portal "
                            "under Installation, add the app to your account, and restart this)")
                self.registered = True
                log("Discord connected: slash commands /status /mute /unmute /mutes /updates /help are ready" + note)
        elif t == "INTERACTION_CREATE":
            self._interaction(d)
        elif t == "MESSAGE_CREATE":
            a = d.get("author") or {}
            if d.get("guild_id") or a.get("bot") or str(a.get("id")) != self.me or not (d.get("content") or "").strip():
                return
            self.mon.alerter.discord_reply(self._run(d["content"].strip()), d.get("id"))

    def _run(self, text):
        try:
            return self.mon.discord_command(text)
        except ValueError as e:
            return str(e)

    def _interaction(self, d):
        user = (d.get("member") or {}).get("user") or d.get("user") or {}
        cb = f"/interactions/{d['id']}/{d['token']}/callback"
        data = d.get("data") or {}
        opts = {o.get("name"): o for o in data.get("options") or []}
        private = 64 if d.get("guild_id") else 0   # in a server, only you see the answer
        if d.get("type") == 4:   # autocomplete while typing a name
            focused = next((o for o in opts.values() if o.get("focused")), {})
            choices = self.mon.discord_suggest(data.get("name"), str(focused.get("value") or ""))
            return self._api("POST", cb, {"type": 8, "data": {"choices": choices}})
        if d.get("type") not in (2, 3):
            return
        if str(user.get("id")) != self.me:
            return self._api("POST", cb, {"type": 4, "data": {"content": "Only the owner of this homelab can use these.", "flags": 64}})
        if d.get("type") == 3:   # a button
            cid = str(data.get("custom_id") or "")
            try:
                res = self.mon.discord_button(cid)
            except ValueError as e:
                res = str(e)
            # Refresh and Details replace the card in place; mutes answer underneath
            same = cid.startswith("refresh:")
            return self._api("POST", cb, {"type": 7 if same else 4, "data": {**discord_payload(res), "flags": 0 if same else private}})
        name = data.get("name")
        text = name
        if name == "mute":
            text = f"mute {opts.get('what', {}).get('value', '')} {opts.get('for', {}).get('value', '1h')}"
        elif name == "unmute":
            text = f"unmute {opts.get('what', {}).get('value', '')}"
        elif name in ("host", "service", "containers") and opts.get("name"):
            text = f"{name} {opts['name'].get('value', '')}"
        self._api("POST", cb, {"type": 4, "data": {**discord_payload(self._run(text)), "flags": private}})


# --------------------------------------------------------------------------
# Network discovery ("Scan my network" in the page)
# --------------------------------------------------------------------------
# Runs where the checks run (the probe for a home network). Finds machines that
# answer a ping or a common port, reads agents for their host name, and looks at
# web pages for a title, so the page can offer each one as a one-click add.

SCAN_PORTS = [22, 53, 80, 81, 443, 445, 2022, 2283, 3000, 3001, 3306, 5000, 5001, 5055, 5432, 6767, 7878,
              8000, 8006, 8007, 8080, 8081, 8096, 8123, 8384, 8443, 8686, 8920, 8989, 9000, 9090, 9100,
              9101, 9443, 9696, 25565, 25577, 32400]
LIVE_PORTS = [22, 80, 443, 445, 8006, 9101]
PORT_NAMES = {22: "SSH", 53: "DNS", 81: "Nginx Proxy Manager", 445: "SMB shares", 2022: "Pterodactyl SFTP",
              2283: "Immich", 3000: "Grafana", 3001: "Uptime Kuma", 3306: "MySQL", 5000: "Synology DSM",
              5001: "Synology DSM", 5055: "Overseerr", 5432: "PostgreSQL", 6767: "Bazarr", 7878: "Radarr",
              8006: "Proxmox", 8007: "Proxmox Backup Server", 8096: "Jellyfin", 8123: "Home Assistant",
              8384: "Syncthing", 8686: "Lidarr", 8920: "Jellyfin", 8989: "Sonarr", 9000: "Portainer",
              9090: "Cockpit", 9443: "Portainer", 9696: "Prowlarr", 25565: "Minecraft", 32400: "Plex"}
NOT_WEB = {22, 53, 445, 2022, 3306, 5432, 25565, 25577}
GAME_PORTS = {25565, 25577}
TLS_FIRST = {443, 5001, 8006, 8007, 8443, 8920, 9443}
TITLE_NAMES = ["Proxmox Backup Server", "Proxmox", "Jellyfin", "Pterodactyl", "Portainer", "Home Assistant",
               "Grafana", "TrueNAS", "Pi-hole", "AdGuard Home", "Nextcloud", "Plex", "Immich", "Vaultwarden",
               "Bitwarden", "Gitea", "Forgejo", "Uptime Kuma", "Nginx Proxy Manager", "UniFi", "OPNsense",
               "pfSense", "Synology", "Unraid", "Sonarr", "Radarr", "Prowlarr", "Lidarr", "Bazarr", "qBittorrent",
               "Jellyseerr", "Overseerr", "Paperless", "Syncthing", "Cockpit", "Traefik", "Wings", "Frigate",
               "Node-RED", "Zigbee2MQTT", "Homepage", "Heimdall", "Kavita", "Audiobookshelf", "Navidrome",
               "MinIO", "OpenMediaVault", "Webmin", "Gitlab", "Authentik", "Keycloak", "Tailscale", "Wireguard"]
MAX_SCAN = 1024


def scan_ranges_ok(text):
    """Parse '192.168.1.0/24, 10.0.0.0/24' into networks. Private, at most 1024 addresses in all."""
    nets, total = [], 0
    for part in re.split(r"[\s,]+", str(text or "").strip()):
        if not part:
            continue
        try:
            n = ipaddress.ip_network(part, strict=False)
        except ValueError:
            raise ValueError(f"'{part}' isn't a network like 192.168.1.0/24.")
        if n.version != 4 or not n.is_private or n.is_loopback:
            raise ValueError(f"{n} isn't a private home network. Only those can be scanned.")
        total += n.num_addresses
        nets.append(n)
    if not nets:
        raise ValueError("Enter the network to scan, like 192.168.1.0/24.")
    if total > MAX_SCAN:
        raise ValueError(f"That's {total} addresses. Scan at most {MAX_SCAN} at once (a /22).")
    return nets


def local_networks():
    """This machine's LANs, read from the host's routing table (also works inside Docker)."""
    root = os.environ.get("HOST_ROOT", "")
    paths = [os.path.join(root, "proc/1/net/route")] if root else []
    paths.append("/proc/net/route")
    for path in paths:
        try:
            with open(path) as f:
                rows = [ln.split() for ln in f.read().splitlines()[1:]]
        except OSError:
            continue
        nets, gws = [], []
        for r in rows:
            if len(r) < 8 or re.match(r"(lo|docker|br-|veth|virbr|cni|flannel|cali|tailscale|wg|tun|tap|fwpr|fwln|fwbr)", r[0]):
                continue
            dest, gw, mask = (ipaddress.IPv4Address(bytes.fromhex(x)[::-1]) for x in (r[1], r[2], r[7]))
            if int(dest) == 0:
                if int(gw):
                    gws.append(gw)
                continue
            try:
                n = ipaddress.ip_network(f"{dest}/{mask}")
            except ValueError:
                continue
            if n.is_private and not n.is_loopback and n.num_addresses > 2:
                nets.append(n if n.prefixlen >= 22 else None)
        out = [n for n in nets if n]
        if not out and gws:   # a big LAN: start with the /24 around the router
            out = [ipaddress.ip_network(f"{gws[0]}/24", strict=False)]
        if out:
            return sorted({str(n) for n in out})
    return []


def _tcp_open(ip, port, timeout=0.6):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _web_info(ip, port):
    """(url, title, server header) for a web UI on this port, or None."""
    order = ("https", "http") if port in TLS_FIRST else ("http", "https")
    for scheme in order:
        url = f"{scheme}://{ip}" + ("" if (scheme, port) in (("http", 80), ("https", 443)) else f":{port}")
        try:
            req = urllib.request.Request(url + "/", headers={"User-Agent": UA})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=_ssl_ctx(False)))
            try:
                r = opener.open(req, timeout=3)
                code, body, server = r.status, r.read(65536), r.headers.get("Server", "")
            except urllib.error.HTTPError as e:
                code, body, server = e.code, e.read(65536), e.headers.get("Server", "")
        except Exception:  # noqa: BLE001
            continue
        m = re.search(rb"<title[^>]*>(.*?)</title>", body, re.I | re.S)
        title = re.sub(r"\s+", " ", m.group(1).decode("utf-8", "replace")).strip()[:80] if m else ""
        return {"url": url, "title": title, "server": server[:60], "code": code}
    return None


def _guess_name(port, web):
    text = " ".join(filter(None, [web.get("title", ""), web.get("server", "")])) if web else ""
    for n in TITLE_NAMES:
        if n.lower() in text.lower():
            return n
    if port in PORT_NAMES:
        return PORT_NAMES[port]
    if web and web.get("title") and not re.search(r"^(index of|welcome|error|404|403|401|login|sign in)", web["title"], re.I):
        return web["title"][:40]
    return f"Web on port {port}" if web else f"Port {port}"


def _rdns(ip):
    try:
        name = socket.gethostbyaddr(ip)[0]
    except (OSError, UnicodeError):
        return ""
    return name.split(".")[0] if not re.fullmatch(r"[\d.]+", name) else ""


def discover(nets, progress=None):
    """Scan private networks. Returns a list of devices with suggested host and services."""
    ips = [str(ip) for n in nets for ip in (n.hosts() if n.num_addresses > 2 else n)]
    with ThreadPoolExecutor(max_workers=128) as ex:
        # 1. who's there: a ping, or one of a few common ports
        def alive(ip):
            if ping(ip, 1)[0]:
                return True
            return any(_tcp_open(ip, p, 0.5) for p in LIVE_PORTS)
        live = [ip for ip, ok in zip(ips, ex.map(alive, ips)) if ok]
        if progress:
            progress(f"{len(live)} devices answer. Checking their ports…")
        # 2. which common ports are open on them
        pairs = [(ip, p) for ip in live for p in SCAN_PORTS]
        opened = {}
        for (ip, p), ok in zip(pairs, ex.map(lambda x: _tcp_open(*x), pairs)):
            if ok:
                opened.setdefault(ip, []).append(p)

        # 3. look closer: agent, web page titles, names
        def detail(ip):
            ports = opened.get(ip, [])
            dev = {"ip": ip, "name": _rdns(ip), "agent": None, "exporter": 9100 in ports, "services": []}
            if 9101 in ports:
                try:
                    _, body = http_get(f"http://{ip}:9101/metrics.json", timeout=3)
                    d = json.loads(body)
                    dev["agent"] = {"hostname": str(d.get("hostname") or "")[:60], "profile": str(d.get("profile") or "")[:20],
                                    "virt": str(d.get("virt") or "")[:20]}
                except urllib.error.HTTPError as e:
                    dev["agent"] = {"hostname": "", "profile": "", "virt": "", "token": e.code in (401, 403)}
                except Exception:  # noqa: BLE001
                    pass
            for p in ports:
                if p in (9100, 9101):
                    continue
                if p in GAME_PORTS:
                    r = check_minecraft({"address": ip, "port": p, "timeout": 3})
                    if r[0]:
                        ver = r[3].get("version", "")
                        name = "Velocity" if "velocity" in ver.lower() else "Minecraft"
                        dev["services"].append({"port": p, "check": "minecraft", "title": ver,
                                                "name": f"{name} ({ver})" if ver and name == "Minecraft" else name})
                        continue
                web = None if p in NOT_WEB else _web_info(ip, p)
                if web:
                    dev["services"].append({"port": p, "check": "http", "url": web["url"], "title": web["title"],
                                            "name": _guess_name(p, web)})
                else:
                    dev["services"].append({"port": p, "check": "tcp", "name": _guess_name(p, None)})
            if not dev["name"]:
                named = [x["name"] for x in dev["services"] if x["check"] == "http" and not x["name"].startswith("Web on")]
                dev["name"] = (dev["agent"] or {}).get("hostname") or (named[0] if named else "")
            elif dev["agent"] and dev["agent"].get("hostname"):
                dev["name"] = dev["agent"]["hostname"]
            return dev
        devices = list(ex.map(detail, live))
    return devices[:256]


# --------------------------------------------------------------------------
# Monitor loop
# --------------------------------------------------------------------------

SVC_META = ("id", "name", "group", "check", "target", "link", "host", "alert", "ui", "public_url", "containers")
HOST_META = ("id", "name", "kind", "link", "disk_warn", "temp_warn", "drive_temp_warn", "guest_alerts", "alert", "has_power", "ui", "addr")
UPS_META = ("id", "name")
KINDS = {"services": SVC_META, "hosts": HOST_META, "ups": UPS_META}


class Monitor:
    """Runs checks, keeps live state, writes history and decides on alerts.

    Everything it shows lives in self.items, keyed by a global id. Items from this
    machine's own config use their plain id; items reported by a probe are
    prefixed with "<probe name>." so two sites can both have a "nas".
    """

    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self.mode = cfg["general"]["mode"]
        self.thr = int(cfg["alerts"]["fail_threshold"])
        self.alerter = Alerter(cfg, store)
        self.power_cal = PowerCalibration(cfg["general"]["data_dir"], (cfg.get("solar") or {}).get("url"),
                                          float(os.environ.get("CAL_SPEED", "1")))
        self.hosts = HostReader(self.power_cal)
        self.pool = ThreadPoolExecutor(max_workers=16)
        self.lock = threading.RLock()
        self.svc, self.host, self.ups = {}, {}, {}   # gid -> live state
        self.flags = {}       # alert flags, e.g. ("disk", hid, mount) -> True
        self._disk_slot = {}  # host -> last half-hour a disk usage row was stored
        self.ptero_client = Pterodactyl(cfg["pterodactyl"]) if cfg.get("pterodactyl") else None
        self.ptero = {}       # source ("" or probe name) -> what its panel reported
        self.guest_prev = {}  # (hid, vmid) -> last seen status
        self.started = int(time.time())
        self.last_tick = None
        self._last_prune = 0
        self.items = {k: {} for k in KINDS}
        loc = cfg["general"]["location"]
        for kind in KINDS:
            for it in cfg[kind]:
                self.items[kind][it["id"]] = {**{k: it.get(k) for k in KINDS[kind]}, "location": loc, "source": ""}
        self.probes = {p["name"]: {"label": p["label"], "token": p["token"], "last": None, "interval": None,
                                   "alerted": False, "version": "", "rev": None} for p in cfg["probes"]}
        # what config.toml lists; hosts and services added in the page come on top
        self.base = {"hosts": list(cfg["hosts"]), "services": list(cfg["services"])}
        self.public = []            # server: public URL checks derived from services
        self.discovery = {}         # site -> latest scan: id, range, status, msg, ts, devices
        self._push_lock = threading.Lock()
        self.latest, self._latest_checked = VERSION, 0
        self.latest_agent = bundled_agent_version()
        self._push_failed_since, self._server_alerted = None, False
        self._disc_pending = None   # probe: scan news to send with the next report
        en = cfg["internet"].get("enabled", "auto")
        if en == "auto":
            en = self.mode == "probe" or not self.probes
        self.inet_mon = InternetMonitor(cfg["internet"]) if en is True else None
        self.inet = {}              # site ("" or probe name) -> internet connection state
        self.forecast = {}          # host -> early warnings: disks filling up, memory creeping up
        self.solar = {}             # site -> latest inverter reading
        self._solar_day = {}        # site -> (day start, Wh so far) cache
        self.smart_base = {}        # "host|drive|counter" -> value last alerted on (or first seen)
        self._smart_alerted = {}    # (host, drive) -> when its counters were last alerted on
        self._last_forecast = 0
        self._speed_req = {}        # server: site -> speed test asked for in the page
        self._speed_seen = None     # probe: last speed test request it started
        self._scan_seen = None
        self.nets = local_networks()
        self._layout_file = os.path.join(cfg["general"]["data_dir"], "layout.json")
        self.layout = {"groups": [], "services": [], "hosts": [], "mute": {}, "public": [], "hidden": {}}
        try:
            with open(self._layout_file) as f:
                lay = json.load(f)
            for k in ("groups", "services", "hosts"):
                self.layout[k] = [str(x) for x in lay.get(k) or []][:2000]
            self.layout["mute"] = {str(k): int(v) for k, v in (lay.get("mute") or {}).items() if _num(v)}
            self.layout["public"] = [str(x) for x in lay.get("public") or []][:2000]
            self.layout["hidden"] = {str(k)[:300]: str(v)[:500] for k, v in (lay.get("hidden") or {}).items()}
        except (OSError, ValueError, AttributeError, TypeError):
            pass
        self.alerter.muted = self.is_muted
        self.alerter.target = self.mute_target
        self._managed_file = os.path.join(cfg["general"]["data_dir"], "managed.json")
        self.managed = {"rev": "", "hosts": [], "services": []}
        self._load_managed()
        self.apply_managed()
        # probe mode: rounds waiting to be sent to the server
        self.outbox = deque(maxlen=max(10, 2 * 86400 // cfg["general"]["interval"]))
        self._push_ok = None
        self._state_file = os.path.join(cfg["general"]["data_dir"], "alert_state.json")
        self._load_alert_state()

    # Alert state survives restarts, so an update doesn't re-send "disk full" or
    # "on battery", and an outage that spans a restart still gets its recovery message.
    def _load_alert_state(self):
        try:
            with open(self._state_file) as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return
        self.flags = {tuple(k.split("\x1f")): True for k in saved.get("flags", [])}
        for kind, target in (("svc", self.svc), ("host", self.host)):
            for ident, v in saved.get(kind, {}).items():
                target[ident] = {"alerted": True, "down_at": v.get("down_at"), "fails": v.get("fails", 0),
                                 "up": False, "online": False, "since": v.get("down_at")}
        self.smart_base = {str(k): int(v) for k, v in (saved.get("smart") or {}).items() if isinstance(v, int)}
        for site, v in (saved.get("inet") or {}).items():
            if isinstance(v, dict) and v.get("ip"):
                self.inet[site] = {"ip": str(v["ip"]), "ip_since": v.get("ip_since")}
        for name, v in saved.get("probes", {}).items():
            if name in self.probes:
                self.probes[name].update(alerted=v.get("alerted", False), last=v.get("last"))

    def _save_alert_state(self):
        data = {"flags": ["\x1f".join(map(str, k)) for k, v in self.flags.items() if v],
                "svc": {i: {"down_at": st.get("down_at"), "fails": st.get("fails", 0)} for i, st in self.svc.items() if st.get("alerted")},
                "host": {i: {"down_at": st.get("down_at"), "fails": st.get("fails", 0)} for i, st in self.host.items() if st.get("alerted")},
                "probes": {n: {"alerted": p["alerted"], "last": p["last"]} for n, p in self.probes.items()},
                "inet": {k: {"ip": v.get("ip"), "ip_since": v.get("ip_since")} for k, v in self.inet.items() if v.get("ip")},
                "smart": self.smart_base}
        tmp = self._state_file + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, self._state_file)
        except OSError as e:
            log("could not save alert state:", e)

    # ---- hosts and services added in the page ----
    @property
    def can_edit(self):
        return self.mode == "server" and bool(self.cfg["general"].get("allow_edit"))

    def _load_managed(self):
        try:
            with open(self._managed_file) as f:
                m = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log("could not read managed.json, ignoring it:", e)
            return
        if isinstance(m, dict):
            self.managed = {"rev": str(m.get("rev") or ""),
                            **{k: [x for x in m.get(k) or [] if isinstance(x, dict) and x.get("id") and x.get("name")]
                               for k in ("hosts", "services")}}

    def _save_managed(self):
        tmp = self._managed_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.managed, f, indent=1)
        os.replace(tmp, self._managed_file)

    def _materialize(self, kind, raw, host_ids):
        """A stored page item as a config entry, or None if it can't be used here."""
        it = {k: v for k, v in raw.items() if k != "site"}
        it["ui"] = True
        try:
            if kind == "hosts":
                return norm_host(it, self.cfg["alerts"])
            if it.get("host") and it["host"] not in host_ids:
                it.pop("host")  # its host was removed; keep checking the service
            return norm_service(it, host_ids)
        except (ValueError, KeyError, TypeError) as e:
            log(f"skipping '{raw.get('name')}' from the page: {e}")
            return None

    def _mine(self, raw):
        # On the server, only site "" is checked here. A probe is sent only its own share.
        return self.mode == "probe" or not raw.get("site")

    def apply_managed(self):
        """Rebuild this machine's own host and service lists: config.toml plus the page's."""
        hosts = list(self.base["hosts"])
        ids = {h["id"] for h in hosts}
        for raw in self.managed["hosts"]:
            if self._mine(raw) and raw["id"] not in ids:
                h = self._materialize("hosts", raw, ids)
                if h:
                    hosts.append(h)
                    ids.add(h["id"])
        svcs = list(self.base["services"])
        sids = {x["id"] for x in svcs}
        for raw in self.managed["services"]:
            if self._mine(raw) and raw["id"] not in sids:
                sv = self._materialize("services", raw, ids)
                if sv:
                    svcs.append(sv)
                    sids.add(sv["id"])
        loc = self.cfg["general"]["location"]
        with self.lock:
            self.cfg["hosts"], self.cfg["services"] = hosts, svcs
            for kind in ("hosts", "services"):
                for gid in [g for g, m in self.items[kind].items() if not m["source"]]:
                    del self.items[kind][gid]
                for it in self.cfg[kind]:
                    self.items[kind][it["id"]] = {**{k: it.get(k) for k in KINDS[kind]}, "location": loc, "source": ""}
            if self.mode == "server":
                for name in self.probes:
                    self._placeholders(name)
                self._sync_public()

    def _sync_public(self):
        """Server: a service with a public_url gets a second check, run here, shown on the same tile."""
        if self.mode != "server":
            return
        want = {}
        for gid, m in self.items["services"].items():
            if gid.startswith("public:") or not m.get("public_url"):
                continue
            pid = "public:" + gid
            try:
                base = {"id": pid, "name": f"{m['name']} public address", "alert": m.get("alert") is not False}
                if m.get("check") in ("tcp", "minecraft"):
                    host, _, port = str(m["public_url"]).rpartition(":")
                    sv = norm_service({**base, "check": m["check"], "address": host, "port": int(port)}, set())
                else:
                    sv = norm_service({**base, "name": f"{m['name']} public URL", "check": "http", "url": str(m["public_url"])}, set())
            except ValueError:
                continue
            sv["parent"] = gid
            want[pid] = sv
        for pid in [g for g in self.items["services"] if g.startswith("public:") and g not in want]:
            del self.items["services"][pid]
        for pid, sv in want.items():
            self.items["services"][pid] = {**{k: sv.get(k) for k in SVC_META}, "location": "", "source": "", "parent": sv["parent"]}
        self.public = list(want.values())

    def _placeholders(self, name):
        """Show a probe's new page items right away, until the probe has picked them up."""
        p = self.probes[name]
        if p["rev"] == self.managed["rev"]:
            return
        prefix = name + "."
        host_ids = {g[len(prefix):] for g in self.items["hosts"] if g.startswith(prefix)}
        for raw in self.managed["hosts"]:
            if raw.get("site") == name:
                host_ids.add(raw["id"])
        for kind in ("hosts", "services"):
            for raw in self.managed[kind]:
                if raw.get("site") != name or prefix + raw["id"] in self.items[kind]:
                    continue
                it = self._materialize(kind, raw, host_ids)
                if not it:
                    continue
                m = {k: it.get(k) for k in KINDS[kind]}
                m["id"] = prefix + it["id"]
                if m.get("host"):
                    m["host"] = prefix + m["host"]
                m["location"], m["source"] = p["label"], name
                self.items[kind][m["id"]] = m

    def is_muted(self, ref):
        ref = str(ref or "")
        if ref.startswith("public:"):
            ref = ref[7:]
        now, mute = time.time(), self.layout["mute"]
        if mute.get("*", 0) > now or mute.get(ref, 0) > now:
            return True
        if ref in self.items["services"]:
            hid = self._service_host(ref)
            return bool(hid and mute.get(hid, 0) > now)
        return False

    def _save_layout(self):
        now = time.time()
        self.layout["mute"] = {k: v for k, v in self.layout["mute"].items() if v > now}
        tmp = self._layout_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.layout, f)
        os.replace(tmp, self._layout_file)

    def manage_info(self):
        """What the page's editor needs: places, their hosts, and the page-added items."""
        with self.lock:
            sites = [{"id": "", "label": self.cfg["general"]["location"] or "This server"}]
            sites += [{"id": n, "label": p["label"], "reporting": not self.probe_stale(n)} for n, p in self.probes.items()]
            hosts = {s["id"]: [] for s in sites}
            for gid, m in self.items["hosts"].items():
                src = m["source"]
                if src in hosts:
                    hosts[src].append({"id": gid[len(src) + 1:] if src else gid, "name": m["name"], "addr": m.get("addr") or ""})
            for raw in self.managed["hosts"]:   # new ones the probe hasn't picked up yet
                lst = hosts.get(raw.get("site") or "")
                if lst is not None and not any(h["id"] == raw["id"] for h in lst):
                    lst.append({"id": raw["id"], "name": raw["name"], "addr": host_addr(raw)})
            for s_ in sites:
                s_["nets"] = self._scan_nets(s_["id"])
            return {"enabled": self.can_edit, "rev": self.managed["rev"], "sites": sites, "site_hosts": hosts,
                    "hosts": self.managed["hosts"], "services": self.managed["services"],
                    "discovery": self.discovery}

    def manage(self, req):
        """Save or delete one page item. Returns a reply for the page; raises ValueError for the person."""
        op, kind = req.get("op"), req.get("kind")
        if op == "order":
            with self.lock:
                for k in ("groups", "services", "hosts"):
                    v = req.get(k)
                    if isinstance(v, list):
                        self.layout[k] = [str(x)[:200] for x in v[:2000]]
                self._save_layout()
            return {"ok": True}
        if op == "share":
            ident = str(req.get("id") or "")
            with self.lock:
                if not any(ident in self.items[k] for k in ("services", "hosts")):
                    raise ValueError("That item isn't there any more. Reload the page.")
                pub = [x for x in self.layout["public"] if x != ident]
                if req.get("on"):
                    pub.append(ident)
                self.layout["public"] = pub
                self._save_layout()
            return {"ok": True}
        if op == "hide":
            # a "Needs attention" row the user has seen: hidden until its text (or signature) changes
            key, sig = str(req.get("key") or "")[:300], str(req.get("sig") or "")[:500]
            if not key:
                raise ValueError("Nothing to hide.")
            with self.lock:
                hid = self.layout["hidden"]
                hid.pop(key, None)
                if req.get("on", True):
                    hid[key] = sig
                while len(hid) > 300:
                    hid.pop(next(iter(hid)))
                self._save_layout()
            return {"ok": True}
        if op == "mute":
            ident, hours = str(req.get("id") or ""), _num(req.get("hours"))
            with self.lock:
                if not any(ident in self.items[k] for k in KINDS) and ident.removeprefix("inet:") not in self.inet \
                        and ident.removeprefix("solar:") not in self.solar:
                    raise ValueError("That item isn't there any more. Reload the page.")
                if hours is None or not 0 <= hours <= 24 * 30:
                    raise ValueError("Pick how long to pause alerts.")
                if hours:
                    self.layout["mute"][ident] = int(time.time() + hours * 3600)
                else:
                    self.layout["mute"].pop(ident, None)
                self._save_layout()
                return {"ok": True, "until": self.layout["mute"].get(ident)}
        if op == "speedtest":
            site = str(req.get("site") or "")
            with self.lock:
                if site not in self.inet:
                    raise ValueError("No internet measurements from there yet.")
                if not site:
                    if not self.inet_mon:
                        raise ValueError("Internet monitoring is off here.")
                    if not self.inet_mon.start_speedtest():
                        raise ValueError("A speed test is already running.")
                    self.inet[""]["testing"] = True
                else:
                    self._speed_req[site] = (f"{time.time_ns():x}", time.time())
                    self.inet[site]["testing"] = True
            return {"ok": True}
        if op == "scan":
            site = str(req.get("site") or "")
            if site and site not in self.probes:
                raise ValueError("Pick where to scan from.")
            with self.lock:
                return {"ok": True, "scan": self.request_scan(site, str(req.get("range") or ""))}
        if kind not in ("hosts", "services") or op not in ("save", "delete"):
            raise ValueError("Unknown request.")
        with self.lock:
            info = self.manage_info()
            sites = {s["id"] for s in info["sites"]}
            items = self.managed[kind]
            ident = str(req.get("id") or "")
            old = next((x for x in items if x["id"] == ident), None) if ident else None
            if ident and not old:
                raise ValueError("That item isn't there any more. Reload the page.")
            note = ""
            if op == "delete":
                items.remove(old)
                gid = (old["site"] + "." if old.get("site") else "") + old["id"]
                (self.svc if kind == "services" else self.host).pop(gid, None)
                self.items[kind].pop(gid, None)
                if kind == "hosts":
                    linked = [x for x in self.managed["services"] if x.get("site") == old.get("site") and x.get("host") == old["id"]]
                    for x in linked:
                        x.pop("host", None)
                    if linked:
                        note = f"{len(linked)} service{'s' if len(linked) != 1 else ''} no longer linked to it."
                result = None
            else:
                site_hosts = {k: {h["id"] for h in v} for k, v in info["site_hosts"].items()}
                item = clean_item(kind, req.get("item"), sites, site_hosts)
                if old:
                    item["id"] = old["id"]
                    items[items.index(old)] = item
                else:
                    taken = {x["id"] for x in items} | {x["id"] for x in self.base[kind]}
                    base = "ui-" + (slug(item["name"]) or "item")
                    i, nid = 2, base
                    while nid in taken:
                        nid, i = f"{base}-{i}", i + 1
                    item["id"] = nid
                    items.append(item)
                result = item
            self.managed["rev"] = f"{time.time_ns():x}"
            self._save_managed()
            self.apply_managed()
            return {"ok": True, "item": result, "note": note, "rev": self.managed["rev"]}

    def managed_for(self, name):
        return {"rev": self.managed["rev"],
                **{k: [{f: v for f, v in x.items() if f != "site"} for x in self.managed[k] if x.get("site") == name]
                   for k in ("hosts", "services")}}

    def take_managed(self, m):
        """Probe side: the server sent a new list of page items for this probe."""
        if not isinstance(m, dict) or not isinstance(m.get("rev"), str):
            return
        self.managed = {"rev": m["rev"], **{k: [x for x in m.get(k) or [] if isinstance(x, dict) and x.get("id") and x.get("name")]
                                            for k in ("hosts", "services")}}
        try:
            self._save_managed()
        except OSError as e:
            log("could not save managed.json:", e)
        self.apply_managed()
        log(f"picked up {len(self.managed['hosts'])} hosts and {len(self.managed['services'])} services from the page")

    # ---- weekly summary ----
    def _tz(self):
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(self.cfg["general"]["timezone"])
        except Exception:  # noqa: BLE001 - unknown zone or no tz database: use UTC
            return datetime.timezone.utc

    def _report_slot(self, now):
        """The most recent scheduled report time at or before now (unix seconds)."""
        a = self.cfg["alerts"]
        tz = self._tz()
        local = datetime.datetime.fromtimestamp(now, tz)
        day = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"].index(a["report_day"].lower())
        hh, mm = (int(x) for x in a["report_time"].split(":"))
        slot = local.replace(hour=hh, minute=mm, second=0, microsecond=0) - datetime.timedelta(days=(local.weekday() - day) % 7)
        if slot > local:
            slot -= datetime.timedelta(days=7)
        return int(slot.timestamp())

    def check_report(self):
        a = self.cfg["alerts"]
        if not a.get("weekly_report") or not self.alerter.channels() or self.alerter.quiet:
            return
        path = os.path.join(self.cfg["general"]["data_dir"], "report.json")
        try:
            with open(path) as f:
                last = int(json.load(f).get("last", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            last = None
        now = int(time.time())
        slot = self._report_slot(now)
        if last is None or slot > last:
            if last is not None and now - slot < 86400:   # don't send a stale one after a long outage
                title, body = self.build_report()
                self.alerter._send_all("info", title, body)
                log("sent the weekly report")
            with open(path, "w") as f:
                json.dump({"last": slot}, f)

    def build_report(self, days=7):
        now = int(time.time())
        since = now - days * 86400
        lines = []
        # services: anything under 100 %
        svc = []
        for sid, m in self.items["services"].items():
            r = self.store.q("SELECT AVG(up), COUNT(*) FROM checks WHERE sid=? AND ts>=?", (sid, since))
            if not r or not r[0][1]:
                continue
            svc.append((r[0][0] * 100, m["name"], r[0][1]))
        bad = sorted(x for x in svc if x[0] < 99.995)
        if svc:
            avg = sum(x[0] for x in svc) / len(svc)
            lines.append(f"**Services:** {len(svc) - len(bad)} of {len(svc)} were up the whole week. Average uptime {avg:.2f}%.")
            iv = self.cfg["general"]["interval"]
            for pct, name, n in bad[:8]:
                down = (100 - pct) / 100 * n * iv
                lines.append(f"• {name}: {pct:.2f}% (about {human_dur(down)} down)")
            if len(bad) > 8:
                lines.append(f"• …and {len(bad) - 8} more")
        # incidents
        inc = self.store.q("SELECT title FROM events WHERE ts>=? AND level='critical' ORDER BY ts DESC", (since,))
        latest = re.sub(r"^\S+\s", "", inc[0][0]) if inc else ""
        lines.append(f"**Incidents:** {len(inc) or 'none'}" + (f". Latest: {latest}" if inc else "."))
        # disks: growth and a forecast
        disk_lines = []
        for hid, m in self.items["hosts"].items():
            q = "SELECT AVG(disk) FROM metrics WHERE hid=? AND ts>=? AND ts<? AND disk IS NOT NULL"
            cur = self.store.q(q, (hid, now - 3 * 3600, now + 1))[0][0]
            old = self.store.q(q, (hid, since, since + 6 * 3600))[0][0]
            if cur is None:
                continue
            warn = m.get("disk_warn") or 90
            msg = f"• {m['name']}: fullest disk {cur:.0f}%"
            if old is not None and cur - old >= 0.5:
                rate = (cur - old) / days
                msg += f" (+{cur - old:.1f} points this week"
                if cur < warn:
                    msg += f", {warn:.0f}% in about {human_dur((warn - cur) / rate * 86400)}"
                msg += ")"
                disk_lines.append((0, msg))
            elif cur >= warn - 5:
                disk_lines.append((1, msg))
        if disk_lines:
            lines.append("**Disks:**")
            lines += [m for _, m in sorted(disk_lines)][:8]
        else:
            lines.append("**Disks:** no growth worth mentioning.")
        # certificates
        certs = []
        for sid, st in self.svc.items():
            d = (st.get("info") or {}).get("cert_days")
            m = self.items["services"].get(sid)
            if d is not None and d < 30 and m:
                certs.append(f"• {m['name']}: {'expired' if d < 0 else f'{d:.0f} days left'}")
        if certs:
            lines.append("**Certificates:**")
            lines += certs[:6]
        # updates and reboots, as a weekly nudge
        upd = []
        for hid, st in self.host.items():
            m = self.items["hosts"].get(hid)
            d = st.get("data") or {}
            if not m or not st.get("online"):
                continue
            u = d.get("updates") if isinstance(d.get("updates"), dict) else {}
            bits = []
            if _num(u.get("packages")):
                bits.append(f"{int(u['packages'])} updates" + (f" ({int(u['security'])} security)" if _num(u.get("security")) else ""))
            if u.get("reboot"):
                bits.append("needs a reboot")
            imgs = [c.get("label") or c.get("name") for c in d.get("containers") or [] if isinstance(c, dict) and c.get("update")]
            if imgs:
                bits.append(f"{len(imgs)} container image{'s' if len(imgs) > 1 else ''} to update ({', '.join(map(str, imgs[:3]))}{'…' if len(imgs) > 3 else ''})")
            if bits:
                upd.append((-(_num(u.get("security")) or 0), f"• {m['name']}: " + ", ".join(bits)))
        bak = []
        for hid, st in self.host.items():
            m = self.items["hosts"].get(hid)
            if not m or not st.get("online"):
                continue
            old = stale_backups(st.get("data") or {}, time.time())
            if old:
                names = [f"{g.get('name') or g.get('id')}" for g, _ in old]
                bak.append(f"• {m['name']}: no backup in {BACKUP_STALE_DAYS}+ days for {', '.join(names[:5])}{'…' if len(names) > 5 else ''}")
        if bak:
            lines.append("**Backups:**")
            lines += bak[:6]
        if upd:
            lines.append("**Updates:**")
            lines += [x for _, x in sorted(upd)][:8]
        # internet at home
        for site in sorted(self.inet):
            r = self.store.q("SELECT COUNT(*), SUM(loss>=100), AVG(ms), AVG(loss) FROM inet WHERE site=? AND ts>=?", (site, since))[0]
            if not r[0]:
                continue
            outs = [o for o in self._inet_outages(site, since, now) if o["kind"] == "down"]
            sp = self.store.q("SELECT AVG(down), AVG(up), MIN(down), COUNT(*) FROM speed WHERE site=? AND ts>=? AND down IS NOT NULL",
                              (site, since))[0]
            line = (f"**Internet at {self._site_label(site)}:** {100 * (1 - (r[1] or 0) / r[0]):.2f}% online"
                    + (f", {len(outs)} outage{'s' if len(outs) != 1 else ''} ({human_dur(sum((o['end'] or now) - o['start'] for o in outs))} in all)"
                       if outs else ", no outages")
                    + (f", {r[2]:.0f} ms average" if r[2] is not None else ""))
            if sp[3]:
                line += f", ↓ {sp[0]:.0f} / ↑ {sp[1] or 0:.0f} Mbit/s average over {sp[3]} speed test{'s' if sp[3] != 1 else ''}"
                if sp[2] is not None and sp[0] and sp[2] < 0.6 * sp[0]:
                    line += f" (slowest {sp[2]:.0f})"
            lines.append(line + ".")
        # solar
        for site in sorted(self.solar):
            e = self._solar_energy(site, since, now)
            if not e["pv"]:
                continue
            days = self._solar_daily(site, now, 7)
            best = max((d for d in days if d["pv"]), key=lambda d: d["pv"], default=None)
            line = f"**Solar:** {e['pv'] / 1000:.1f} kWh produced"
            if e["load"]:
                line += f", {e['load'] / 1000:.1f} kWh used, {e['sell'] / 1000:.1f} kWh sold, {e['buy'] / 1000:.1f} kWh bought"
            if best:
                line += f". Best day {datetime.datetime.fromtimestamp(best['t'], self._tz()).strftime('%a')} with {best['pv'] / 1000:.1f} kWh"
            lines.append(line + ".")
        # early warnings
        early = []
        for hid, m in self.items["hosts"].items():
            for w in self._early_lines(hid, (self.host.get(hid) or {}).get("data") or {}):
                early.append(f"• {m['name']}: {w}")
        if early:
            lines.append("**Early warnings:**")
            lines += early[:8]
        # places
        for name, p in self.probes.items():
            if self.probe_stale(name):
                lines.append(f"**{p['label']}** isn't reporting right now.")
        start = datetime.datetime.fromtimestamp(since, self._tz()).strftime("%d %b")
        end = datetime.datetime.fromtimestamp(now, self._tz()).strftime("%d %b")
        return f"📊 Weekly homelab report, {start} – {end}", "\n".join(lines)[:3900]

    # ---- network discovery ----
    def _run_scan(self, req, report):
        """Scan req["range"] and pass progress and results to report(dict)."""
        try:
            nets = scan_ranges_ok(req["range"])
        except ValueError as e:
            return report({"id": req["id"], "status": "error", "msg": str(e)})
        report({"id": req["id"], "status": "running", "msg": f"Scanning {req['range']}…"})
        try:
            devices = discover(nets, lambda msg: report({"id": req["id"], "status": "running", "msg": msg}))
        except Exception as e:  # noqa: BLE001
            log("network scan failed:", repr(e))
            return report({"id": req["id"], "status": "error", "msg": f"The scan failed: {_short_err(e)}"})
        log(f"network scan of {req['range']}: {len(devices)} devices")
        report({"id": req["id"], "status": "done", "devices": devices,
                "msg": f"Found {len(devices)} device{'s' if len(devices) != 1 else ''}."})

    def _start_probe_scan(self, req):
        if not isinstance(req.get("id"), str) or req["id"] == self._scan_seen:
            return
        self._scan_seen = req["id"]

        def report(d):
            self._disc_pending = d
            threading.Thread(target=self.flush_outbox, daemon=True).start()
        threading.Thread(target=self._run_scan, args=(req, report), daemon=True).start()

    def request_scan(self, site, rng):
        """Server side: start a scan here, or ask a probe to run one with its next report."""
        scan_ranges_ok(rng)
        cur = self.discovery.get(site)
        if cur and cur["status"] in ("requested", "running") and time.time() - cur["ts"] < 600:
            raise ValueError("A scan is already running there.")
        req = {"id": f"{time.time_ns():x}", "range": rng.strip()}
        self.discovery[site] = {**req, "status": "requested", "ts": int(time.time()), "devices": [],
                                "msg": "Starting…" if not site else
                                f"Waiting for {self.probes[site]['label']} to pick it up (with its next report, within a minute)…"}
        if not site:
            def report(d):
                self.discovery[""].update(d, ts=int(time.time()))
            threading.Thread(target=self._run_scan, args=(req, report), daemon=True).start()
        return self.discovery[site]

    def _scan_nets(self, site):
        """Networks to suggest for a scan: what the machine reports, else guessed from its hosts."""
        nets = self.nets if not site else (self.probes[site].get("nets") or [])
        nets = [n for n in nets if isinstance(n, str)][:8]
        known = []
        for m in self.items["hosts"].values():
            if m["source"] == site and m.get("addr"):
                try:
                    ip = ipaddress.ip_address(m["addr"])
                except ValueError:
                    continue
                if ip.version == 4 and ip.is_private and not ip.is_loopback:
                    known.append(ip)
        # Prefer the reported networks your hosts are in (inside Docker the probe may
        # only see its bridge network), then /24s around the hosts, then whatever it reported.
        good = []
        for n in nets:
            try:
                if any(ip in ipaddress.ip_network(n) for ip in known):
                    good.append(n)
            except ValueError:
                continue
        guess = sorted({str(ipaddress.ip_network(f"{ip}/24", strict=False)) for ip in known})[:4]
        return good or guess or nets

    # ---- collecting (this machine's own checks) ----
    def collect(self):
        svcs, hosts, upss = self.cfg["services"] + self.public, self.cfg["hosts"], self.cfg["ups"]
        f_svc = {s["id"]: self.pool.submit(self._safe, CHECKS[s["check"]], s) for s in svcs if s["check"] != "docker"}
        f_host = {h["id"]: self.pool.submit(self._read_host, h) for h in hosts}
        f_ups = {u["id"]: self.pool.submit(self._safe, read_ups, u) for u in upss}
        host_res = {i: list(f.result()) for i, f in f_host.items()}
        res = {i: list(f.result()) for i, f in f_svc.items()}
        for s in svcs:
            if s["check"] == "docker":   # judged from the containers the host's agent just reported
                hr = host_res.get(s.get("host"))
                res[s["id"]] = list(check_docker(s, hr[0] if hr else None))
        rnd = {"ts": int(time.time()), "services": res, "hosts": host_res,
               "ups": {i: f.result() for i, f in f_ups.items()}}
        if self.cfg.get("solar"):
            sol = self.cfg["solar"]
            try:
                rnd["solar"] = {**read_fronius(sol["url"]), "name": sol["name"], "link": sol.get("link") or sol["url"]}
            except Exception as e:  # noqa: BLE001
                rnd["solar"] = {"error": str(e)[:200] if isinstance(e, ValueError) else _short_err(e), "name": sol["name"]}
            err = rnd["solar"].get("error")
            if err != getattr(self, "_solar_err", None):
                self._solar_err = err
                log(f"[warning] solar inverter: {err}" if err else "solar inverter: reading it")
        if self.inet_mon:
            try:
                rnd["internet"] = self.inet_mon.read(self.pool)
            except Exception as e:  # noqa: BLE001
                log("internet check failed:", repr(e))
        if self.ptero_client:
            try:
                rnd["ptero"] = self.ptero_client.read()
            except Exception as e:  # noqa: BLE001
                rnd["ptero"] = {"error": f"Pterodactyl panel: {str(e)[:190] if isinstance(e, ValueError) else _short_err(e)}"}
            err = rnd["ptero"].get("error") if isinstance(rnd["ptero"], dict) else None
            if err != getattr(self, "_ptero_err", None):
                self._ptero_err = err
                n = len(rnd["ptero"].get("servers") or []) if not err else 0
                log(f"[warning] {err}" if err else f"Pterodactyl panel: {n} game server{'s' if n != 1 else ''} found")
        return rnd

    @staticmethod
    def _safe(fn, item):
        try:
            return fn(item)
        except Exception as e:  # noqa: BLE001
            return (False, None, _short_err(e)) if fn in CHECKS.values() else {"error": _short_err(e)}

    def _read_host(self, h):
        data, err, watts, ping_ms = None, "", None, None
        try:
            if h["kind"] == "ping":
                ok, ping_ms, err = ping(h["ping"], h.get("timeout", 3))
                data = {} if ok else None
            elif h["kind"] == "none":
                data = {}  # power-only entry, e.g. a smart plug in front of a switch
            else:
                data = self.hosts.read(h)
        except Exception as e:  # noqa: BLE001
            err = _short_err(e)
        if h.get("power"):
            try:
                watts = round(read_plug(h["power"]), 1)
            except Exception as e:  # noqa: BLE001
                log(f"power reading for {h['name']} failed: {_short_err(e)}")
        if isinstance(data, dict):
            self.power_cal.seen(h, data)
            cal = self.power_cal.get(h["id"])
            watts, how = host_power(h, data, watts, cal)
            pw = data.get("power") if isinstance(data.get("power"), dict) else {}
            if how or pw:
                data["power"] = {**({"psus": pw["psus"]} if pw.get("psus") else {}), **({"gpu_list": pw["gpu"]} if pw.get("gpu") else {}), **(how or {}),
                                 **({"phase": pw["cal"].get("phase")} if isinstance(pw.get("cal"), dict) else {}),
                                 **({"run": cal} if cal else {})}
        return data, err, watts, ping_ms

    # ---- ingesting a round (own or from a probe) ----
    def ingest(self, rnd, prefix="", live=True):
        """Take in one round; the alerts it causes go out together, grouped (see _flush_alerts)."""
        own = self.alerter.batch is None
        if own:
            self.alerter.batch = []
        try:
            self._ingest(rnd, prefix, live)
        finally:
            if own:
                batch, self.alerter.batch = self.alerter.batch, None
                self._flush_alerts(batch)

    def _service_host(self, sid):
        """The host a service runs on: the one picked for it, or the one with its address."""
        m = self.items["services"].get(sid) or {}
        if m.get("host") and m["host"] in self.items["hosts"]:
            return m["host"]
        addr, _ = self._target_addr(m) if m.get("check") != "docker" else ("", None)
        if not addr:
            return None
        for hid, h in self.items["hosts"].items():
            if h.get("addr") == addr and h.get("location") == m.get("location"):
                return hid
        return None

    def _flush_alerts(self, batch):
        """One message per cause: services on a host that just went offline (or is offline)
        are listed in the host's message instead of alerting on their own, and when more
        than three things happen in one round they arrive as one message."""
        if not batch:
            return
        by_ref = {a["ref"]: a for a in batch if a["kind"] in ("host_down", "host_up")}
        out = []
        for a in batch:
            if a["kind"] in ("svc_down", "svc_up"):
                hid = self._service_host(a["ref"])
                h_alert = by_ref.get(hid) if hid else None
                want = "host_down" if a["kind"] == "svc_down" else "host_up"
                name = (self.items["services"].get(a["ref"]) or {}).get("name") or a["ref"]
                if h_alert and h_alert["kind"] == want:
                    h_alert.setdefault("with", []).append(name)
                    continue
                if a["kind"] == "svc_down" and hid and (self.host.get(hid) or {}).get("alerted"):
                    continue   # its host is already reported offline
            out.append(a)
        for a in out:
            if a.get("with"):
                w = a["with"]
                a["body"] += (f" Unreachable with it: {', '.join(w[:12])}{'…' if len(w) > 12 else ''}." if a["kind"] == "host_down"
                              else f" Back with it: {', '.join(w[:12])}{'…' if len(w) > 12 else ''}.")
        if len(out) > 3:
            bad = [a for a in out if a["level"] != "ok"]
            level = "critical" if any(a["level"] == "critical" for a in bad) else "warning" if bad else "ok"
            title = (f"{'🔴' if level == 'critical' else '🟠'} {len(bad)} problems at once" if bad else f"✅ {len(out)} things recovered")
            if bad and len(bad) < len(out):
                title += f", {len(out) - len(bad)} recovered"
            body = "\n".join(f"• {a['title']}" + (f" ({len(a['with'])} services with it)" if a.get("with") else "") for a in out[:15])
            if len(out) > 15:
                body += f"\n…and {len(out) - 15} more. See the dashboard."
            self.alerter.notify(level, title, body)
            return
        for a in out:
            self.alerter.notify(a["level"], a["title"], a["body"], a["ref"])

    def _ingest(self, rnd, prefix="", live=True):
        """Store one round of results. live=False only records history (late backlog)."""
        ts = int(rnd["ts"])
        if live and "ptero" in rnd:
            self.ptero[prefix[:-1]] = _clean_ptero(rnd["ptero"])
        rows = []
        for i, res in rnd.get("services", {}).items():
            meta = self.items["services"].get(prefix + i)
            if not meta or not isinstance(res, list) or len(res) not in (3, 4):
                continue
            up, ms, err = bool(res[0]), _num(res[1]), str(res[2] or "")[:200]
            info = _clean_info(res[3]) if len(res) == 4 else {}
            rows.append((ts, meta["id"], int(up), ms, _num(info.get("players"))))
            if live:
                self._service_state(meta, ts, up, ms, err, info)
        self.store.write("INSERT INTO checks (ts, sid, up, ms, players) VALUES (?,?,?,?,?)", rows)

        rows, grows, drows = [], [], []
        for i, res in rnd.get("hosts", {}).items():
            meta = self.items["hosts"].get(prefix + i)
            if not meta or not isinstance(res, list) or len(res) != 4:
                continue
            data, err, watts, ping_ms = res
            data = data if isinstance(data, dict) else None
            d = data or {}
            disk = max((_num(x.get("pct")) or 0 for x in d.get("disks", []) if isinstance(x, dict) and not x.get("alloc")), default=None)
            net = d.get("net") if isinstance(d.get("net"), dict) else {}
            io = d.get("io") if isinstance(d.get("io"), dict) else {}
            cpu = d.get("cpu") if isinstance(d.get("cpu"), dict) else {}
            rows.append((ts, meta["id"], int(data is not None), _num(d.get("cpu_pct")), _num(d.get("mem_pct")),
                         disk, _num(d.get("temp_c")), _num(watts), _num(ping_ms),
                         _num(net.get("rx")), _num(net.get("tx")), _num(io.get("read")), _num(io.get("write")),
                         _num(d.get("load1")), _num(cpu.get("iowait")), _num(d.get("swap_pct"))))
            for g in d.get("guests") or []:
                if isinstance(g, dict) and g.get("status") == "running" and _num(g.get("id")) is not None:
                    grows.append((ts, meta["id"], int(_num(g["id"])), _num(g.get("cpu_pct")), _num(g.get("mem")),
                                  _num(g.get("net_in")), _num(g.get("net_out"))))
            slot = ts // 1800
            if data is not None and self._disk_slot.get(meta["id"]) != slot:
                self._disk_slot[meta["id"]] = slot
                for x in d.get("disks") or []:
                    if isinstance(x, dict) and x.get("mount") and _num(x.get("total")):
                        drows.append((ts, meta["id"], str(x["mount"])[:120], _num(x.get("used")), _num(x["total"])))
            if live:
                self._host_state(meta, ts, data, str(err or "")[:200], _num(watts), _num(ping_ms))
        self.store.write("INSERT INTO metrics (ts, hid, online, cpu, mem, disk, temp, watts, ping, rx, tx, rd, wr, load, iowait, swap) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        if grows:
            self.store.write("INSERT INTO guests VALUES (?,?,?,?,?,?,?)", grows)
        if drows:
            self.store.write("INSERT INTO diskuse VALUES (?,?,?,?,?)", drows)

        rows = []
        for i, res in rnd.get("ups", {}).items():
            meta = self.items["ups"].get(prefix + i)
            if not meta or not isinstance(res, dict):
                continue
            if "error" not in res:
                rows.append((ts, meta["id"], _num(res.get("load")), _num(res.get("watts")), _num(res.get("charge")),
                             _num(res.get("runtime_s")), int(bool(res.get("onbatt")))))
            if live:
                self._ups_state(meta, ts, res)
        if rows:
            self.store.write("INSERT INTO ups VALUES (?,?,?,?,?,?,?)", rows)
        if isinstance(rnd.get("internet"), dict):
            self._inet_round(prefix[:-1], ts, rnd["internet"], live)
        if isinstance(rnd.get("solar"), dict):
            self._solar_round(prefix[:-1], ts, rnd["solar"], live)

    def tick(self):
        has_local = (any(self.cfg[k] for k in KINDS) or bool(self.public) or bool(self.ptero_client) or bool(self.inet_mon)
                     or bool(self.cfg.get("solar")))
        rnd = self.collect() if has_local else None
        if self.mode == "probe":
            if rnd:
                self.outbox.append(rnd)
            self.flush_outbox()
            self.last_tick = rnd["ts"]
            return
        with self.lock:
            if rnd:
                self.ingest(rnd)
            self.check_probes()
            self.last_tick = int(time.time())
            if not self.alerter.quiet:
                self._save_alert_state()
                try:
                    self.check_report()
                except Exception as e:  # noqa: BLE001
                    log("weekly report failed:", repr(e))
        if self.last_tick - self._last_prune > 3600:
            self.store.prune(int(self.cfg["general"]["retention_days"]))
            self._last_prune = self.last_tick
        if self.mode == "server" and self.last_tick - self._last_forecast > 3600 and self.last_tick - self.started > 300:
            self._last_forecast = self.last_tick
            try:
                with self.lock:
                    self.alerter.batch = []
                    try:
                        self._forecasts(self.last_tick)
                    finally:
                        batch, self.alerter.batch = self.alerter.batch, None
                        self._flush_alerts(batch)
                    self._save_alert_state()
            except Exception as e:  # noqa: BLE001
                log("early warnings failed:", repr(e))

    def run(self):
        iv = self.cfg["general"]["interval"]
        while True:
            t0 = time.time()
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                log("check round failed:", repr(e))
            self._after_round()
            took = time.time() - t0
            if took > iv and time.time() - getattr(self, "_slow_logged", 0) > 3600:
                self._slow_logged = time.time()
                log(f"[warning] a check round took {took:.0f} s, longer than the {iv} s interval: "
                    "a host or service that doesn't answer slows every round (it waits for the timeout)")
            time.sleep(max(1.0, iv - took))

    def _after_round(self):
        g = self.cfg["general"]
        if g.get("heartbeat_url") and (self.mode != "probe" or self._push_ok):
            # an outside service (e.g. healthchecks.io) alerts you when these pings stop
            threading.Thread(target=self._safe_get, args=(g["heartbeat_url"],), daemon=True).start()
        if g.get("update_check") and time.time() - self._latest_checked > 6 * 3600:
            self._latest_checked = time.time()
            threading.Thread(target=self._check_latest, daemon=True).start()
        if self.mode == "probe":
            self._watch_server()

    @staticmethod
    def _safe_get(url):
        try:
            http_get(url, timeout=10, verify=True)
        except Exception as e:  # noqa: BLE001
            log(f"heartbeat to {urllib.parse.urlsplit(url).hostname} failed: {_short_err(e)}")

    def _check_latest(self):
        try:
            code, body = http_get(LATEST_URL, timeout=10, verify=True, limit=200)
            v = body.decode().strip()
            if code == 200 and ver_key(v):
                self.latest = max(v, self.latest, key=ver_key)
            code, body = http_get(AGENT_URL, timeout=10, verify=True, limit=8000)
            m = AGENT_VER_RE.search(body.decode("utf-8", "replace"))
            if code == 200 and m:
                self.latest_agent = max(m.group(1), self.latest_agent, key=ver_key)
        except Exception:  # noqa: BLE001  offline or GitHub down: try again later
            pass

    def _watch_server(self):
        """Probe side: the server can't tell you it's down, so the probe does, with its own
        [alerts] settings (e.g. the same Discord bot)."""
        now = time.time()
        if self._push_ok:
            if self._server_alerted:
                self._server_alerted = False
                self.alerter.send("ok", "server", "✅ The dashboard server answers again",
                                  f"{self.cfg['probe']['server']} was unreachable for about {human_dur(now - self._push_failed_since)}. "
                                  "Results from that time have been sent.")
            self._push_failed_since = None
            return
        if self._push_ok is False:
            self._push_failed_since = self._push_failed_since or now
            if not self._server_alerted and now - self._push_failed_since >= 300 and self.alerter.channels():
                self._server_alerted = True
                self.alerter.send("critical", "server", "🔴 The dashboard server is unreachable",
                                  f"{self.cfg['probe']['server']} hasn't accepted results for {human_dur(now - self._push_failed_since)}. "
                                  "Until it's back, nothing else can alert you. The probe keeps the results and sends them later.")

    # ---- probe side: send rounds to the server ----
    def meta_payload(self):
        return {k: [{f: it.get(f) for f in KINDS[k]} for it in self.cfg[k]] for k in KINDS}

    def flush_outbox(self):
        with self._push_lock:
            self._flush_outbox()

    def _flush_outbox(self):
        pr = self.cfg["probe"]
        url = pr["server"].rstrip("/") + "/api/push"
        while self.outbox or self._disc_pending:
            batch = list(self.outbox)[:120]
            disc = self._disc_pending
            body = json.dumps({"probe": pr["name"], "version": 1, "app_version": VERSION, "interval": self.cfg["general"]["interval"],
                               "managed_rev": self.managed["rev"], "nets": self.nets, "meta": self.meta_payload(),
                               "rounds": batch, **({"discovery": disc} if disc else {})}).encode()
            req = urllib.request.Request(url, data=body, method="POST", headers={
                "User-Agent": UA, "Content-Type": "application/json", "Authorization": f"Bearer {pr['token']}"})
            try:
                with urllib.request.urlopen(req, timeout=20, context=_ssl_ctx(pr.get("verify_tls", True))) as r:
                    reply = r.read(8 << 20)
            except Exception as e:  # noqa: BLE001
                msg = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else _short_err(e)
                if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                    msg += " (the server doesn't accept this probe's name and token)"
                if self._push_ok is not False:
                    log(f"can't reach the server at {pr['server']}: {msg}. Keeping results and retrying.")
                self._push_ok = False
                return
            for _ in batch:
                self.outbox.popleft()
            if self._disc_pending is disc:
                self._disc_pending = None
            try:
                reply = json.loads(reply)
            except ValueError:
                reply = {}
            if isinstance(reply, dict) and "managed" in reply:
                self.take_managed(reply["managed"])
            if isinstance(reply, dict) and isinstance(reply.get("scan"), dict):
                self._start_probe_scan(reply["scan"])
            if isinstance(reply, dict) and isinstance(reply.get("speedtest"), str) and self.inet_mon \
                    and reply["speedtest"] != self._speed_seen:
                self._speed_seen = reply["speedtest"]
                self.inet_mon.start_speedtest()
            if self._push_ok is not True:
                log(f"reporting to {pr['server']} as '{pr['name']}'")
            self._push_ok = True

    # ---- server side: take rounds from a probe ----
    def receive(self, name, payload):
        p = self.probes[name]
        meta, rounds = payload.get("meta"), payload.get("rounds")
        if not isinstance(meta, dict) or not isinstance(rounds, list):
            raise ValueError("bad payload")
        prefix = name + "."
        with self.lock:
            # Replace this probe's items with what it says it checks now.
            for kind, keys in KINDS.items():
                for gid in [g for g in self.items[kind] if g.startswith(prefix)]:
                    del self.items[kind][gid]
                ui_ids = {x["id"] for x in self.managed.get(kind, []) if x.get("site") == name}
                for it in (meta.get(kind) or [])[:500]:
                    if not isinstance(it, dict) or not it.get("id") or not it.get("name"):
                        continue
                    if it.get("ui") is True and str(it["id"]) not in ui_ids:
                        continue  # deleted in the page; the probe drops it with this reply
                    m = {k: it.get(k) for k in keys}
                    m["id"] = prefix + str(it["id"])
                    if kind == "services" and m.get("host"):
                        m["host"] = prefix + str(m["host"])
                    m["ui"] = m.get("ui") is True
                    if kind == "services":
                        m["alert"] = m.get("alert") is not False
                    if kind == "hosts":
                        m["alert"] = m.get("alert") is not False
                        m["guest_alerts"] = m.get("guest_alerts") is not False
                        m["kind"] = m.get("kind") if m.get("kind") in ("agent", "exporter", "local", "ping", "none") else "none"
                        for k, dflt in (("disk_warn", 90), ("temp_warn", 80), ("drive_temp_warn", 55)):
                            m[k] = _num(m.get(k)) or dflt
                    m["location"], m["source"] = p["label"], name
                    self.items[kind][m["id"]] = m
            iv = _num(payload.get("interval")) or 60
            now = int(time.time())
            good = sorted((r for r in rounds[:5000] if isinstance(r, dict) and _num(r.get("ts"))), key=lambda r: r["ts"])
            self.alerter.batch = []
            try:
                for idx, r in enumerate(good):
                    if r["ts"] > now + 300:
                        continue
                    fresh = idx == len(good) - 1 and r["ts"] >= now - 3 * iv
                    self.ingest(r, prefix, live=fresh)
            finally:
                batch, self.alerter.batch = self.alerter.batch, None
                self._flush_alerts(batch)
            first_report = p["last"] is None
            rev = payload.get("managed_rev")
            p.update(last=now, interval=iv, rev=rev if isinstance(rev, str) else None,
                     app_version=str(payload.get("app_version") or "")[:20])
            nets = payload.get("nets")
            if isinstance(nets, list):
                p["nets"] = [str(n)[:20] for n in nets[:8]]
            disc, cur = payload.get("discovery"), self.discovery.get(name)
            if isinstance(disc, dict) and cur and disc.get("id") == cur["id"] and disc.get("status") in ("running", "done", "error"):
                devs = disc.get("devices") if isinstance(disc.get("devices"), list) else []
                cur.update(status=disc["status"], msg=str(disc.get("msg") or "")[:200], ts=now,
                           devices=[d for d in devs[:256] if isinstance(d, dict)] or cur["devices"])
            self._placeholders(name)
            self._sync_public()
            if p["alerted"]:
                p["alerted"] = False
                self.alerter.send("ok", "probe:" + name, f"✅ {p['label']} is reporting again",
                                  f"Sent {len(good)} saved round{'s' if len(good) != 1 else ''} of results.")
            elif first_report:
                log(f"first report from probe '{name}'")
            reply = {"ok": True}
            if p["rev"] != self.managed["rev"]:
                reply["managed"] = self.managed_for(name)
            cur = self.discovery.get(name)
            if cur and cur["status"] == "requested":
                reply["scan"] = {"id": cur["id"], "range": cur["range"]}
            sreq = self._speed_req.get(name)
            if sreq and time.time() - sreq[1] < 600:
                reply["speedtest"] = sreq[0]
            return reply

    def check_probes(self):
        now = int(time.time())
        for name, p in self.probes.items():
            if not p["last"]:
                continue
            limit = max(3 * (p["interval"] or 60), 180)
            if now - p["last"] > limit and not p["alerted"]:
                p["alerted"] = True
                self.alerter.send("critical", "probe:" + name, f"🔴 {p['label']} stopped reporting",
                                  f"No results for {human_dur(now - p['last'])}. The internet connection there, "
                                  "or the machine running the probe, may be down.")

    def probe_stale(self, source):
        if not source:
            return False
        p = self.probes.get(source)
        return not p or not p["last"] or time.time() - p["last"] > max(3 * (p["interval"] or 60), 180)

    # ---- state + alerts ----
    def _service_state(self, s, now, up, ms, err, info=None):
        thr = self.thr
        st = self.svc.get(s["id"])
        if st is None:
            st = self.svc[s["id"]] = {"up": up, "since": self._since_from_db(s["id"], up, now),
                                      "fails": 0, "alerted": False}
        st["fails"] = 0 if up else st["fails"] + 1
        if not up and st["fails"] == 1:
            st["down_at"] = now
        # A single failed check is treated as a blip: the tile keeps its old state
        # until fail_threshold checks in a row have failed.
        if up != st["up"] and (up or st["fails"] >= thr):
            st["up"] = up
            st["since"] = now if up else st.get("down_at", now)
        st.update(ms=ms, err=err, checked=now, info=info or st.get("info") if up else (info or {}))
        if not s["alert"]:
            return
        name = self._label(s)
        days = (info or {}).get("cert_days")
        if days is not None:
            host = urllib.parse.urlsplit(s.get("target") or "").hostname or s.get("target")
            self._flag(("cert", s["id"]), days < 14 if not self.flags.get(("cert", s["id"])) else days < 20,
                       ("critical" if days < 0 else "warning",
                        f"{'🔴' if days < 0 else '🟠'} {name}: certificate " + ("has expired" if days < 0 else f"expires in {days:.0f} days"),
                        f"The certificate for {host} " + ("is no longer valid." if days < 0 else
                                                          f"runs out on {time.strftime('%d %b %Y', time.localtime(time.time() + days * 86400))}.")),
                       (f"✅ {name}: certificate renewed", f"Valid for {days:.0f} more days."), s["id"])
        if not up and st["fails"] >= thr and not st["alerted"] and not self._svc_calibrating(s, now):
            st["alerted"] = True
            self.alerter.send("critical", s["id"], f"🔴 {name} is down", f"{err or 'No response'}. Checked {s['target']}.",
                              kind="svc_down")
        elif up and st["alerted"]:
            st["alerted"] = False
            down_for = now - (st.get("down_at") or now)
            self.alerter.send("ok", s["id"], f"✅ {name} is back up",
                              f"Down for about {human_dur(down_for)}." + (f" Responding in {ms:.0f} ms." if ms else ""), kind="svc_up")

    def _calibrating(self, hid, now):
        """True while a host is off on purpose for its power calibration. Only for 15 minutes:
        a machine that doesn't come back by itself still raises the alarm."""
        st = self.host.get(hid) or {}
        pw = (st.get("data") or {}).get("power")
        return isinstance(pw, dict) and pw.get("phase") == "off" and now - (st.get("seen") or 0) < 900

    def _svc_calibrating(self, s, now):
        sid = s["id"]
        if sid.startswith("public:"):
            sid = sid[7:]
        hid = self._service_host(sid)
        # some minutes more once it's back, so its services have time to start
        return bool(hid) and (self._calibrating(hid, now) or now < (self.host.get(hid) or {}).get("cal_until", 0))

    def _power_result(self, h, name, data, now):
        """Tell the owner once how a calibration went."""
        pw = data.get("power") if isinstance(data.get("power"), dict) else {}
        run = pw.get("run") if isinstance(pw.get("run"), dict) else {}
        if pw.get("phase") in ("off", "back"):
            self.host[h["id"]]["cal_until"] = now + 300
        if not run.get("run") or now - (_num(run.get("ts")) or 0) > 86400:
            return
        key = ("powercal", h["id"], str(run["run"]))
        if self.flags.get(key):
            return
        for k in [k for k in self.flags if k[:2] == key[:2]]:
            del self.flags[k]
        self.flags[key] = True
        if run.get("failed"):
            self.alerter.send("warning", h["id"], f"🟠 {name}: the power calibration didn't work",
                              f"{str(run['failed'])[:200]}. The dashboard keeps using what it had before.")
        elif _num(run.get("base")) is not None:
            self.alerter.send("ok", h["id"], f"✅ {name}: power calibration finished",
                              f"Board, drives, fans and power supply draw {run['base']:.0f} W on top of the processor"
                              f"{' (give or take %.0f W)' % run['err'] if _num(run.get('err')) else ''}. "
                              f"Right now the whole machine draws about {_num(self.host[h['id']].get('watts')) or 0:.0f} W.")
        else:
            self.alerter.send("ok", h["id"], f"✅ {name}: the load test finished",
                              "The base load is still a guess, because the machine wasn't turned off.")

    def _label(self, item):
        """Name for alerts; adds the site when there are several."""
        return f"{item['name']} ({item['location']})" if self.probes and item.get("location") else item["name"]

    def _since_from_db(self, sid, up, now):
        r = self.store.q("SELECT MAX(ts) FROM checks WHERE sid=? AND up=?", (sid, int(not up)))
        return (r[0][0] + 1) if r and r[0][0] else now

    # ---- early warnings ----
    SMART_WORDS = {"realloc": "reallocated sectors", "pending": "sectors waiting to be reallocated",
                   "uncorrectable": "uncorrectable sectors", "reported_uncorrect": "reported read errors",
                   "media_errors": "media errors", "crc": "cable (CRC) errors"}

    def _smart_state(self, h, name, data, now):
        """Warn when a drive's error counters go up, and when an SSD is nearly worn out."""
        hid = h["id"]
        for dr in data.get("drives", []) or []:
            if not isinstance(dr, dict) or not dr.get("dev"):
                continue
            dev = str(dr["dev"])[:60]
            label = dev.replace("/dev/", "") + (f" ({dr['model']})" if dr.get("model") else "")
            rises = []
            for k, word in self.SMART_WORDS.items():
                v = dr.get(k)
                if not isinstance(v, int) or v < 0:
                    continue
                bk = f"{hid}|{dev}|{k}"
                base = self.smart_base.get(bk)
                if base is None or v < base:   # first sight, or the drive was swapped: just remember it
                    self.smart_base[bk] = v
                elif v > base:
                    rises.append((bk, k, word, base, v))
            # at most one message per drive a day, so a drive that is going fast doesn't flood you
            if rises and now - self._smart_alerted.get((hid, dev), 0) > 86400:
                self._smart_alerted[(hid, dev)] = now
                bad = any(k != "crc" for _, k, *_ in rises)
                txt = "; ".join(f"{word}: {v} (was {base})" for _, _, word, base, v in rises)
                self.alerter.send("warning", hid, f"🟠 {name}: drive {label} {'is getting worse' if bad else 'has cable errors'}",
                                  txt + (". This is often how a drive starts to fail. Make sure your backups are current."
                                         if bad else ". Usually a loose or bad SATA cable rather than the drive."))
                for bk, _, _, _, v in rises:
                    self.smart_base[bk] = v
                self._save_alert_state()
            wear, spare = _num(dr.get("wear_pct")), _num(dr.get("spare_pct"))
            if wear is not None:
                self._flag(("wear", hid, dev), wear >= 90,
                           ("warning", f"🟠 {name}: SSD {label} is {wear:.0f}% worn",
                            "It has used up most of its rated writes. Plan to replace it."), None, hid)
            if spare is not None:
                self._flag(("spare", hid, dev), spare < 10,
                           ("warning", f"🟠 {name}: SSD {label} is running out of spare blocks",
                            f"{spare:.0f}% spare left. Plan to replace it."), None, hid)

    def _forecasts(self, now):
        """Hourly: which disks fill up soon at their current pace, and where memory keeps climbing."""
        for hid, h in list(self.items["hosts"].items()):
            st = self.host.get(hid) or {}
            data = st.get("data") or {}
            if not data or not st.get("online") or self.probe_stale(h.get("source")):
                continue
            name = self._label(h)
            fc = {"disks": [], "mem": None, "ts": now}
            alloc = {d.get("mount") for d in data.get("disks") or [] if isinstance(d, dict) and d.get("alloc")}
            for mount, g in self._disk_growth(hid, now).items():
                if mount in alloc:
                    continue
                days = g.get("full_days")
                if days is not None:
                    fc["disks"].append({"mount": mount, "full_days": days, "per_day": g["per_day"]})
                key = ("fill", hid, mount)
                soon = days is not None and (days < 14 if not self.flags.get(key) else days < 21)
                if h.get("alert") is not False:
                    self._flag(key, soon,
                               ("warning", f"🟠 {name}: {mount} will be full in about {max(1, round(days or 0))} days",
                                f"It grows by about {(g.get('per_day') or 0) / 1e9:.1f} GB a day (over the last week)."),
                               (f"✅ {name}: {mount} is no longer filling up fast", ""), hid)
            fc["mem"] = m = self._mem_trend(hid, now)
            key = ("memcreep", hid)
            creeping = bool(m and m["full_days"] is not None and (m["full_days"] < 7 if not self.flags.get(key) else m["full_days"] < 14))
            if h.get("alert") is not False:
                self._flag(key, creeping,
                           ("warning", f"🟠 {name}: memory keeps climbing",
                            f"{m['now']:.0f}% used, up about {m['per_day']:.1f} points a day for {m['days']:.0f} days. "
                            f"At this pace it runs out in about {max(1, round(m['full_days'] or 0))} days. "
                            "Often a program with a memory leak; a restart of it frees the memory." if creeping else ""),
                           (f"✅ {name}: memory has stopped climbing", f"{m['now']:.0f}% used." if m else ""), hid)
            self.forecast[hid] = fc

    def _mem_trend(self, hid, now):
        rows = self.store.q("SELECT (ts/1800)*1800 t, AVG(mem) FROM metrics WHERE hid=? AND ts>=? AND online=1 AND mem IS NOT NULL "
                            "GROUP BY t ORDER BY t", (hid, now - 3 * 86400))
        if len(rows) < 24 or rows[-1][0] - rows[0][0] < 86400:
            return None   # less than a day of data: too early to tell
        n = len(rows)
        mx, my = sum(r[0] for r in rows) / n, sum(r[1] for r in rows) / n
        sxx = sum((r[0] - mx) ** 2 for r in rows)
        sxy = sum((r[0] - mx) * (r[1] - my) for r in rows)
        syy = sum((r[1] - my) ** 2 for r in rows)
        if not sxx:
            return None
        slope = sxy / sxx * 86400   # points a day
        r2 = (sxy * sxy) / (sxx * syy) if syy else 0
        cur = rows[-1][1]
        # a steady climb (r² high), not one big jump or normal ups and downs
        full = (95 - cur) / slope if slope > 0.5 and r2 > 0.6 and cur >= 50 and cur < 95 else None
        return {"now": round(cur, 1), "per_day": round(slope, 2), "r2": round(r2, 2), "days": round((rows[-1][0] - rows[0][0]) / 86400, 1),
                "full_days": None if full is None else round(full, 1)}

    # ---- solar ----
    def _solar_round(self, site, ts, d, live):
        err = str(d.get("error") or "")[:200]
        if not err:
            pv, grid, load = _num(d.get("pv")), _num(d.get("grid")), _num(d.get("load"))
            self.store.write("INSERT INTO solar VALUES (?,?,?,?,?)", [(ts, site, pv, grid, load)])
        if not live:
            return
        st = self.solar.setdefault(site, {"fails": 0})
        st["fails"] = st["fails"] + 1 if err else 0
        keys = ("pv", "grid", "load", "akku", "e_day", "e_year", "e_total", "autonomy", "selfcons")
        st.update(ts=ts, err=err, name=str(d.get("name") or "Solar")[:60],
                  link=str(d.get("link") or "")[:200] if str(d.get("link") or "").startswith(("http://", "https://")) else "")
        if not err:
            st.update({k: _num(d.get(k)) for k in keys}, meter=bool(d.get("meter")), seen=ts)
        label = self._site_label(site)
        # Inverters often drop off for a moment; only say something after 10 minutes without an answer.
        iv = (self.probes.get(site) or {}).get("interval") or self.cfg["general"]["interval"]
        self._flag(("solar", site), st["fails"] * iv >= 600,
                   ("warning", f"🟠 The solar inverter at {label} isn't answering", err or "No answer."),
                   (f"✅ The solar inverter at {label} answers again", ""), "solar:" + site)

    def _solar_energy(self, site, since, until=None):
        """Wh produced, used, bought and sold between two times, added up from the stored readings."""
        rows = self.store.q("SELECT ts, pv, grid, load FROM solar WHERE site=? AND ts>=? AND ts<? ORDER BY ts",
                            (site, since, until or 2**40))
        iv = (self.probes.get(site) or {}).get("interval") or self.cfg["general"]["interval"]
        out = {"pv": 0.0, "load": 0.0, "buy": 0.0, "sell": 0.0, "peak": 0.0}
        prev = None
        for ts, pv, grid, load in rows:
            dt = min(ts - prev, 3 * iv) if prev is not None else iv
            prev = ts
            h = dt / 3600
            out["pv"] += (pv or 0) * h
            out["load"] += (load or 0) * h
            if grid is not None:
                out["buy" if grid > 0 else "sell"] += abs(grid) * h
            out["peak"] = max(out["peak"], pv or 0)
        return {k: round(v, 1) for k, v in out.items()}

    def _day_start(self, now):
        d = datetime.datetime.fromtimestamp(now, self._tz())
        return int(d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    def solar_state(self):
        now = int(time.time())
        out = []
        for site, st in sorted(self.solar.items()):
            if not st.get("ts"):
                continue
            today = self._solar_energy(site, self._day_start(now))
            lab = sum(_num((self.host.get(h["id"]) or {}).get("watts")) or 0 for h in self.items["hosts"].values()
                      if (h.get("source") or "") == site and not self.probe_stale(h.get("source")))
            stale = now - st["ts"] > 600 or self.probe_stale(site)
            out.append({"site": site, "label": self._site_label(site), "name": st.get("name") or "Solar",
                        "location": self.probes[site]["label"] if site in self.probes else self.cfg["general"]["location"],
                        "ts": st["ts"], "seen": st.get("seen"), "stale": stale, "err": st.get("err") or "",
                        "status": "unknown" if stale else "error" if self.flags.get(("solar", site)) else "ok",
                        "link": st.get("link") or "", "meter": st.get("meter", False),
                        **{k: st.get(k) for k in ("pv", "grid", "load", "akku", "e_year", "e_total", "autonomy", "selfcons")},
                        "today": today, "lab_w": round(lab) if lab else None,
                        "muted_until": self._mute_until("solar:" + site)})
        return out

    def _solar_daily(self, site, now, days=30):
        start = self._day_start(now) - (days - 1) * 86400
        rows = self.store.q("SELECT ts, pv, grid, load FROM solar WHERE site=? AND ts>=? ORDER BY ts", (site, start))
        iv = (self.probes.get(site) or {}).get("interval") or self.cfg["general"]["interval"]
        tz = self._tz()
        by, prev = {}, None
        for ts, pv, grid, load in rows:
            dt = min(ts - prev, 3 * iv) if prev is not None else iv
            prev = ts
            day = int(datetime.datetime.fromtimestamp(ts, tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
            e = by.setdefault(day, {"t": day, "pv": 0.0, "load": 0.0, "buy": 0.0, "sell": 0.0})
            h = dt / 3600
            e["pv"] += (pv or 0) * h
            e["load"] += (load or 0) * h
            if grid is not None:
                e["buy" if grid > 0 else "sell"] += abs(grid) * h
        days_out = []
        d = datetime.datetime.fromtimestamp(start, tz)
        for _ in range(days):
            t = int(d.timestamp())
            e = by.get(t, {"t": t, "pv": None, "load": None, "buy": None, "sell": None})
            days_out.append({k: (round(v) if isinstance(v, float) else v) for k, v in e.items()})
            d = (d + datetime.timedelta(days=1, hours=2)).replace(hour=0)   # safe across DST changes
        return days_out

    # ---- internet connection ----
    def _site_label(self, site):
        if site in self.probes:
            return self.probes[site]["label"]
        return self.cfg["general"]["location"] or "home"

    def _inet_round(self, site, ts, d, live):
        loss = _num(d.get("loss"))
        if loss is None:
            return
        loss = max(0.0, min(100.0, loss))
        ms, jit = _num(d.get("ms")), _num(d.get("jitter"))
        self.store.write("INSERT INTO inet VALUES (?,?,?,?,?)", [(ts, site, ms, loss, jit)])
        st = self.inet.setdefault(site, {})
        label = self._site_label(site)
        sp = d.get("speed")
        if isinstance(sp, dict) and _num(sp.get("ts")):
            row = (int(sp["ts"]), site, _num(sp.get("down")), _num(sp.get("up")), _num(sp.get("ms")),
                   str(sp.get("error") or "")[:200] or None)
            self.store.write("INSERT INTO speed VALUES (?,?,?,?,?,?)", [row])
            st["speed"] = {"ts": row[0], "down": row[2], "up": row[3], "ms": row[4], "error": row[5]}
            self._speed_req.pop(site, None)
        # Outages are worked out from every round, also the ones a probe sends late:
        # while the internet is down it can't report, so it sends them once it's back.
        if loss >= 100:
            st.setdefault("out_since", ts)
            st["out_last"] = ts
        elif st.get("out_since"):
            start = st.pop("out_since")
            st.pop("out_last", None)
            if ts - start >= 90:
                tz = self._tz()
                hm = lambda t: datetime.datetime.fromtimestamp(t, tz).strftime("%H:%M")  # noqa: E731
                self.alerter.send("warning", "inet:" + site, f"🌐 The internet at {label} was down",
                                  f"For about {human_dur(ts - start)}, from {hm(start)} to {hm(ts)}.")
        if not live:
            return
        st.update(ts=ts, ms=ms, loss=loss, jitter=jit, testing=bool(d.get("testing")) or bool(self._speed_req.get(site)))
        if isinstance(d.get("targets"), dict):
            st["targets"] = {str(k)[:40]: {kk: _num(v.get(kk)) for kk in ("ms", "loss", "jitter")}
                             for k, v in list(d["targets"].items())[:4] if isinstance(v, dict)}
        ip = d.get("ip")
        try:
            ip = str(ipaddress.ip_address(str(ip))) if ip else None
        except ValueError:
            ip = None
        if ip and ip != st.get("ip"):
            if st.get("ip"):
                self.alerter.send("warning", "inet:" + site, f"🌐 New public IP at {label}",
                                  f"{st['ip']} → {ip}. Update DNS records or firewall rules that use the old address.")
            st["ip"], st["ip_since"] = ip, ts
            self._save_alert_state()
        recent = st.setdefault("recent", deque(maxlen=5))
        recent.append((loss, ms))
        net = self.cfg["internet"]
        bad = False
        part = [x for x in recent if x[0] < 100]   # full outages are reported on their own
        if len(recent) == recent.maxlen and len(part) >= 4 and loss < 100:
            avg_loss = sum(x[0] for x in part) / len(part)
            lat = [x[1] for x in part if x[1] is not None]
            avg_ms = sum(lat) / len(lat) if lat else None
            bad = avg_loss >= float(net["loss_warn"]) or (avg_ms is not None and avg_ms >= float(net["latency_warn"]))
            why = f"{avg_loss:.0f}% packet loss and {avg_ms or 0:.0f} ms on average over the last {len(part)} checks."
        elif self.flags.get(("inet", site)) and loss >= 100:
            bad = True   # down altogether: keep the flag, the outage message comes on its own
        self._flag(("inet", site), bad,
                   ("warning", f"🌐 The internet at {label} is unstable", why if bad and len(part) >= 4 and loss < 100 else ""),
                   (f"🌐 The internet at {label} is stable again", ""), "inet:" + site)

    def internet_state(self):
        now = int(time.time())
        out = []
        for site, st in sorted(self.inet.items()):
            if not st.get("ts"):
                continue
            if "speed" not in st:
                r = self.store.q("SELECT ts, down, up, ms, err FROM speed WHERE site=? ORDER BY ts DESC LIMIT 1", (site,))
                st["speed"] = dict(zip(("ts", "down", "up", "ms", "error"), r[0])) if r else None
            day = self.store.q("SELECT COUNT(*), SUM(loss>=100), AVG(ms), AVG(loss) FROM inet WHERE site=? AND ts>=?",
                               (site, now - 86400))[0]
            stale = now - st["ts"] > 600 or self.probe_stale(site)
            status = ("unknown" if stale else "down" if st["loss"] >= 100
                      else "warn" if self.flags.get(("inet", site)) else "ok")
            out.append({"site": site, "label": self._site_label(site), "ts": st["ts"], "status": status,
                        "location": self.probes[site]["label"] if site in self.probes else self.cfg["general"]["location"],
                        "ms": st.get("ms"), "loss": st.get("loss"), "jitter": st.get("jitter"), "targets": st.get("targets") or {},
                        "ip": st.get("ip"), "ip_since": st.get("ip_since"), "speed": st.get("speed"),
                        "testing": bool(st.get("testing")) and now - st["ts"] < 900,
                        "uptime_24h": round(100 * (1 - (day[1] or 0) / day[0]), 2) if day[0] else None,
                        "ms_24h": None if day[2] is None else round(day[2], 1),
                        "loss_24h": None if day[3] is None else round(day[3], 2),
                        "muted_until": self._mute_until("inet:" + site)})
        return out

    def _inet_outages(self, site, since, now):
        """No internet (every ping lost) and no data (nothing reported: power, the probe, or the line)."""
        rows = self.store.q("SELECT ts, loss FROM inet WHERE site=? AND ts>=? ORDER BY ts", (site, since))
        iv = (self.probes.get(site) or {}).get("interval") or self.cfg["general"]["interval"]
        out, start, prev = [], None, None
        for ts, loss in rows:
            if prev is not None and ts - prev > max(3 * iv, 300):
                out.append({"start": prev, "end": ts, "kind": "nodata"})
            if loss >= 100 and start is None:
                start = ts
            elif loss < 100 and start is not None:
                out.append({"start": start, "end": ts, "kind": "down"})
                start = None
            prev = ts
        if start is not None:
            out.append({"start": start, "end": None, "kind": "down"})
        out = [o for o in out if (o["end"] or now) - o["start"] >= 60]
        return sorted(out, key=lambda o: o["start"], reverse=True)[:50]

    def _flag(self, key, on, on_msg, off_msg, ref):
        """Send on_msg when a condition starts and off_msg when it clears."""
        if on and not self.flags.get(key):
            self.flags[key] = True
            self.alerter.send(*on_msg[:1], ref, *on_msg[1:])
        elif not on and self.flags.get(key):
            self.flags[key] = False
            if off_msg:
                self.alerter.send("ok", ref, *off_msg)

    def _host_state(self, h, now, data, err, watts, ping_ms):
        thr = self.thr
        st = self.host.setdefault(h["id"], {"fails": 0, "alerted": False, "online": data is not None, "since": now})
        online = data is not None
        st["fails"] = 0 if online else st["fails"] + 1
        if not online and st["fails"] == 1:
            st["down_at"] = now
        if online != st["online"] and (online or st["fails"] >= thr):
            st["online"], st["since"] = online, now
        if online:
            st["data"] = data
            st["seen"] = now
        st.update(err=err, watts=watts, ping=ping_ms, checked=now)
        if h["kind"] == "none" or h.get("alert") is False:
            return
        name, hid = self._label(h), h["id"]
        if not online and st["fails"] >= thr and not st["alerted"] and not self._calibrating(hid, now):
            st["alerted"] = True
            self.alerter.send("critical", hid, f"🔴 {name} is offline",
                              f"{err or 'No answer'}. " + (f"Last seen {human_dur(now - st['seen'])} ago." if st.get("seen")
                                                         else "Not seen since the collector started."), kind="host_down")
        elif online and st["alerted"]:
            st["alerted"] = False
            self.alerter.send("ok", hid, f"✅ {name} is back online",
                              f"Offline for about {human_dur(now - (st.get('down_at') or now))}.", kind="host_up")
        if not online:
            return
        for d in data.get("disks", []):
            if not isinstance(d, dict) or not d.get("mount") or d.get("alloc"):
                continue  # alloc: thick-LVM allocation, full by design
            pct, total, used = _num(d.get("pct")) or 0, _num(d.get("total")) or 0, _num(d.get("used")) or 0
            self._flag(("disk", hid, d["mount"]), pct >= h["disk_warn"] if not self.flags.get(("disk", hid, d["mount"])) else pct >= h["disk_warn"] - 3,
                       ("warning", f"🟠 {name}: {d['mount']} is {pct:.0f}% full", f"{(total - used) / 1e9:.0f} GB left of {total / 1e9:.0f} GB."),
                       (f"✅ {name}: {d['mount']} is back under {h['disk_warn']}%", f"Now {pct:.0f}% full."), hid)
        t = _num(data.get("temp_c"))
        if t is not None:
            hot = t >= h["temp_warn"] if not self.flags.get(("temp", hid)) else t >= h["temp_warn"] - 5
            self._flag(("temp", hid), hot, ("warning", f"🟠 {name} is running hot", f"CPU at {t:.0f} °C, above your {h['temp_warn']} °C limit."),
                       (f"✅ {name} has cooled down", f"CPU now {t:.0f} °C."), hid)
        for dr in data.get("drives", []) or []:
            if not isinstance(dr, dict) or _num(dr.get("temp_c")) is None:
                continue
            t, lim, key = _num(dr["temp_c"]), h["drive_temp_warn"], ("dtemp", hid, str(dr.get("dev")))
            hot = t >= lim if not self.flags.get(key) else t >= lim - 3
            self._flag(key, hot, ("warning", f"🟠 {name}: drive {dr.get('dev')} is hot", f"{t:.0f} °C, above your {lim} °C limit."),
                       (f"✅ {name}: drive {dr.get('dev')} has cooled down", f"Now {t:.0f} °C."), hid)
        self._smart_state(h, name, data, now)
        self._power_result(h, name, data, now)
        for item in data.get("health", []) or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            self._flag(("health", hid, str(item["name"])), not item.get("ok"),
                       ("critical", f"🔴 {name}: {item['name']} {str(item.get('detail') or 'has a problem').lower()}",
                        "The server now runs without a spare power supply. Check its cable and outlet first."
                        if item.get("kind") == "psu" else
                        "Check it soon. A failing drive or degraded pool can lose data."),
                       (f"✅ {name}: {item['name']} is healthy again", str(item.get("detail") or "")), hid)
        self._backup_state(h, data)
        if h.get("guest_alerts", True):
            for g in data.get("guests", []) or []:
                if not isinstance(g, dict) or g.get("id") is None:
                    continue
                key = (hid, str(g["id"]))
                prev, cur = self.guest_prev.get(key), g.get("status")
                self.guest_prev[key] = cur
                label = f"{'Container' if g.get('type') == 'ct' else 'VM'} {g['id']}" + (f" ({g.get('name')})" if g.get("name") else "")
                fkey = ("guest", hid, str(g["id"]))
                if prev == "running" and cur != "running":
                    self._flag(fkey, True, ("warning", f"🟠 {name}: {label} stopped", f"It was running and is now {cur}."), None, hid)
                elif cur == "running" and self.flags.get(fkey):
                    self._flag(fkey, False, None, (f"✅ {name}: {label} is running again", "It was started again."), hid)
            for c in data.get("containers", []) or []:
                if not isinstance(c, dict) or not c.get("name"):
                    continue
                cname = str(c["name"])[:60]
                key = (hid, "docker:" + cname)
                shown = self._ptero_label(cname)
                prev, cur = self.guest_prev.get(key), str(c.get("state") or "")
                self.guest_prev[key] = cur
                fkey = ("docker", hid, cname)
                if prev == "running" and cur != "running":
                    why = f"exit code {c.get('exit_code')}" if c.get("exit_code") not in (None, 0) else str(c.get("status") or cur)
                    self._flag(fkey, True, ("warning", f"🟠 {name}: {shown} stopped", f"It was running and is now {cur} ({why})."), None, hid)
                elif cur == "running" and self.flags.get(fkey):
                    self._flag(fkey, False, None, (f"✅ {name}: {shown} is running again", str(c.get("status") or "")), hid)
                hkey = ("dhealth", hid, cname)
                self._flag(hkey, c.get("health") == "unhealthy" and cur == "running",
                           ("warning", f"🟠 {name}: {shown} is unhealthy", "Its health check is failing. " + str(c.get("status") or "")),
                           (f"✅ {name}: {shown} is healthy again", str(c.get("status") or "")), hid)

    def _backup_state(self, h, data):
        b = data.get("backups") if isinstance(data.get("backups"), dict) else None
        runs = [r for r in (b or {}).get("runs") or [] if isinstance(r, dict) and _num(r.get("end"))]
        if not runs:
            return
        last = max(runs, key=lambda r: r["end"])
        name = self._label(h)
        self._flag(("backup", h["id"]), not last.get("ok"),
                   ("warning", f"🟠 {name}: the last backup run failed", f"Proxmox says: {str(last.get('status') or 'error')[:150]}. "
                    "Open Datacenter → Backup or the task log for details."),
                   (f"✅ {name}: backups are working again", "The latest backup run finished OK."), h["id"])

    def _ups_state(self, u, now, res):
        st = self.ups.setdefault(u["id"], {})
        if "error" in res:
            st.update(err=str(res["error"])[:200], checked=now, online=False)
            return
        st.update(data=res, err="", checked=now, online=True)
        name = self._label(u)
        self._flag(("onbatt", u["id"]), bool(res.get("onbatt")),
                   ("warning", f"🟠 {name} is on battery",
                    f"{res.get('charge') or '?'}% charge, about {round((_num(res.get('runtime_s')) or 0) / 60)} min left."),
                   (f"✅ {name} is back on mains power", f"Battery at {res.get('charge') or '?'}%."), u["id"])
        self._flag(("lowbatt", u["id"]), bool(res.get("lowbatt")),
                   ("critical", f"🔴 {name} battery is low", "Hosts may shut down soon."), None, u["id"])

    # ---- API payloads ----
    def state(self):
        with self.lock:
            return self._state()

    def _state(self):
        now = int(time.time())
        hour0 = (now // 3600) * 3600 - 23 * 3600
        hosts = self.items["hosts"]
        out_s = []
        pub = {}
        for s in self.items["services"].values():
            stale = self.probe_stale(s["source"])
            st = {} if stale else self.svc.get(s["id"], {})
            up = {}
            for k, (span, _) in RANGES.items():
                r = self.store.q("SELECT AVG(up), COUNT(*) FROM checks WHERE sid=? AND ts>=?", (s["id"], now - span))
                up[k] = round(r[0][0] * 100, 3) if r and r[0][1] else None
            hrs = {t: (u, ms) for t, u, ms in self.store.q(
                "SELECT (ts/3600)*3600 t, AVG(up), AVG(ms) FROM checks WHERE sid=? AND ts>=? GROUP BY t",
                (s["id"], hour0))}
            hours = [{"t": t, "up": hrs[t][0] if t in hrs else None,
                      "ms": round(hrs[t][1], 1) if t in hrs and hrs[t][1] is not None else None}
                     for t in range(hour0, hour0 + 24 * 3600, 3600)]
            h = hosts.get(s.get("host") or "")
            if s["id"].startswith("public:"):
                pub[s.get("parent")] = {"id": s["id"], "url": s.get("target") or "", "up": st.get("up"), "info": st.get("info") or {},
                                        "ms": round(st["ms"], 1) if st.get("ms") is not None else None,
                                        "err": st.get("err", ""), "since": st.get("since"), "uptime": up}
                continue
            out_s.append({
                "id": s["id"], "name": s["name"], "group": s.get("group") or "", "check": s.get("check") or "",
                "target": s.get("target") or "", "link": s.get("link") or "", "host": s.get("host") or None,
                "host_name": h["name"] if h else None, "location": s["location"], "stale": stale,
                "up": st.get("up"), "ms": round(st["ms"], 1) if st.get("ms") is not None else None,
                "err": st.get("err", ""), "since": st.get("since"), "checked": st.get("checked"),
                "info": st.get("info") or {}, "uptime": up, "hours": hours, "ui": bool(s.get("ui")), "muted_until": self._mute_until(s["id"]),
                "shared": s["id"] in self.layout["public"],
            })
        for x in out_s:
            x["public"] = pub.get(x["id"])
        out_h = []
        for h in hosts.values():
            stale = self.probe_stale(h["source"])
            st = {} if stale else self.host.get(h["id"], {})
            out_h.append({
                "id": h["id"], "name": h["name"], "kind": h.get("kind") or "none", "link": h.get("link") or "",
                "location": h["location"], "stale": stale,
                "online": st.get("online") if h.get("kind") != "none" else None,
                "since": st.get("since"), "err": st.get("err", ""), "data": st.get("data") or {},
                "watts": st.get("watts"), "ping": st.get("ping"), "checked": st.get("checked"),
                "disk_warn": h["disk_warn"], "temp_warn": h["temp_warn"], "drive_temp_warn": h.get("drive_temp_warn", 55),
                "has_power": bool(h.get("has_power")), "ui": bool(h.get("ui")), "muted_until": self._mute_until(h["id"]),
                "shared": h["id"] in self.layout["public"], "forecast": self.forecast.get(h["id"]), "addr": h.get("addr") or "",
            })
        self._annotate_ptero(out_h)
        self._link_containers(out_s, out_h)
        out_u = []
        for u in self.items["ups"].values():
            stale = self.probe_stale(u["source"])
            st = {} if stale else self.ups.get(u["id"], {})
            out_u.append({"id": u["id"], "name": u["name"], "location": u["location"], "stale": stale,
                          "online": st.get("online"), "err": st.get("err", ""), "data": st.get("data") or {}})
        locations = []
        if any(self.cfg[k] for k in KINDS) or not self.probes:
            locations.append({"name": self.cfg["general"]["location"], "kind": "server", "last": self.last_tick, "ok": True})
        for name, p in self.probes.items():
            locations.append({"name": p["label"], "kind": "probe", "last": p["last"], "ok": not self.probe_stale(name),
                              "interval": p["interval"]})
        ev = [{"ts": t, "level": l, "ref": r, "title": ti, "body": b} for t, l, r, ti, b in
              self.store.q("SELECT ts, level, ref, title, body FROM events WHERE ts>=? ORDER BY ts DESC LIMIT 40", (now - 7 * 86400,))]
        return {"title": self.cfg["general"]["title"], "now": now, "interval": self.cfg["general"]["interval"],
                "last_check": self.last_tick, "services": out_s, "hosts": out_h, "ups": out_u,
                "locations": locations, "events": ev, "alert_channels": self.alerter.channels(),
                "can_edit": self.can_edit, "pterodactyl": self.ptero_state(), "versions": self.versions_state(), "mute_all": self._mute_until("*"), "auth": bool(self.cfg["general"]["password"]),
                "internet": self.internet_state(), "solar": self.solar_state(),
                "layout": {k: self.layout[k] for k in ("groups", "services", "hosts", "hidden")}}

    # ---- Discord commands ----
    DUR_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(m|min|mins|minutes?|h|hrs?|hours?|d|days?)?$", re.I)

    def _find_item(self, q, only=None):
        q = q.strip().lower()
        if q in ("all", "everything", "*") and not only:
            return "*", "everything"
        hits = []
        for kind in ((only,) if only else ("hosts", "services")):
            for iid, m in self.items[kind].items():
                names = {str(m.get("name") or "").lower(), iid.lower(), iid.split(".")[-1].lower()}
                if q in names:
                    return iid, m.get("name") or iid
                if any(q in n for n in names):
                    hits.append((iid, m.get("name") or iid))
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise ValueError(f"\"{q}\" matches {len(hits)} things: {', '.join(n for _, n in hits[:6])}. Be more exact.")
        raise ValueError(f"Nothing called \"{q}\". Try `status` to see names.")

    # Answers are a plain string or a card: {"title", "description", "color", "fields", "buttons", "url"}.
    GREEN, AMBER, RED, PLUM = 0x0AAC23, 0xFBB315, 0xDC3C3D, 0x8F7AA8

    def discord_command(self, text):
        words = text.split()
        cmd, rest = words[0].lower().lstrip("/!"), words[1:]
        arg = " ".join(rest)
        with self.lock:
            if cmd in ("help", "?", "commands"):
                return self._help_card()
            if cmd in ("status", "s", "st"):
                return self._status_card()
            if cmd in ("host", "h", "server", "machine"):
                return self._host_card(self._find_item(arg, "hosts")[0]) if arg else "Which host? For example `/host pve`."
            if cmd in ("service", "svc", "check"):
                return self._service_card(self._find_item(arg, "services")[0]) if arg else "Which service? For example `/service jellyfin`."
            if cmd in ("players", "minecraft", "mc"):
                return self._players_card()
            if cmd in ("containers", "docker", "c"):
                return self._containers_card(self._find_item(arg, "hosts")[0] if arg else None)
            if cmd in ("vms", "guests", "proxmox"):
                return self._vms_card()
            if cmd in ("backups", "backup"):
                return self._backups_card()
            if cmd in ("internet", "net", "wan", "ping", "speed"):
                return self._internet_card()
            if cmd in ("solar", "sun", "pv", "fronius"):
                return self._solar_card()
            if cmd in ("alerts", "events", "history", "log"):
                return self._alerts_card()
            if cmd in ("mutes", "muted", "paused"):
                return self._mutes_card()
            if cmd in ("mute", "pause", "snooze"):
                if not rest:
                    return "Mute what? For example `mute pve 2h` or `mute all 30m`."
                dur, secs = rest[-1], 3600
                mt = self.DUR_RE.match(dur) if len(rest) > 1 or dur.lower() not in ("all", "everything") else None
                if mt and len(rest) > 1:
                    n, unit = float(mt.group(1)), (mt.group(2) or "h").lower()[0]
                    secs = n * {"m": 60, "h": 3600, "d": 86400}[unit]
                    rest = rest[:-1]
                secs = min(max(secs, 60), 30 * 86400)
                iid, name = self._find_item(" ".join(rest))
                self.layout["mute"][iid] = int(time.time() + secs)
                self._save_layout()
                extra = " and the services on it" if iid in self.items["hosts"] else ""
                return {"title": f"🔕 Paused: {name}", "color": self.PLUM,
                        "description": f"No alerts for {name}{extra} until <t:{int(time.time() + secs)}:t> ({human_dur(secs)}).",
                        "buttons": [("Unmute", f"unmute:{iid}")]}
            if cmd in ("unmute", "resume", "unpause"):
                if not rest or arg.lower() in ("all", "everything", "*"):
                    self.layout["mute"] = {}
                    self._save_layout()
                    return "🔔 All alerts are on again."
                iid, name = self._find_item(arg)
                self.layout["mute"].pop(iid, None)
                self._save_layout()
                return f"🔔 Alerts for {name} are on again."
            if cmd in ("updates", "update", "versions"):
                return self._updates_text()
        return "I don't know that one. Send `/help` for the commands."

    def discord_button(self, custom_id):
        """A button under a card or an alert: mute:<id>:<dur>, unmute:<id>, show:<id>, refresh:<command>."""
        kind, _, rest = custom_id.partition(":")
        if kind == "mute":
            iid, _, dur = rest.rpartition(":")
            return self.discord_command(f"mute {iid} {dur}")
        if kind == "unmute":
            return self.discord_command(f"unmute {rest}")
        if kind == "show":
            with self.lock:
                return self._host_card(rest) if rest in self.items["hosts"] else self._service_card(rest)
        if kind == "refresh":
            return self.discord_command(rest)
        if kind == "speedtest":
            try:
                self.manage({"op": "speedtest", "site": rest})
            except ValueError as e:
                return f"Couldn't start it: {e}"
            return "⏱️ Speed test started. It takes about a minute; `/internet` shows the result."
        return "That button is from an older version."

    def mute_target(self, ref):
        """The item an alert is about, if it can be muted from the alert."""
        ref = str(ref or "")
        ref = ref[7:] if ref.startswith("public:") else ref
        return ref if any(ref in self.items[k] for k in ("hosts", "services")) and len(ref) < 80 else None

    def _open_url(self, iid=None, kind="host"):
        base = (self.cfg["alerts"].get("dashboard_url") or "").rstrip("/")
        if not base:
            return ""
        return f"{base}/#{kind}={urllib.parse.quote(iid, safe='')}" if iid else base + "/"

    @staticmethod
    def _bytes(n):
        n = _num(n)
        if n is None:
            return "?"
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if abs(n) < 1000 or unit == "TB":
                return f"{n:.0f} {unit}" if unit in ("B", "KB") or n >= 100 else f"{n:.1f} {unit}"
            n /= 1000

    @staticmethod
    def _rate(n):
        n = (_num(n) or 0) * 8
        for unit in ("bit/s", "kbit/s", "Mbit/s", "Gbit/s"):
            if n < 1000 or unit == "Gbit/s":
                return f"{n:.0f} {unit}" if n >= 100 or unit == "bit/s" else f"{n:.1f} {unit}"
            n /= 1000

    @staticmethod
    def _bar(pct, width=10):
        pct = max(0.0, min(100.0, _num(pct) or 0))
        full = round(pct / 100 * width)
        return "▰" * full + "▱" * (width - full) + f" {pct:.0f}%"

    def _help_card(self):
        rows = [("/status", "what's down, offline or needs a look"), ("/host", "one machine: CPU, memory, disks, updates, VMs, containers"),
                ("/service", "one service: state, response time, uptime, outages"), ("/players", "who's on your Minecraft servers"),
                ("/containers", "Docker containers, stopped ones first"), ("/vms", "Proxmox VMs and LXCs"),
                ("/backups", "last backup run and old backups"), ("/internet", "home internet: latency, speed, outages"),
                ("/solar", "solar power now and today"),
                ("/alerts", "the last alerts"),
                ("/mute", "pause alerts (a host includes its services)"), ("/unmute", "turn them back on"),
                ("/mutes", "what's paused"), ("/updates", "machines on an older version")]
        return {"title": "What I can do", "color": self.PLUM,
                "description": "\n".join(f"`{c}` {d}" for c, d in rows) +
                               "\n\nTyped works too: `host pve`, `mute jellyfin 2h`, `unmute all`. Alerts come with Mute buttons."}

    def _status_card(self):
        txt = self._status_text()
        lines = txt.split("\n")
        bad = any(x.startswith("🔴") for x in lines)
        warn = any(x.startswith("🟠") for x in lines)
        card = {"title": lines[0].replace("**", ""), "description": "\n".join(lines[1:])[:4000] or "Nothing needs a look.",
                "color": self.RED if bad else self.AMBER if warn else self.GREEN, "url": self._open_url(),
                "buttons": [("Refresh", "refresh:status")]}
        if bad or warn:
            card["buttons"].insert(0, ("Mute all 1 h", "mute:*:1h"))
        return card

    def _host_card(self, hid):
        m, st = self.items["hosts"][hid], self.host.get(hid) or {}
        d = st.get("data") or {}
        online = st.get("online")
        dot = "🟢" if online else "🔴" if online is False else "⚪"
        sub = [x for x in (d.get("os"), f"up {human_dur(d['uptime_s'])}" if d.get("uptime_s") else "", m.get("location")) if x]
        f = []
        if online:
            if d.get("cpu_pct") is not None:
                f.append(("CPU", self._bar(d["cpu_pct"]) + (f"\nload {d['load1']:.2f}" if _num(d.get("load1")) is not None else ""), True))
            if d.get("mem_pct") is not None:
                f.append(("Memory", self._bar(d["mem_pct"]) + f"\n{self._bytes(d.get('mem_used'))} of {self._bytes(d.get('mem_total'))}", True))
            if _num(d.get("temp_c")) is not None:
                f.append(("Temperature", f"{d['temp_c']:.0f} °C", True))
            if _num(st.get("watts")) is not None:
                how = (d.get("power") or {}).get("kind") if isinstance(d.get("power"), dict) else ""
                f.append(("Power", f"{st['watts']:.0f} W" + ("" if how in ("", "measured", None) else f"\n{how}"), True))
            net = d.get("net") or {}
            if net.get("rx") is not None:
                f.append(("Network", f"↓ {self._rate(net['rx'])}\n↑ {self._rate(net.get('tx'))}", True))
            disks = sorted([x for x in d.get("disks") or [] if isinstance(x, dict) and not x.get("alloc")], key=lambda x: -(_num(x.get("pct")) or 0))
            if disks:
                f.append(("Disks", "\n".join(f"`{str(x.get('mount'))[:22]}` {self._bar(x.get('pct'), 8)}" for x in disks[:5]), False))
            g = d.get("guests") or []
            if g:
                f.append(("VMs and LXCs", f"{sum(1 for x in g if x.get('status') == 'running')} of {len(g)} running", True))
            c = d.get("containers") or []
            if c:
                down = [x for x in c if x.get("state") != "running"]
                f.append(("Containers", f"{len(c) - len(down)} of {len(c)} running" + (f"\nstopped: {', '.join((x.get('label') or x.get('name')) for x in down[:4])}" if down else ""), True))
            u = d.get("updates") if isinstance(d.get("updates"), dict) else {}
            if u:
                f.append(("Updates", (f"{u.get('packages', 0)} waiting" + (f", {u['security']} security" if u.get("security") else "") if u.get("packages") else "up to date")
                          + ("\n⚠️ needs a reboot" if u.get("reboot") else ""), True))
            bad = [x for x in d.get("health") or [] if isinstance(x, dict) and x.get("ok") is False]
            if bad:
                f.append(("Health", "\n".join(f"⚠️ {x.get('name')}: {x.get('detail') or ''}" for x in bad[:5]), False))
            warn = self._early_lines(hid, d)
            if warn:
                f.append(("Early warnings", "\n".join(warn[:5]), False))
        else:
            f.append(("Offline", f"{st.get('err') or 'No answer'}" + (f"\nsince <t:{int(st['since'])}:R>" if st.get("since") else ""), False))
        if self.is_muted(hid):
            f.append(("Alerts", f"🔕 paused until <t:{self.layout['mute'].get(hid) or self.layout['mute'].get('*')}:t>", True))
        color = self.RED if online is False else self.AMBER if any(n in ("Health", "Early warnings") for n, _, _ in f) else self.GREEN if online else self.PLUM
        return {"title": f"{dot} {m['name']}", "description": " · ".join(sub), "color": color, "url": self._open_url(hid, "host"),
                "fields": f, "buttons": [("Mute 1 h", f"mute:{hid}:1h"), ("Mute 1 day", f"mute:{hid}:1d"), ("Refresh", f"refresh:host {hid}")]}

    def _service_card(self, sid):
        m, st = self.items["services"][sid], self.svc.get(sid) or {}
        up = st.get("up")
        dot = "🟢" if up else "🔴" if up is False else "⚪"
        f = [("State", ("up" if up else "down" if up is False else "waiting") + (f" since <t:{int(st['since'])}:R>" if st.get("since") else ""), True)]
        if up and st.get("ms") is not None:
            f.append(("Response", f"{st['ms']:.0f} ms", True))
        if up is False and st.get("err"):
            f.append(("Error", str(st["err"])[:200], False))
        now = int(time.time())
        for label, span in (("24 h", 86400), ("7 days", 7 * 86400), ("30 days", 30 * 86400)):
            r = self.store.q("SELECT AVG(up), COUNT(*) FROM checks WHERE sid=? AND ts>=?", (sid, now - span))
            if r and r[0][1]:
                f.append((f"Uptime {label}", f"{100 * r[0][0]:.2f}%", True))
        info = st.get("info") or {}
        if info.get("players") is not None:
            f.append(("Players", f"{int(info['players'])} of {int(info.get('max') or 0)}" + (f"\n{info['version']}" if info.get("version") else ""), True))
        if info.get("cert_days") is not None:
            f.append(("Certificate", f"valid for {info['cert_days']:.0f} more days", True))
        last = self.store.q("SELECT ts, title FROM events WHERE ref=? AND level!='ok' ORDER BY ts DESC LIMIT 1", (sid,))
        if last:
            f.append(("Last problem", f"<t:{last[0][0]}:R>: {last[0][1]}"[:200], False))
        hid = self._service_host(sid)
        sub = [x for x in (m.get("target"), f"on {self.items['hosts'][hid]['name']}" if hid else "", m.get("location")) if x]
        if self.is_muted(sid):
            f.append(("Alerts", "🔕 paused", True))
        return {"title": f"{dot} {m['name']}", "description": " · ".join(sub), "fields": f, "url": self._open_url(sid, "service"),
                "color": self.RED if up is False else self.GREEN if up else self.PLUM,
                "buttons": [("Mute 1 h", f"mute:{sid}:1h"), ("Mute 1 day", f"mute:{sid}:1d"), ("Refresh", f"refresh:service {sid}")]}

    def _players_card(self):
        rows = []
        for sid, m in self.items["services"].items():
            if m.get("check") != "minecraft":
                continue
            st = self.svc.get(sid) or {}
            info = st.get("info") or {}
            if st.get("up"):
                rows.append((-(info.get("players") or 0), f"🟢 **{m['name']}**: {int(info.get('players') or 0)} of {int(info.get('max') or 0)} online"
                             + (f" · {info['version']}" if info.get("version") else "")))
            else:
                rows.append((1, f"🔴 **{m['name']}**: {'down' if st.get('up') is False else 'no data yet'}"))
        if not rows:
            return "No Minecraft checks set up. Add one with the check type Minecraft, or use + Add as service on a game server."
        total = int(sum(-r[0] for r in rows if r[0] <= 0))
        return {"title": f"🎮 {total} player{'s' if total != 1 else ''} online", "color": self.GREEN,
                "description": "\n".join(x for _, x in sorted(rows)), "buttons": [("Refresh", "refresh:players")]}

    def _containers_card(self, only=None):
        parts, bad_total = [], 0
        for hid, m in self.items["hosts"].items():
            if only and hid != only:
                continue
            st = self.host.get(hid) or {}
            c = [x for x in (st.get("data") or {}).get("containers") or [] if isinstance(x, dict)]
            if not c:
                continue
            bad = [x for x in c if x.get("state") != "running" or x.get("health") == "unhealthy"]
            bad_total += len(bad)
            ok = [x for x in c if x not in bad]
            line = f"**{m['name']}**: {len(ok)} of {len(c)} running"
            for x in bad[:8]:
                line += f"\n🔴 {x.get('label') or x.get('name')}: {x.get('health') if x.get('health') == 'unhealthy' else x.get('status') or x.get('state')}"
            names = ", ".join((x.get("label") or x.get("name")) for x in sorted(ok, key=lambda x: -(_num(x.get("cpu_pct")) or 0))[:12])
            if names:
                line += f"\n🟢 {names}{'…' if len(ok) > 12 else ''}"
            parts.append(line)
        if not parts:
            return "No containers seen. The agent lists them where it can read Docker."
        return {"title": "🐳 Docker containers", "color": self.AMBER if bad_total else self.GREEN,
                "description": "\n\n".join(parts)[:4000], "buttons": [("Refresh", f"refresh:containers {only or ''}".strip())]}

    def _vms_card(self):
        parts = []
        for hid, m in self.items["hosts"].items():
            g = (self.host.get(hid) or {}).get("data", {}).get("guests") or []
            if not g:
                continue
            lines = [f"**{m['name']}**: {sum(1 for x in g if x.get('status') == 'running')} of {len(g)} running"]
            for x in sorted(g, key=lambda x: (x.get("status") != "running", x.get("id") or 0))[:20]:
                on = x.get("status") == "running"
                gid = f"`{x['id']}` " if (_num(x.get("id")) or 0) < 100000 else ""
                lines.append(f"{'🟢' if on else '⚪'} {gid}{x.get('name') or ''}"
                             + ((f" · CPU {x.get('cpu_pct') or 0:.0f}% · {self._bytes(x.get('mem'))}" if x.get("mem") else "") if on else f" · {x.get('status')}"))
            parts.append("\n".join(lines))
        if not parts:
            return "No Proxmox or TrueNAS machine with VMs yet."
        return {"title": "🖥️ VMs and LXCs", "color": self.PLUM, "description": "\n\n".join(parts)[:4000],
                "buttons": [("Refresh", "refresh:vms")]}

    def _backups_card(self):
        parts, worst = [], self.GREEN
        for hid, m in self.items["hosts"].items():
            d = (self.host.get(hid) or {}).get("data") or {}
            b = d.get("backups")
            if not isinstance(b, dict):
                continue
            runs = sorted([r for r in b.get("runs") or [] if isinstance(r, dict) and r.get("end")], key=lambda r: -r["end"])
            line = f"**{m['name']}**"
            if runs:
                r = runs[0]
                line += f"\n{'✅' if r.get('ok') else '❌'} last run <t:{int(r['end'])}:R>" + ("" if r.get("ok") else f": {r.get('status')}")
                if not r.get("ok"):
                    worst = self.RED
            old = stale_backups(d, time.time())
            if old:
                worst = self.AMBER if worst == self.GREEN else worst
                line += "\n⚠️ no backup in 3+ days: " + ", ".join(str(g.get("name") or g.get("id")) for g, _ in old[:8])
            elif b.get("latest"):
                line += "\nevery running VM/LXC has a recent backup"
            parts.append(line)
        if not parts:
            return "No backup info yet. It comes from the proxmox agent."
        return {"title": "💾 Backups", "color": worst, "description": "\n\n".join(parts)[:4000]}

    def _early_lines(self, hid, d):
        fc, out = self.forecast.get(hid) or {}, []
        for x in fc.get("disks") or []:
            if x.get("full_days") is not None and x["full_days"] < 30:
                out.append(f"💽 {x['mount']} full in ~{max(1, round(x['full_days']))} days")
        m = fc.get("mem")
        if m and m.get("full_days") is not None:
            out.append(f"🧠 memory climbing {m['per_day']:.1f} points/day ({m['now']:.0f}% now)")
        for dr in d.get("drives") or []:
            if not isinstance(dr, dict):
                continue
            bad = [f"{dr[k]} {w}" for k, w in self.SMART_WORDS.items() if isinstance(dr.get(k), int) and dr[k] > 0]
            if isinstance(dr.get("wear_pct"), int) and dr["wear_pct"] >= 80:
                bad.append(f"{dr['wear_pct']}% worn")
            if bad:
                out.append(f"🩺 {str(dr.get('dev', '')).replace('/dev/', '')}: " + ", ".join(bad))
        return out

    @staticmethod
    def _kwh(wh):
        return "–" if wh is None else f"{wh / 1000:.1f} kWh" if wh < 100000 else f"{wh / 1000:.0f} kWh"

    @staticmethod
    def _w(w):
        return "–" if w is None else f"{w / 1000:.2f} kW" if abs(w) >= 1000 else f"{w:.0f} W"

    def _solar_card(self):
        L = self.solar_state()
        if not L:
            return "No solar data yet. Add a [solar] section with the inverter's address to the home probe's config.toml."
        parts, color = [], self.GREEN
        for n in L:
            head = f"**☀️ {n['name']}**" + (f" · {n['location']}" if len(L) > 1 and n.get("location") else "")
            if n["status"] != "ok":
                color = self.AMBER
                parts.append(f"{head}\n⚠️ {n['err'] or 'no data right now'}")
                continue
            t = n["today"]
            line = f"{head}\n☀️ producing **{self._w(n['pv'])}**"
            if n.get("load") is not None:
                line += f" · 🏠 using {self._w(n['load'])}"
            if n.get("grid") is not None:
                line += f"\n{'⬆️ selling' if n['grid'] < 0 else '⬇️ buying'} {self._w(abs(n['grid']))} {'to' if n['grid'] < 0 else 'from'} the grid"
            line += f"\n📅 today: {self._kwh(t['pv'])} produced (peak {self._w(t['peak'])})"
            if n.get("meter"):
                line += f", {self._kwh(t['load'])} used, {self._kwh(t['sell'])} sold, {self._kwh(t['buy'])} bought"
            if n.get("lab_w") and n.get("pv") is not None:
                line += f"\n🖥️ your lab draws {self._w(n['lab_w'])}: " + (
                    "fully covered by the sun right now" if n["pv"] >= n["lab_w"] else f"the sun covers {100 * n['pv'] / n['lab_w']:.0f}%")
            if n.get("e_total"):
                line += f"\n🔆 {self._kwh(n['e_total'])} produced in total (inverter counter)"
            parts.append(line)
        return {"title": "☀️ Solar", "color": color, "description": "\n\n".join(parts)[:4000],
                "url": self._open_url(L[0]["site"], "solar"), "buttons": [("Refresh", "refresh:solar")]}

    def _internet_card(self):
        L = self.internet_state()
        if not L:
            return "No internet measurements yet. They come from the home probe (or a server without probes)."
        parts, worst, buttons = [], self.GREEN, []
        for n in L:
            dot = {"ok": "🟢", "warn": "🟠", "down": "🔴"}.get(n["status"], "⚪")
            if n["status"] in ("down", "warn"):
                worst = self.RED if n["status"] == "down" or worst == self.RED else self.AMBER
            line = (f"**{dot} {n['label']}**\n{_fmt_ms(n['ms'])} latency · {n['loss']:g}% loss"
                    + (f" · {n['jitter']:g} ms jitter" if n.get("jitter") is not None else ""))
            if n.get("uptime_24h") is not None:
                line += f"\n{n['uptime_24h']:g}% online in the last 24 hours"
            sp = n.get("speed") or {}
            if n.get("testing"):
                line += "\n⏱️ speed test running…"
            elif sp.get("down") is not None:
                line += f"\n⬇️ {sp['down']:.0f} Mbit/s · ⬆️ {sp['up'] or 0:.0f} Mbit/s, <t:{int(sp['ts'])}:R>"
            if n.get("ip"):
                line += f"\npublic IP `{n['ip']}`"
            outs = [o for o in self._inet_outages(n["site"], int(time.time()) - 7 * 86400, int(time.time())) if o["kind"] == "down"]
            if outs:
                line += f"\n{len(outs)} outage{'s' if len(outs) != 1 else ''} in 7 days, last <t:{int(outs[0]['start'])}:R>"
            parts.append(line)
            if not n.get("testing") and (n["site"] in self.probes or (not n["site"] and self.inet_mon)):
                buttons.append((f"Speed test{' ' + n['label'] if len(L) > 1 else ''}"[:80], f"speedtest:{n['site']}"))
        return {"title": "🌐 Internet", "color": worst, "description": "\n\n".join(parts)[:4000],
                "url": self._open_url(L[0]["site"], "internet"), "buttons": (buttons + [("Refresh", "refresh:internet")])[:5]}

    def _alerts_card(self):
        rows = self.store.q("SELECT ts, level, title FROM events ORDER BY ts DESC LIMIT 12")
        if not rows:
            return "No alerts yet."
        return {"title": "🔔 Last alerts", "color": self.PLUM,
                "description": "\n".join(f"<t:{t}:R> {ti}" for t, lv, ti in rows)[:4000], "url": self._open_url()}

    def _mutes_card(self):
        now = time.time()
        m = {k: v for k, v in self.layout["mute"].items() if v > now}
        if not m:
            return "Nothing is paused."
        return {"title": "🔕 Paused", "color": self.PLUM,
                "description": "\n".join(f"• {'everything' if k == '*' else self._item_name(k)} until <t:{v}:t> ({human_dur(v - now)} left)"
                                         for k, v in m.items()),
                "buttons": [(f"Unmute {('everything' if k == '*' else self._item_name(k))[:30]}", f"unmute:{k}") for k in list(m)[:4]]
                           + [("Unmute all", "unmute:all")]}

    def discord_suggest(self, cmd, typed):
        """Choices for name fields while you type."""
        q, now = typed.strip().lower(), time.time()
        kinds = {"host": ("hosts",), "containers": ("hosts",), "service": ("services",)}.get(cmd, ("hosts", "services"))
        with self.lock:
            muted = {k for k, v in self.layout["mute"].items() if v > now}
            items = [("Everything", "*", "")] if cmd in ("mute", "unmute") else []
            for kind, label in (("hosts", "host"), ("services", "service")):
                if kind not in kinds:
                    continue
                for iid, m in self.items[kind].items():
                    if cmd == "containers" and not (self.host.get(iid) or {}).get("data", {}).get("containers"):
                        continue
                    loc = f" ({m['location']})" if self.probes and m.get("location") else ""
                    items.append((f"{m.get('name') or iid}{loc}", iid, label if len(kinds) > 1 else ""))
        if cmd == "unmute":
            items = [x for x in items if x[1] in muted] or items[:1]
        hits = [x for x in items if not q or q in x[0].lower() or q in x[1].lower()]
        hits.sort(key=lambda x: (not x[0].lower().startswith(q), x[1] != "*", x[2] != "host", x[0].lower()))
        return [{"name": ((f"{n} · {lab}" if lab else n) + (" · paused" if v in muted else ""))[:100], "value": v[:100]}
                for n, v, lab in hits[:25]]

    def _item_name(self, iid):
        for kind in KINDS:
            if iid in self.items[kind]:
                return self.items[kind][iid].get("name") or iid
        return iid

    def _status_text(self):
        down, off, warn = [], [], []
        for sid, m in self.items["services"].items():
            st = self.svc.get(sid) or {}
            if st.get("up") is False and not self.probe_stale(m.get("source")):
                down.append(f"🔴 {m['name']}: {st.get('err') or 'no response'} (for {human_dur(time.time() - (st.get('since') or time.time()))})")
        for hid, m in self.items["hosts"].items():
            st = self.host.get(hid) or {}
            if m.get("kind") != "none" and st.get("online") is False and not self.probe_stale(m.get("source")):
                off.append(f"🔴 {m['name']} is offline")
            d = st.get("data") or {}
            if st.get("online"):
                for dk in d.get("disks") or []:
                    if isinstance(dk, dict) and not dk.get("alloc") and (_num(dk.get("pct")) or 0) >= (m.get("disk_warn") or 90):
                        warn.append(f"🟠 {m['name']}: {dk.get('mount')} is {dk['pct']:.0f}% full")
                for it in d.get("health") or []:
                    if isinstance(it, dict) and it.get("ok") is False:
                        warn.append(f"🟠 {m['name']}: {it.get('name')}")
                u = d.get("updates") if isinstance(d.get("updates"), dict) else {}
                if u.get("reboot"):
                    warn.append(f"🟠 {m['name']} needs a reboot")
                for g, _ in stale_backups(d, time.time()):
                    warn.append(f"🟠 {m['name']}: no recent backup of {g.get('name') or g.get('id')}")
        for n, p in self.probes.items():
            if self.probe_stale(n):
                off.append(f"🔴 {p['label']} stopped reporting")
        ns = sum(1 for sid in self.items["services"] if (self.svc.get(sid) or {}).get("up"))
        nh = sum(1 for hid in self.items["hosts"] if (self.host.get(hid) or {}).get("online"))
        if not down and not off and not warn:
            head = f"✅ All good: {ns} service{'s' if ns != 1 else ''} up, {nh} host{'s' if nh != 1 else ''} online."
        else:
            nsa, nha = len(self.items["services"]), len(self.items["hosts"])
            head = (f"**{len(down)} down, {len(off)} offline, {len(warn)} to look at** "
                    f"({nsa} service{'s' if nsa != 1 else ''}, {nha} host{'s' if nha != 1 else ''})")
        lines = [head] + off + down + warn[:10]
        if len(warn) > 10:
            lines.append(f"…and {len(warn) - 10} more")
        if self.layout["mute"].get("*", 0) > time.time():
            lines.append(f"🔕 All alerts are paused for {human_dur(self.layout['mute']['*'] - time.time())} more.")
        return "\n".join(lines)

    def _updates_text(self):
        rows = self.outdated()
        v = self.versions()["latest"]
        if not rows:
            return f"✅ Everything runs the newest version ({v})."
        return f"**{len(rows)} to update** (newest is {v})\n" + "\n".join(
            f"• {r['name']} ({r['version'] or 'older'}): `{r['cmd']}`" for r in rows)

    def outdated(self):
        """Machines behind the newest version, with the command that updates each."""
        v = self.versions()
        latest, latest_agent = ver_key(v["latest"]), ver_key(v["latest_agent"])
        rows = []
        if ver_key(VERSION) < latest:
            rows.append({"name": "This server" + (" (VPS)" if self.probes else ""), "version": VERSION,
                         "cmd": "cd ~/homelab_status/vps && git pull && sudo docker compose up -d --build" if self.probes else
                                "cd /opt/homelab_status/dashboard && git pull && docker compose up -d --build"})
        for n, p in self.probes.items():
            if ver_key(p.get("app_version")) < latest:
                rows.append({"name": f"Probe {p['label']}", "version": p.get("app_version") or "",
                             "cmd": "cd /opt/homelab_status/dashboard && git pull && docker compose up -d --build"})
        for hid, m in self.items["hosts"].items():
            st = self.host.get(hid) or {}
            d = st.get("data") or {}
            if m.get("kind") != "agent" or not st.get("online"):
                continue
            if ver_key(d.get("agent_version")) < latest_agent:
                prof = d.get("profile") or "vm"
                sudo = "" if prof == "proxmox" else "sudo "
                nas = str(d.get("install") or "")
                if re.fullmatch(r"/mnt/[\w./ -]+", nas):
                    rows.append({"name": m["name"], "version": str(d.get("agent_version") or ""),
                                 "cmd": f"cd '{nas}' && sudo git pull && sudo sh agent/install.sh truenas"})
                    continue
                rows.append({"name": m["name"], "version": str(d.get("agent_version") or ""),
                             "cmd": f"cd /opt/homelab_status && {sudo}git pull && {sudo}sh agent/install.sh {prof}"})
        return rows

    def versions(self):
        """What runs where, and the newest version, so the page can say what to update."""
        probes = {n: {"label": p["label"], "version": p.get("app_version") or ""} for n, p in self.probes.items()}
        latest = max([VERSION, self.latest] + [p["version"] for p in probes.values()], key=ver_key)
        agents = [self.latest_agent] + [str((st.get("data") or {}).get("agent_version") or "") for st in self.host.values()]
        return {"latest": latest, "latest_agent": max(agents, key=ver_key), "server": VERSION,
                "server_has_probes": bool(self.probes), "probes": probes}

    def versions_state(self):
        return {**self.versions(), "outdated": self.outdated()}

    def _annotate_ptero(self, out_h):
        """Wings names each container after its server's UUID: show the server's name instead."""
        by_uuid = {}
        for src, d in self.ptero.items():
            for x in (d or {}).get("servers") or []:
                if x.get("uuid"):
                    by_uuid[x["uuid"]] = (x, (d or {}).get("panel") or "")
        if not by_uuid:
            return
        for h in out_h:
            cons = h["data"].get("containers")
            if not cons:
                continue
            new = []
            for c in cons:
                hit = by_uuid.get(str(c.get("name")))
                if hit and isinstance(c, dict):
                    x, panel = hit
                    c = {**c, "label": x["name"], "project": "Pterodactyl",
                         "ptero": {"id": x["id"], "url": f"{panel}/server/{x['id']}" if panel else "", "ip": x.get("ip"),
                                   "port": x.get("port"), "state": x.get("state"), "limits": x.get("limits")}}
                new.append(c)
            h["data"] = {**h["data"], "containers": new}

    def _ptero_label(self, name):
        for d in self.ptero.values():
            for x in (d or {}).get("servers") or []:
                if x.get("uuid") == name:
                    return f"game server {x['name']}"
        return f"container {name}"

    def ptero_state(self):
        out = []
        for src, d in self.ptero.items():
            if d:
                out.append({"source": src, **d})
        return out

    @staticmethod
    def _target_addr(s):
        """(host, port) a service is checked on, or (host, None)."""
        t = s.get("target") or ""
        if s.get("check") == "http":
            try:
                u = urllib.parse.urlsplit(t)
                return u.hostname or "", u.port or (443 if u.scheme == "https" else 80)
            except ValueError:
                return "", None
        host, _, port = t.rpartition(":")
        if port.isdigit():
            return host.strip("[]"), int(port)
        return t, None

    def _link_containers(self, out_s, out_h):
        """Attach the Docker containers behind each service: the ones picked in the
        editor, or else the one that publishes the service's port on its host."""
        by_id = {h["id"]: h for h in out_h}
        by_addr = {}
        for h in out_h:
            meta = self.items["hosts"].get(h["id"]) or {}
            if meta.get("addr"):
                by_addr.setdefault((h["location"], meta["addr"]), h)
        for x in out_s:
            meta = self.items["services"].get(x["id"]) or {}
            addr, port = self._target_addr(meta) if meta.get("check") != "docker" else ("", None)
            h = by_id.get(x.get("host") or "") or by_addr.get((x["location"], addr))
            if not h:
                continue
            cons = [c for c in (h["data"].get("containers") or []) if isinstance(c, dict)]
            want = container_list(meta)
            found, missing = expand_containers(want, cons)
            auto = False
            if not want and port:
                hits = [c for c in cons if port in (c.get("ports") or [])]
                found, auto = (hits[:1], True) if len(hits) == 1 else ([], False)
            out = [{"name": c.get("name"), "state": c.get("state"), "status": c.get("status"),
                    "health": c.get("health") or "", "cpu_pct": c.get("cpu_pct"), "mem": c.get("mem"),
                    "restarts": c.get("restarts"), "image": c.get("image"), "project": c.get("project") or "",
                    "label": c.get("label") or "", "update": bool(c.get("update")), "ptero": c.get("ptero"),
                    "host": h["id"], "host_name": h["name"], "auto": auto} for c in found]
            out += [{"name": m, "state": "missing", "host": h["id"], "host_name": h["name"], "auto": False} for m in missing]
            if out:
                x["containers"] = out
                x["container"] = out[0]
                if not x.get("host_name"):
                    x["host_name"] = h["name"]
                if not x.get("host"):
                    x["host_ref"] = h["id"]
            x["picked"] = want

    def public_state(self):
        """The read-only status page: only what you chose to share, and nothing that
        gives away addresses or error details."""
        st = self.state()
        pub = set(self.layout["public"])
        order = {i: n for n, i in enumerate(self.layout["services"] + self.layout["hosts"])}
        items = []
        for s in st["services"]:
            if s["id"] in pub:
                up = None if s["stale"] else s["up"]
                if up and s.get("public") and s["public"]["up"] is False:
                    up = False
                info = s.get("info") or {}
                items.append({"key": s["id"], "kind": "service", "name": s["name"], "group": s["group"], "up": up,
                              "uptime": s["uptime"], "hours": [{"t": h["t"], "up": h["up"]} for h in s["hours"]],
                              "since": s["since"] if up is not None else None,
                              "players": info.get("players"), "max": info.get("max")})
        for h in st["hosts"]:
            if h["id"] in pub and h["kind"] != "none":
                items.append({"key": h["id"], "kind": "host", "name": h["name"], "group": "Servers",
                              "up": None if h["stale"] else h["online"], "since": h["since"]})
        items.sort(key=lambda x: order.get(x["key"], 1e9))
        for x in items:
            del x["key"]
        return {"title": self.cfg["general"].get("status_title") or st["title"] + " status", "now": st["now"],
                "interval": st["interval"], "groups": list(self.layout["groups"]), "items": items}

    def _mute_until(self, ident):
        v = self.layout["mute"].get(ident, 0)
        return v if v > time.time() else None

    def history(self, kind, ident, rng):
        span, b = RANGES.get(rng, RANGES["24h"])
        since = int(time.time()) - span
        if kind == "service":
            rows = self.store.q("SELECT (ts/?)*? t, AVG(up), AVG(ms), MAX(ms), AVG(players), MAX(players) FROM checks "
                                "WHERE sid=? AND ts>=? GROUP BY t ORDER BY t", (b, b, ident, since))
            cols = ["up", "ms", "ms_max", "players", "players_max"]
        elif kind == "host":
            rows = self.store.q("SELECT (ts/?)*? t, AVG(cpu), AVG(mem), AVG(disk), AVG(temp), AVG(watts), AVG(online), AVG(ping), "
                                "AVG(rx), AVG(tx), AVG(rd), AVG(wr), AVG(load), AVG(iowait), AVG(swap), MAX(cpu) "
                                "FROM metrics WHERE hid=? AND ts>=? GROUP BY t ORDER BY t", (b, b, ident, since))
            cols = ["cpu", "mem", "disk", "temp", "watts", "online", "ping", "rx", "tx", "rd", "wr", "load", "iowait", "swap", "cpu_max"]
        elif kind == "guest":
            hid, _, gid = ident.rpartition("|")
            if not gid.isdigit():
                return None
            rows = self.store.q("SELECT (ts/?)*? t, AVG(cpu), AVG(mem), AVG(netin), AVG(netout) FROM guests "
                                "WHERE hid=? AND gid=? AND ts>=? GROUP BY t ORDER BY t", (b, b, hid, int(gid), since))
            cols = ["cpu", "mem", "netin", "netout"]
        elif kind == "solar":
            rows = self.store.q("SELECT (ts/?)*? t, AVG(pv), AVG(load), AVG(CASE WHEN grid>0 THEN grid ELSE 0 END), "
                                "AVG(CASE WHEN grid<0 THEN -grid ELSE 0 END), MAX(pv) FROM solar "
                                "WHERE site=? AND ts>=? GROUP BY t ORDER BY t", (b, b, ident, since))
            cols = ["pv", "load", "buy", "sell", "pv_max"]
        elif kind == "inet":
            rows = self.store.q("SELECT (ts/?)*? t, AVG(ms), MAX(ms), AVG(loss), MAX(loss), AVG(jitter) FROM inet "
                                "WHERE site=? AND ts>=? GROUP BY t ORDER BY t", (b, b, ident, since))
            cols = ["ms", "ms_max", "loss", "loss_max", "jitter"]
        elif kind == "ups":
            rows = self.store.q("SELECT (ts/?)*? t, AVG(load), AVG(watts), AVG(charge), AVG(onbatt) "
                                "FROM ups WHERE uid=? AND ts>=? GROUP BY t ORDER BY t", (b, b, ident, since))
            cols = ["load", "watts", "charge", "onbatt"]
        else:
            return None
        out = {"range": rng, "bucket": b, "from": since, "t": [r[0] for r in rows]}
        for i, c in enumerate(cols, 1):
            out[c] = [None if r[i] is None else round(r[i], 3 if c in ("up", "online", "onbatt") else 2 if c == "load" else 1) for r in rows]
        return out

    def detail(self, kind, ident, rng):
        """Everything the detail page shows besides the charts: uptime per range,
        response time statistics, uptime per day, outages, disk growth and alerts."""
        span = RANGES.get(rng, RANGES["24h"])[0]
        now = int(time.time())
        out = {"kind": kind, "id": ident, "range": rng}
        if kind == "service":
            if ident not in self.items["services"]:
                return None
            for k, (sp, _) in RANGES.items():
                r = self.store.q("SELECT AVG(up), COUNT(*) FROM checks WHERE sid=? AND ts>=?", (ident, now - sp))[0]
                out.setdefault("uptime", {})[k] = None if r[0] is None else round(100 * r[0], 3)
            ms = sorted(r[0] for r in self.store.q("SELECT ms FROM checks WHERE sid=? AND ts>=? AND up=1 AND ms IS NOT NULL",
                                                   (ident, now - span)))
            if ms:
                pick = lambda p: round(ms[min(len(ms) - 1, int(p * len(ms)))], 1)  # noqa: E731
                out["ms"] = {"avg": round(sum(ms) / len(ms), 1), "min": round(ms[0], 1), "p50": pick(0.5), "p95": pick(0.95),
                             "p99": pick(0.99), "max": round(ms[-1], 1), "n": len(ms)}
            rows = self.store.q("SELECT ts, up FROM checks WHERE sid=? AND ts>=? ORDER BY ts", (ident, now - 30 * 86400))
            out["checks"] = len(rows)
            out["daily"] = self._daily(rows, now)
            out["incidents"] = self._incidents(rows, now)
            p = self.store.q("SELECT MAX(players), AVG(players) FROM checks WHERE sid=? AND ts>=? AND players IS NOT NULL",
                             (ident, now - span))[0]
            if p[0] is not None:
                out["players"] = {"peak": int(p[0]), "avg": round(p[1], 1)}
        elif kind == "host":
            if ident not in self.items["hosts"]:
                return None
            for k, (sp, _) in RANGES.items():
                r = self.store.q("SELECT AVG(online) FROM metrics WHERE hid=? AND ts>=?", (ident, now - sp))[0]
                out.setdefault("uptime", {})[k] = None if r[0] is None else round(100 * r[0], 3)
            rows = self.store.q("SELECT ts, online FROM metrics WHERE hid=? AND ts>=? ORDER BY ts", (ident, now - 30 * 86400))
            out["daily"] = self._daily(rows, now)
            out["incidents"] = self._incidents(rows, now)
            out["disks"] = self._disk_growth(ident, now)
            r = self.store.q("SELECT AVG(cpu), MAX(cpu), AVG(mem), MAX(mem), MAX(temp), AVG(watts), MAX(rx), MAX(tx) "
                             "FROM metrics WHERE hid=? AND ts>=? AND online=1", (ident, now - span))[0]
            keys = ("cpu_avg", "cpu_max", "mem_avg", "mem_max", "temp_max", "watts_avg", "rx_max", "tx_max")
            out["summary"] = {k: (None if v is None else round(v, 1)) for k, v in zip(keys, r)}
            if out["summary"]["watts_avg"] is not None:
                out["summary"]["kwh_month"] = round(out["summary"]["watts_avg"] * 24 * 30 / 1000, 1)
        elif kind == "solar":
            if ident not in self.solar:
                return None
            out["daily"] = self._solar_daily(ident, now)
            out["range_energy"] = self._solar_energy(ident, now - span)
            ds = self._day_start(now)
            out["week"] = self._solar_energy(ident, ds - 6 * 86400)
            out["month"] = self._solar_energy(ident, ds - 29 * 86400)
            ident = "solar:" + ident
        elif kind == "inet":
            if ident not in self.inet:
                return None
            for k, (sp, _) in RANGES.items():
                r = self.store.q("SELECT COUNT(*), SUM(loss>=100) FROM inet WHERE site=? AND ts>=?", (ident, now - sp))[0]
                out.setdefault("uptime", {})[k] = round(100 * (1 - (r[1] or 0) / r[0]), 3) if r[0] else None
            rows = self.store.q("SELECT ts, CASE WHEN loss>=100 THEN 0 ELSE 1 END FROM inet WHERE site=? AND ts>=? ORDER BY ts",
                                (ident, now - 30 * 86400))
            out["daily"] = self._daily(rows, now)
            out["outages"] = self._inet_outages(ident, now - 30 * 86400, now)
            ms = sorted(r[0] for r in self.store.q("SELECT ms FROM inet WHERE site=? AND ts>=? AND ms IS NOT NULL", (ident, now - span)))
            if ms:
                pick = lambda p: round(ms[min(len(ms) - 1, int(p * len(ms)))], 1)  # noqa: E731
                out["ms"] = {"avg": round(sum(ms) / len(ms), 1), "min": round(ms[0], 1), "p50": pick(0.5), "p95": pick(0.95),
                             "max": round(ms[-1], 1), "n": len(ms)}
            out["speeds"] = [dict(zip(("ts", "down", "up", "ms", "error"), r)) for r in self.store.q(
                "SELECT ts, down, up, ms, err FROM speed WHERE site=? ORDER BY ts DESC LIMIT 60", (ident,))]
            ident = "inet:" + ident
        else:
            return None
        ev = self.store.q("SELECT ts, level, title, body FROM events WHERE (ref=? OR ref LIKE ?) AND ts>=? ORDER BY ts DESC LIMIT 30",
                          (ident, "public:" + ident, now - 30 * 86400))
        out["events"] = [{"ts": a, "level": b, "title": c, "body": d} for a, b, c, d in ev]
        return out

    def _daily(self, rows, now):
        """Uptime per local day for the last 30 days, oldest first."""
        tz = self._tz()
        today = datetime.datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
        days = [today - datetime.timedelta(days=i) for i in range(29, -1, -1)]
        starts = [int(d.timestamp()) for d in days]
        acc = [[0, 0] for _ in days]
        j = 0
        for ts, up in rows:
            while j + 1 < len(starts) and ts >= starts[j + 1]:
                j += 1
            if ts >= starts[0]:
                acc[j][0] += 1
                acc[j][1] += 1 if up else 0
        return [{"t": st, "up": (round(u / n, 4) if n else None), "n": n} for st, (n, u) in zip(starts, acc)]

    def _incidents(self, rows, now):
        """Outages: two or more failed checks in a row (one is treated as a blip)."""
        out, start, fails = [], None, 0
        for ts, up in rows:
            if up:
                if fails >= self.thr and start is not None:
                    out.append({"start": start, "end": ts, "dur": ts - start, "checks": fails})
                start, fails = None, 0
            else:
                if fails == 0:
                    start = ts
                fails += 1
        if fails >= self.thr and start is not None:
            out.append({"start": start, "end": None, "dur": now - start, "checks": fails})
        return out[::-1][:25]

    def _disk_growth(self, hid, now):
        """Per mount: size now, change per day over the last 7 days, and when it fills up at that pace."""
        rows = self.store.q("SELECT ts, mount, used, total FROM diskuse WHERE hid=? AND ts>=? ORDER BY ts",
                            (hid, now - 7 * 86400))
        by = {}
        for ts, m, u, t in rows:
            by.setdefault(m, []).append((ts, u or 0, t or 0))
        out = {}
        for m, pts in by.items():
            if len(pts) < 3 or pts[-1][0] - pts[0][0] < 6 * 3600:
                out[m] = {"per_day": None, "full_days": None, "since": pts[0][0]}
                continue
            n = len(pts)
            mx = sum(p[0] for p in pts) / n
            my = sum(p[1] for p in pts) / n
            sxx = sum((p[0] - mx) ** 2 for p in pts)
            slope = sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx if sxx else 0  # bytes per second
            per_day = slope * 86400
            free = pts[-1][2] - pts[-1][1]
            out[m] = {"per_day": round(per_day), "since": pts[0][0],
                      "full_days": round(free / per_day, 1) if per_day > 1e6 and free > 0 else None}
        return out


def _clean_info(d):
    """Extra facts a check reports (players, certificate), checked like everything from a probe."""
    if not isinstance(d, dict):
        return {}
    out = {}
    for k in ("players", "max", "cert_days"):
        if _num(d.get(k)) is not None:
            out[k] = _num(d[k])
    for k, n in (("version", 40), ("motd", 120)):
        if isinstance(d.get(k), str):
            out[k] = d[k][:n]
    if isinstance(d.get("containers"), list):
        out["containers"] = [{"name": str(c.get("name"))[:60], "state": str(c.get("state") or "")[:20],
                              "health": str(c.get("health") or "")[:20], "cpu": _num(c.get("cpu")),
                              "mem": _num(c.get("mem")), "restarts": _num(c.get("restarts"))}
                             for c in d["containers"][:20] if isinstance(c, dict)]
    return out


def _num(v):
    """A finite float, or None. Used on everything that comes from a probe or agent."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


# --------------------------------------------------------------------------
# Web server
# --------------------------------------------------------------------------

def make_handler(mon, cfg):
    pw = cfg["general"].get("password", "")
    web_dir = os.path.join(HERE, "web")
    cache = {"t": 0, "body": b""}
    lock = threading.Lock()
    plan_file = os.path.join(cfg["general"]["data_dir"], "plan.json")
    plan_lock = threading.Lock()

    # Logging in sets a signed cookie, so the page works as an installed phone app
    # (which can't show the browser's password box). The key changes with the
    # password, so changing the password logs every device out.
    key_file = os.path.join(cfg["general"]["data_dir"], "session.key")
    secret = b""
    if pw:
        try:
            with open(key_file, "rb") as f:
                secret = f.read()
        except OSError:
            pass
        if len(secret) < 32:
            secret = os.urandom(32)
            fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(secret)
    sess_key = hmac.new(secret, pw.encode(), hashlib.sha256).digest()
    login_fails = {}   # address -> times of recent wrong passwords (per address, so strangers can't lock you out)
    login_lock = threading.Lock()
    STATIC = {"/sw.js": ("sw.js", "text/javascript; charset=utf-8"), "/offline.html": ("offline.html", "text/html; charset=utf-8"),
              "/icons/icon-192.png": ("icons/icon-192.png", "image/png"), "/icons/icon-512.png": ("icons/icon-512.png", "image/png"),
              "/icons/icon-maskable-512.png": ("icons/icon-maskable-512.png", "image/png"),
              "/icons/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
              "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png")}

    def make_session(days):
        exp = int(time.time() + days * 86400)
        return f"{exp}.{hmac.new(sess_key, str(exp).encode(), hashlib.sha256).hexdigest()}"

    def session_ok(v):
        exp, _, sig = (v or "").partition(".")
        if not exp.isdigit() or int(exp) < time.time():
            return False
        return hmac.compare_digest(sig, hmac.new(sess_key, exp.encode(), hashlib.sha256).hexdigest())

    def safe_next(n):
        n = str(n or "")
        return n if n.startswith("/") and not n.startswith("//") and "\\" not in n and len(n) < 300 else "./"

    def manifest():
        t = cfg["general"]["title"]
        return json.dumps({
            "name": f"{t} status", "short_name": t[:12], "start_url": "./", "scope": "./", "display": "standalone",
            "background_color": "#1a0f1f", "theme_color": "#1a0f1f", "description": "Live status of your homelab",
            "icons": [{"src": "icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
                      {"src": "icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}]}).encode()

    class H(BaseHTTPRequestHandler):
        server_version = UA

        def _send(self, code, body, ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _cookie(self):
            # read it by hand: Python's cookie parser drops every cookie after one it doesn't like,
            # and other apps on the same domain (a panel, analytics) can set such cookies
            for h in self.headers.get_all("Cookie") or []:
                for part in h.split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == "hd_session" and v:
                        return v.strip().strip('"')
            return ""

        def _login_page(self, code=200, nxt="./", err=""):
            with open(os.path.join(web_dir, "login.html"), encoding="utf-8") as f:
                page = f.read()
            esc = lambda x: str(x).replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")  # noqa: E731
            page = page.replace("{{TITLE}}", esc(cfg["general"]["title"])).replace("{{NEXT}}", esc(nxt)).replace("{{ERROR}}", esc(err))
            self._send(code, page.encode(), "text/html; charset=utf-8")

        def _login(self):
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if not 0 < n <= 4096:
                return self._send(413, b"Too large", "text/plain")
            form = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
            nxt = safe_next(form.get("next", [""])[0])
            if not pw:
                return self._send(303, b"", "text/plain", {"Location": nxt})
            now = time.time()
            who = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            with login_lock:
                for k in [k for k, v in login_fails.items() if not v or now - v[-1] > 600]:
                    login_fails.pop(k, None)
                recent = [t for t in login_fails.get(who, []) if now - t < 600]
            if len(recent) >= 10:
                return self._login_page(429, nxt, "Too many wrong passwords. Wait a few minutes and try again.")
            given = form.get("password", [""])[0]
            if pw == pw.strip():
                given = given.strip()   # phone keyboards and autofill sometimes add a space
            if not hmac.compare_digest(given.encode(), pw.encode()):
                with login_lock:
                    login_fails.setdefault(who, []).append(now)
                time.sleep(1)
                log(f"wrong password on the login page from {self.headers.get('X-Forwarded-For') or self.client_address[0]}")
                return self._login_page(401, nxt, "That password isn't right.")
            remember = form.get("remember", [""])[0] == "1"
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "") == "https" else ""
            cookie = (f"hd_session={make_session(90 if remember else 1)}; Path=/; HttpOnly; SameSite=Lax{secure}"
                      + ("; Max-Age=7776000" if remember else ""))
            log(f"logged in on the login page from {who}")
            self._send(303, b"", "text/plain", {"Location": nxt, "Set-Cookie": cookie})

        def _authed(self, page=False):
            if not pw:
                return True
            if session_ok(self._cookie()):
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    _, _, given = base64.b64decode(h[6:]).decode().partition(":")
                    if hmac.compare_digest(given.encode(), pw.encode()):
                        return True
                except Exception:  # noqa: BLE001
                    pass
            if page:   # a person opening the page: show the login form
                path = urllib.parse.urlparse(self.path).path
                self._send(303, b"", "text/plain", {"Location": "login?next=" + urllib.parse.quote(path)})
            else:      # scripts can still use the password with HTTP basic auth
                self._send(401, b'{"error":"Log in first."}')
            return False

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path == "/healthz":   # open, so uptime checks work; says nothing about the lab
                return self._send(200, b"ok", "text/plain")
            if u.path in ("/favicon.ico", "/favicon.svg"):   # open, so the browser tab gets it before the login
                with open(os.path.join(web_dir, "favicon.svg"), "rb") as f:
                    return self._send(200, f.read(), "image/svg+xml")
            # the parts an installed app needs before you log in: icons, manifest, offline page
            if u.path in STATIC:
                name, ctype = STATIC[u.path]
                with open(os.path.join(web_dir, name), "rb") as f:
                    return self._send(200, f.read(), ctype)
            if u.path == "/manifest.webmanifest":
                return self._send(200, manifest(), "application/manifest+json")
            if u.path == "/login":
                nxt = safe_next(urllib.parse.parse_qs(u.query).get("next", ["/"])[0])
                if not pw or session_ok(self._cookie()):
                    return self._send(303, b"", "text/plain", {"Location": nxt})
                return self._login_page(200, nxt)
            if u.path == "/logout":
                return self._send(303, b"", "text/plain", {"Location": "login",
                                  "Set-Cookie": "hd_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"})
            # The public status page: open to anyone, shows only what you shared.
            if u.path in ("/status", "/status/"):
                with open(os.path.join(web_dir, "status.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/api/public":
                with lock:
                    if time.time() - cache.get("pt", 0) > 15:
                        cache["pbody"] = json.dumps(mon.public_state()).encode()
                        cache["pt"] = time.time()
                    body = cache["pbody"]
                return self._send(200, body)
            if not self._authed(page=u.path in ("/", "/index.html", "/planner", "/planner/")):
                return
            if u.path in ("/", "/index.html"):
                with open(os.path.join(web_dir, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/api/state":
                with lock:
                    if time.time() - cache["t"] > 5:
                        cache["body"] = json.dumps(mon.state()).encode()
                        cache["t"] = time.time()
                    body = cache["body"]
                return self._send(200, body)
            if u.path == "/api/history":
                qs = urllib.parse.parse_qs(u.query)
                res = mon.history(qs.get("type", [""])[0], qs.get("id", [""])[0], qs.get("range", ["24h"])[0])
                if res is None:
                    return self._send(400, b'{"error":"bad type"}')
                return self._send(200, json.dumps(res).encode())
            if u.path == "/api/detail":
                qs = urllib.parse.parse_qs(u.query)
                res = mon.detail(qs.get("type", [""])[0], qs.get("id", [""])[0], qs.get("range", ["24h"])[0])
                if res is None:
                    return self._send(404, b'{"error":"not found"}')
                return self._send(200, json.dumps(res).encode())
            if u.path in ("/planner", "/planner/"):
                with open(os.path.join(web_dir, "planner.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/api/plan":
                try:
                    with open(plan_file, "rb") as f:
                        return self._send(200, f.read())
                except FileNotFoundError:
                    return self._send(200, b'{"at":0,"plan":null}')
            if u.path == "/api/manage":
                info = mon.manage_info()
                if not info["enabled"]:
                    info.update(hosts=[], services=[])
                return self._send(200, json.dumps(info).encode())
            self._send(404, b"Not found", "text/plain")

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/login":
                return self._login()
            if path == "/api/manage":
                return self._manage()
            if path == "/api/plan":
                return self._save_plan()
            # Probes report here. They authenticate with their own token, not the page password.
            if path != "/api/push":
                return self._send(404, b"Not found", "text/plain")
            auth = self.headers.get("Authorization", "")
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if not 0 < n <= 16 << 20:
                return self._send(413, b'{"error":"body too large or missing"}')
            body = self.rfile.read(n)
            try:
                payload = json.loads(body)
                name = str(payload.get("probe", ""))
            except (ValueError, AttributeError):
                return self._send(400, b'{"error":"not json"}')
            p = mon.probes.get(name)
            given = auth[7:] if auth.startswith("Bearer ") else ""
            if not p or not hmac.compare_digest(given.encode(), p["token"].encode()):
                log(f"rejected a report from {self.client_address[0]} (unknown probe or wrong token)")
                return self._send(403, b'{"error":"unknown probe or wrong token"}')
            try:
                reply = mon.receive(name, payload)
            except (ValueError, TypeError, KeyError) as e:
                return self._send(400, json.dumps({"error": str(e)[:200]}).encode())
            cache["t"] = 0
            self._send(200, json.dumps(reply).encode())

        def _save_plan(self):
            """The planner saves here. Same rules as the editor: password, header, size."""
            if not self._authed():
                return
            if self.headers.get("X-Homelab-Edit") != "1" or "json" not in self.headers.get("Content-Type", ""):
                return self._send(403, b'{"error":"Saves must come from the planner page."}')
            if not mon.can_edit:
                return self._send(403, b'{"error":"Saving is off. Set a password in config.toml."}')
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if not 0 < n <= 8 << 20:
                return self._send(413, b'{"error":"The plan is too large."}')
            try:
                req = json.loads(self.rfile.read(n))
                plan = req["plan"]
                if not isinstance(plan, dict):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self._send(400, b'{"error":"Not a plan."}')
            with plan_lock:
                try:
                    with open(plan_file) as f:
                        cur = json.load(f).get("at", 0)
                except (OSError, ValueError, AttributeError):
                    cur = 0
                if cur and _num(req.get("base")) is not None and req["base"] < cur:
                    return self._send(409, b'{"error":"Changed elsewhere since you opened it."}')
                at = int(time.time() * 1000)
                tmp = plan_file + ".tmp"
                with open(tmp, "w") as f:
                    json.dump({"at": at, "plan": plan}, f)
                os.replace(tmp, plan_file)
            self._send(200, json.dumps({"ok": True, "at": at}).encode())

        def _manage(self):
            if not self._authed():
                return
            # A custom header can't be sent cross-site without permission, so another
            # site you visit can't make your browser edit the lab behind your back.
            if self.headers.get("X-Homelab-Edit") != "1" or "json" not in self.headers.get("Content-Type", ""):
                return self._send(403, b'{"error":"Edits must come from the dashboard page."}')
            if not mon.can_edit:
                return self._send(403, json.dumps({"error": "Editing is off. Set a password in config.toml, "
                                                   "or allow_edit = true under [general]."}).encode())
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if not 0 < n <= 64 << 10:
                return self._send(413, b'{"error":"Request too large."}')
            try:
                req = json.loads(self.rfile.read(n))
                if not isinstance(req, dict):
                    raise ValueError
            except ValueError:
                return self._send(400, b'{"error":"Not JSON."}')
            try:
                res = mon.manage(req)
            except ValueError as e:
                return self._send(400, json.dumps({"error": str(e)}).encode())
            except OSError as e:
                return self._send(500, json.dumps({"error": f"Couldn't save: {e}"}).encode())
            cache["t"] = cache["pt"] = 0
            self._send(200, json.dumps(res).encode())

        def log_message(self, *a):
            pass

    return H


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.environ.get("HOMELAB_DASH_CONFIG", os.path.join(HERE, "config.toml")))
    ap.add_argument("--once", action="store_true", help="run one round of checks, print the result and exit")
    ap.add_argument("--test-alert", action="store_true", help="send a test notification to every alert channel and exit")
    ap.add_argument("--discord-setup", action="store_true", help="log the Discord bot in once and DM you a test message")
    ap.add_argument("--test-push", action="store_true", help="probe mode: run one round and send it to the server")
    ap.add_argument("--send-report", action="store_true", help="send the weekly summary now (and print it)")
    args = ap.parse_args()

    cfg = load_config(args.config)
    os.makedirs(cfg["general"]["data_dir"], exist_ok=True)
    store = Store(os.path.join(cfg["general"]["data_dir"], "homelab.db"))
    mon = Monitor(cfg, store)

    if args.discord_setup:
        a = cfg["alerts"]
        if not (a.get("discord_bot_token") and a.get("discord_user_id")):
            raise SystemExit("Set discord_bot_token and discord_user_id under [alerts] first.")
        try:
            name = discord_gateway_identify(a["discord_bot_token"])
        except Exception as e:  # noqa: BLE001
            raise SystemExit(f"Could not log the bot in: {_short_err(e)}")
        print(f"Bot '{name}' logged in to Discord.")
        try:
            mon.alerter._discord("ok", "✅ Homelab dashboard connected", "Alerts will arrive here as direct messages.")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                j = json.loads(raw)
                code, msg = j.get("code"), j.get("message", "")
            except ValueError:
                code, msg = None, raw[:300].decode("utf-8", "replace")
            hint = {
                50007: "Discord won't let the bot DM you. Add the bot to a server you're in, and in that server's "
                       "Privacy Settings allow direct messages from server members.",
                50278: "You and the bot don't share a server. Invite the bot to a server you're in "
                       "(Developer Portal > OAuth2 > URL Generator > bot), then run this again.",
                10013: "No Discord user has that ID. Copy it again: Developer Mode on, right-click your name, Copy User ID.",
                50035: "discord_user_id isn't a valid ID. It should be a long number like 123456789012345678.",
                50001: "The bot is missing access.",
                40001: "Discord didn't accept the bot token for this request.",
            }.get(code, "")
            step = getattr(mon.alerter, "_discord_step", "")
            raise SystemExit(f"The bot couldn't DM you while {step or 'talking to Discord'} (HTTP {e.code}).\n"
                             f"Discord says: {msg or 'no reason given'}" + (f" (code {code})" if code else "") +
                             (f"\n{hint}" if hint else ""))
        print("Sent you a test DM. Discord alerts are ready.")
        return
    if args.send_report:
        mon.tick()
        title, body = mon.build_report()
        print(title + "\n\n" + body)
        if mon.alerter.channels():
            mon.alerter._send_all("info", title, body)
            print("\nSent to:", ", ".join(mon.alerter.channels()))
        return
    if args.test_alert:
        chans = mon.alerter.channels()
        if not chans:
            raise SystemExit("No alert channels are set in [alerts].")
        mon.alerter._send_all("ok", "✅ Homelab dashboard test", "If you can read this, alerts work.")
        print("Sent a test to:", ", ".join(chans))
        return
    if args.test_push:
        if mon.mode != "probe":
            raise SystemExit('--test-push is for mode = "probe".')
        mon.tick()
        if mon._push_ok:
            print(f"Sent one round to {cfg['probe']['server']}. It should show up on the page within a minute.")
            return
        raise SystemExit("Couldn't send it. See the message above.")
    if args.once:
        mon.alerter.quiet = True
        mon.mode = "server"  # print here instead of sending to a server
        mon.tick()
        st = mon.state()
        for s in st["services"]:
            mark = "UP  " if s["up"] else "DOWN"
            print(f"{mark} {s['name']:<28} {s['ms'] or '':>8} ms  {s['err']}")
        for h in st["hosts"]:
            d = h["data"]
            print(f"{'ON ' if h['online'] else 'OFF'}  {h['name']:<28} cpu {d.get('cpu_pct')}  mem {d.get('mem_pct')}  temp {d.get('temp_c')}  {h['err']}")
        for u in st["ups"]:
            print(f"UPS  {u['name']:<28} {u['data'] or u['err']}")
        return

    counts = f"{len(cfg['services'])} services, {len(cfg['hosts'])} hosts, {len(cfg['ups'])} UPS"
    if mon.mode == "probe":
        log(f"Homelab probe '{cfg['probe']['name']}' checking {counts} every {cfg['general']['interval']} s, "
            f"reporting to {cfg['probe']['server']}")
        try:
            mon.run()
        except KeyboardInterrupt:
            pass
        return
    if cfg["probes"] and not cfg["general"]["password"]:
        log("warning: probes are set up but [general] password is not. If this server is on the internet, "
            "anyone who finds it can see your lab. Set a password.")
    host, _, port = cfg["general"]["listen"].rpartition(":")
    srv = ThreadingHTTPServer((host or "0.0.0.0", int(port)), make_handler(mon, cfg))
    threading.Thread(target=mon.run, daemon=True).start()
    a = cfg["alerts"]
    if a.get("discord_bot_token") and a.get("discord_user_id") and a.get("discord_commands", True):
        threading.Thread(target=DiscordGateway(mon).run, daemon=True).start()
    log(f"Homelab dashboard on http://{cfg['general']['listen']}  ({counts}; "
        f"{len(cfg['probes'])} probe{'s' if len(cfg['probes']) != 1 else ''}; "
        f"alerts: {', '.join(mon.alerter.channels()) or 'none'})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
