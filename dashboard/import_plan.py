#!/usr/bin/env python3
"""Turn a Homelab planner export into a starting config.toml.

In the planner, open "Import / export", press "Copy JSON" (or "Download
.json"), save it as plan.json, then run:

    python3 import_plan.py plan.json > config.toml

For a home probe that reports to a dashboard on a VPS, add the VPS address:

    python3 import_plan.py plan.json --probe https://status.example.net > config.toml

That writes a probe config with a fresh token, and prints the matching
[[probes]] block for the VPS's config.toml at the top as a comment.

What it does
  * Every owned device that runs a service, or is a server, NAS, mini PC or
    single-board computer, becomes a [[hosts]] entry that reads the agent on
    port 9101. Switches, routers, access points and modems become ping-only
    hosts.
  * Every service becomes a [[services]] check: HTTPS for the usual TLS ports
    (443, 8006, 8443, 9443, 5001), a TCP port check for non-web ports such as
    22 or 53, plain HTTP otherwise, and a ping when no port is set.
  * A UPS becomes a commented-out [[ups]] block for NUT.
Planned and wishlist gear is left out, since it isn't running yet.
Review the result: it is a starting point, not gospel.
"""
import argparse
import json
import re
import secrets

HTTPS_PORTS = {"443", "8006", "8443", "9443", "5001", "10443"}
TCP_PORTS = {"21", "22", "25", "53", "110", "143", "389", "445", "587", "993", "1883", "2049",
             "3306", "3389", "5432", "5900", "6379", "8883", "27017", "51820"}
AGENT_TYPES = {"server", "nas", "minipc", "sbc"}
PING_TYPES = {"switch", "router", "ap", "modem"}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-") or "item"


def q(s):
    return json.dumps(str(s), ensure_ascii=False)


def agent_version(d):
    text = f"{d.get('name', '')} {d.get('notes', '')}".lower()
    if "proxmox" in text or "pve" in text.split():
        return "proxmox"
    if re.search(r"\b(vm|lxc|container|virtual)\b", text):
        return "vm"
    return "baremetal"


def main(path, probe_url=None):
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    plan = raw.get("plan", raw) if isinstance(raw, dict) else {}
    devices = [d for d in plan.get("devices", []) if isinstance(d, dict)]
    services = [s for s in plan.get("services", []) if isinstance(s, dict)]
    by_id = {d.get("id"): d for d in devices}
    owned = [d for d in devices if d.get("status", "owned") == "owned"]
    used_hosts = {s.get("host") for s in services}

    ids, host_ids = set(), {}
    def uid(name):
        base, i = slug(name), 2
        n = base
        while n in ids:
            n, i = f"{base}-{i}", i + 1
        ids.add(n)
        return n

    if probe_url:
        token = secrets.token_urlsafe(24)
        out = ["# Generated from the Homelab planner: config for the HOME PROBE. Review before use.",
               "#", "# Add this to the config.toml on your VPS, then restart it there:", "#",
               "#   [[probes]]", '#   name = "home"', '#   label = "Home"', f'#   token = "{token}"', "",
               "[general]", 'mode = "probe"', "interval = 60", "",
               "[probe]", f"server = {q(probe_url.rstrip('/'))}", 'name = "home"', f'token = "{token}"', ""]
    else:
        out = ["# Generated from the Homelab planner. Review before use.", "",
               "[general]", 'title = "Homelab"', 'listen = "0.0.0.0:8088"', "interval = 60", "retention_days = 35",
               '# password = "change-me"   # turns on a browser login (any username)', "",
               "[alerts]", "fail_threshold = 2", "disk_warn = 90", "temp_warn = 80",
               '# dashboard_url = "http://10.0.10.30:8088"   # link added to notifications',
               '# ntfy_url = "https://ntfy.sh/pick-a-long-random-topic"',
               '# discord_bot_token = ""   # and discord_user_id = "", see README "Discord DMs"', ""]

    for d in owned:
        t = d.get("type", "other")
        ip = (d.get("ip") or "").strip()
        if t in AGENT_TYPES or (d.get("id") in used_hosts and t not in PING_TYPES):
            hid = uid(d.get("name", "host"))
            host_ids[d.get("id")] = hid
            out += ["[[hosts]]", f"id = {q(hid)}", f"name = {q(d.get('name', hid))}"]
            out.append(f"# on that machine: sudo sh install.sh {agent_version(d)}")
            if ip:
                out.append(f'agent = "http://{ip}:9101"')
            else:
                out.append('# agent = "http://<ip>:9101"   # no IP in the planner yet')
            out.append('# power = { type = "shelly", url = "http://<plug-ip>" }')
            out.append("")
        elif t in PING_TYPES and ip:
            hid = uid(d.get("name", "device"))
            host_ids[d.get("id")] = hid
            out += ["[[hosts]]", f"id = {q(hid)}", f"name = {q(d.get('name', hid))}", f"ping = {q(ip)}", ""]

    skipped = []
    for s in services:
        h = by_id.get(s.get("host"))
        if not h or h.get("status", "owned") != "owned":
            skipped.append(s.get("name", "?"))
            continue
        ip = (h.get("ip") or "").strip()
        if not ip:
            skipped.append(s.get("name", "?"))
            continue
        port = str(s.get("port") or "").strip()
        out += ["[[services]]", f"name = {q(s.get('name', 'Service'))}"]
        if h.get("id") in host_ids:
            out.append(f"host = {q(host_ids[h['id']])}")
        if not port:
            out += ['check = "ping"', f"address = {q(ip)}"]
        elif port in TCP_PORTS:
            out += ['check = "tcp"', f"address = {q(ip)}", f"port = {int(port) if port.isdigit() else q(port)}"]
        else:
            scheme = "https" if port in HTTPS_PORTS else "http"
            default = (scheme == "https" and port == "443") or (scheme == "http" and port == "80")
            out.append(f'url = "{scheme}://{ip}{"" if default else ":" + port}"')
        if s.get("notes"):
            out.append(f"# {str(s['notes']).splitlines()[0]}")
        out.append("")

    for d in owned:
        if d.get("type") == "ups":
            out += ["# A UPS was in the plan. If NUT runs somewhere, point to it:", "# [[ups]]",
                    f"# name = {q(d.get('name', 'UPS'))}", '# nut = "<nut-server-ip>:3493"', '# ups = "ups"',
                    f"# nominal_watts = {int(d.get('cap') or 0) or 900}", ""]

    if skipped:
        out.append("# Skipped (host not owned yet or has no IP): " + ", ".join(skipped))
    print("\n".join(out).rstrip() + "\n")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("plan", help="the planner's exported JSON")
    ap.add_argument("--probe", metavar="SERVER_URL", help="make a home-probe config that reports to this dashboard")
    args = ap.parse_args()
    main(args.plan, args.probe)
