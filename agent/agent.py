#!/usr/bin/env python3
"""Homelab dashboard host agent.

A tiny, dependency-free metrics agent for Linux hosts. It serves one JSON
document at http://<host>:9101/metrics.json. The collector polls it once a
minute.

It has three versions, picked with --profile (or AGENT_PROFILE), or detected
automatically:

  vm         virtual machines and LXC containers: CPU, memory, disks, load,
             uptime. No temperatures or disk health (a VM has no real sensors).
  baremetal  physical machines: everything above, plus CPU and drive
             temperatures, SMART health per drive, ZFS pool and mdadm RAID
             health. SMART needs smartmontools and root.
  proxmox    a Proxmox VE node: everything in baremetal, plus every VM and
             container on the node (running or stopped, CPU, memory), Proxmox
             storage usage (LVM-thin, Ceph, PBS, NFS...) and cluster quorum.
             Needs root, for pvesh.

Run it directly (python3 agent.py --profile vm), with install.sh, or in
Docker with the host's root mounted read-only at /host and HOST_ROOT=/host.

Environment variables
  AGENT_PROFILE  vm, baremetal, proxmox or auto (default auto)
  AGENT_LISTEN   address:port to listen on (default 0.0.0.0:9101)
  AGENT_TOKEN    if set, requests must send "Authorization: Bearer <token>"
  AGENT_MOUNTS   comma-separated mount points to report (default: all real
                 filesystems except tiny boot partitions)
  HOST_ROOT      prefix for /proc, /sys and mount points when the agent runs
                 in a container (default: empty)
"""
import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.environ.get("HOST_ROOT", "").rstrip("/")
# Network filesystems are left out on purpose: a dead NFS server would hang statvfs.
REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs",
           "vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "bcachefs"}
PROFILES = ("vm", "baremetal", "proxmox")
SKIP_MOUNT_PREFIXES = ("/boot", "/snap", "/var/lib/docker", "/var/lib/containers", "/run", "/proc", "/sys")


def _p(path):
    return ROOT + path


def _read(path, default=""):
    try:
        with open(_p(path)) as f:
            return f.read()
    except OSError:
        return default


class CpuSampler(threading.Thread):
    """Samples /proc/stat every few seconds so a request gets a current CPU %."""

    def __init__(self, every=5):
        super().__init__(daemon=True)
        self.every = every
        self.pct = None
        self._last = self._snap()

    def _snap(self):
        line = _read("/proc/stat").split("\n", 1)[0].split()
        if not line or line[0] != "cpu":
            return None
        vals = [int(x) for x in line[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
        return sum(vals[:8]), idle

    def run(self):
        while True:
            time.sleep(self.every)
            cur = self._snap()
            if cur and self._last:
                dt = cur[0] - self._last[0]
                di = cur[1] - self._last[1]
                if dt > 0:
                    self.pct = round(max(0.0, min(100.0, 100.0 * (dt - di) / dt)), 1)
            self._last = cur


def memory():
    info = {}
    for line in _read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        parts = v.split()
        if parts:
            info[k] = int(parts[0]) * 1024
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = max(0, total - avail)
    swap_total = info.get("SwapTotal", 0)
    swap_used = max(0, swap_total - info.get("SwapFree", 0))
    return {
        "mem_total": total,
        "mem_used": used,
        "mem_pct": round(100.0 * used / total, 1) if total else None,
        "swap_pct": round(100.0 * swap_used / swap_total, 1) if swap_total else None,
    }


def disks():
    wanted = [m.strip() for m in os.environ.get("AGENT_MOUNTS", "").split(",") if m.strip()]
    seen_dev, out = set(), []
    # In a container, /proc/mounts shows the container's own mounts; PID 1 of
    # the host's procfs shows the host's.
    for line in _read("/proc/1/mounts" if ROOT else "/proc/mounts").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        dev, mnt, fs = parts[0], parts[1].replace("\\040", " "), parts[2]
        if wanted:
            if mnt not in wanted:
                continue
        else:
            if fs not in REAL_FS or mnt.startswith(SKIP_MOUNT_PREFIXES):
                continue
            # one entry per ZFS pool / block device
            key = dev.split("/")[0] if fs == "zfs" else dev
            if key in seen_dev:
                continue
            seen_dev.add(key)
        try:
            st = os.statvfs(_p(mnt) if ROOT else mnt)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        if total < 1 << 30 and not wanted:  # skip partitions under 1 GiB
            continue
        free = st.f_bavail * st.f_frsize
        used = total - st.f_bfree * st.f_frsize
        size_for_pct = used + free
        out.append({
            "mount": mnt,
            "total": total,
            "used": used,
            "pct": round(100.0 * used / size_for_pct, 1) if size_for_pct else None,
        })
    out.sort(key=lambda d: d["mount"])
    return out


def temperature():
    """Highest CPU-ish temperature in °C, preferring hwmon CPU drivers."""
    preferred = {"coretemp", "k10temp", "zenpower", "cpu_thermal", "soc_thermal", "acpitz"}
    best_pref, best_any = None, None
    hw = _p("/sys/class/hwmon")
    try:
        names = os.listdir(hw)
    except OSError:
        names = []
    for h in names:
        name = _read(f"/sys/class/hwmon/{h}/name").strip()
        try:
            files = os.listdir(f"{hw}/{h}")
        except OSError:
            continue
        for fn in files:
            if fn.startswith("temp") and fn.endswith("_input"):
                try:
                    t = int(_read(f"/sys/class/hwmon/{h}/{fn}", "0")) / 1000.0
                except ValueError:
                    continue
                if not 0 < t < 150:
                    continue
                if name in preferred:
                    best_pref = t if best_pref is None else max(best_pref, t)
                elif name not in {"nvme", "drivetemp"}:
                    best_any = t if best_any is None else max(best_any, t)
    if best_pref is None and best_any is None:
        tz = _p("/sys/class/thermal")
        try:
            zones = [z for z in os.listdir(tz) if z.startswith("thermal_zone")]
        except OSError:
            zones = []
        for z in zones:
            try:
                t = int(_read(f"/sys/class/thermal/{z}/temp", "0")) / 1000.0
            except ValueError:
                continue
            if 0 < t < 150:
                best_any = t if best_any is None else max(best_any, t)
    t = best_pref if best_pref is not None else best_any
    return round(t, 1) if t is not None else None


def _run(cmd, timeout=20):
    """Run a command on the host. Returns (exit code, stdout), or (None, "") if it can't run."""
    if ROOT or not shutil.which(cmd[0]):
        return None, ""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return None, ""


def detect_profile():
    """Return (profile, virtualization name)."""
    if os.path.isdir(_p("/etc/pve")) or os.path.exists(_p("/usr/bin/pvesh")):
        return "proxmox", ""
    rc, out = _run(["systemd-detect-virt"])
    if rc == 0 and out.strip() and out.strip() != "none":
        return "vm", out.strip()
    if os.path.exists(_p("/proc/vz")) and not os.path.exists(_p("/proc/bc")):
        return "vm", "openvz"
    if " hypervisor" in _read("/proc/cpuinfo"):
        return "vm", "vm"
    vendor = (_read("/sys/class/dmi/id/sys_vendor") + _read("/sys/class/dmi/id/product_name")).lower()
    for k, name in (("qemu", "kvm"), ("vmware", "vmware"), ("virtualbox", "oracle"), ("innotek", "oracle"),
                    ("xen", "xen"), ("microsoft corporation", "microsoft"), ("parallels", "parallels")):
        if k in vendor:
            return "vm", name
    return "baremetal", ""


class Background(threading.Thread):
    """Runs a slow function every few seconds so requests never wait on it."""

    def __init__(self, fn, every):
        super().__init__(daemon=True)
        self.fn, self.every, self.value = fn, every, None

    def run(self):
        while True:
            try:
                self.value = self.fn()
            except Exception as e:  # noqa: BLE001
                self.value = {"error": str(e)[:200]}
            time.sleep(self.every)


def zfs_health():
    rc, out = _run(["zpool", "list", "-H", "-o", "name,health"])
    items = []
    for line in out.splitlines() if rc == 0 else []:
        parts = line.split("\t")
        if len(parts) >= 2:
            items.append({"name": f"ZFS pool {parts[0]}", "ok": parts[1] == "ONLINE", "detail": parts[1].title()})
    return items


def md_health():
    items, name = [], None
    for line in _read("/proc/mdstat").splitlines():
        m = re.match(r"^(md\S+)\s*:\s*(\S+)", line)
        if m:
            name = m.group(1)
            if m.group(2) != "active":
                items.append({"name": f"RAID {name}", "ok": False, "detail": m.group(2).title()})
                name = None
            continue
        m = re.search(r"\[(\d+)/(\d+)\]\s*\[([U_]+)\]", line)
        if name and m:
            ok = "_" not in m.group(3)
            items.append({"name": f"RAID {name}", "ok": ok,
                          "detail": "Healthy" if ok else f"Degraded, {m.group(2)} of {m.group(1)} disks working"})
            name = None
    return items


def smart_scan():
    """SMART health and temperature per drive. Needs smartmontools and root."""
    if not shutil.which("smartctl"):
        return {"note": "Install smartmontools for drive health", "health": [], "drives": []}
    rc, out = _run(["smartctl", "--scan-open", "-j"])
    try:
        devs = json.loads(out).get("devices", [])
    except ValueError:
        devs = []
    health, drives = [], []
    for d in devs:
        dev, typ = d.get("name"), d.get("type")
        if not dev:
            continue
        _, out = _run(["smartctl", "-j", "-H", "-A", "-i", "-n", "standby", "-d", typ or "auto", dev], timeout=30)
        try:
            j = json.loads(out)
        except ValueError:
            continue
        if j.get("smartctl", {}).get("exit_status", 0) & 2 and "smart_status" not in j:
            continue  # couldn't open the device, or it is asleep
        model = j.get("model_name") or j.get("scsi_model_name") or ""
        passed = j.get("smart_status", {}).get("passed")
        temp = j.get("temperature", {}).get("current")
        hours = j.get("power_on_time", {}).get("hours")
        label = f"{dev.replace('/dev/', '')}" + (f" ({model})" if model else "")
        if passed is not None:
            health.append({"name": f"SMART {label}", "ok": bool(passed), "detail": "Passed" if passed else "FAILED"})
        drives.append({"dev": dev, "model": model, "temp_c": temp, "hours": hours, "ok": passed})
    return {"health": health, "drives": drives}


def proxmox_scan():
    node = socket.gethostname().split(".")[0]

    def pvesh(path):
        rc, out = _run(["pvesh", "get", path, "--output-format", "json"], timeout=30)
        if rc != 0:
            raise RuntimeError(f"pvesh {path} failed (the proxmox version needs root)")
        return json.loads(out)

    guests = []
    for kind, path in (("vm", f"/nodes/{node}/qemu"), ("ct", f"/nodes/{node}/lxc")):
        for g in pvesh(path):
            guests.append({
                "id": int(g.get("vmid", 0)), "type": kind, "name": g.get("name", ""),
                "status": g.get("status", "unknown"),
                "cpu_pct": round(float(g.get("cpu") or 0) * 100, 1),
                "cpus": g.get("cpus"), "mem": g.get("mem"), "maxmem": g.get("maxmem"),
                "uptime_s": g.get("uptime"), "template": bool(g.get("template")),
            })
    guests = [g for g in guests if not g["template"]]
    guests.sort(key=lambda g: g["id"])
    storage = []
    for st in pvesh(f"/nodes/{node}/storage"):
        if st.get("type") in ("dir", "zfspool", "zfs") or not st.get("active") or not st.get("total"):
            continue  # dir and ZFS storage already show up as mounts
        total, used = int(st["total"]), int(st.get("used") or 0)
        item = {"mount": f"{st['storage']} ({st.get('type')})", "total": total, "used": used,
                "pct": round(100.0 * used / total, 1)}
        if st.get("type") == "lvm":
            # Thick LVM: "used" is space handed out to VM disks, not data written.
            # A full volume group is normal, so it's shown but never alerted on.
            item["alloc"] = True
            item["mount"] = f"{st['storage']} (lvm, allocated)"
        storage.append(item)
    health = []
    try:
        for e in pvesh("/cluster/status"):
            if e.get("type") == "cluster":
                health.append({"name": "Cluster quorum", "ok": bool(e.get("quorate")),
                               "detail": f"Quorate, {e.get('nodes')} nodes" if e.get("quorate") else "NOT quorate"})
    except (RuntimeError, ValueError):
        pass
    rc, out = _run(["pveversion"])
    return {"node": node, "guests": guests, "storage": storage, "health": health,
            "version": out.strip().split("/")[1] if rc == 0 and "/" in out else ""}


class Extras:
    """The profile-specific parts of a snapshot, refreshed in the background."""

    def __init__(self, profile):
        self.profile = profile
        self.smart = Background(smart_scan, 600) if profile in ("baremetal", "proxmox") else None
        self.pve = Background(proxmox_scan, 20) if profile == "proxmox" else None
        for t in (self.smart, self.pve):
            if t:
                t.start()

    def add(self, data):
        health = []
        if self.profile in ("baremetal", "proxmox"):
            health += zfs_health() + md_health()
        if self.smart and isinstance(self.smart.value, dict):
            health += self.smart.value.get("health", [])
            data["drives"] = self.smart.value.get("drives", [])
            if self.smart.value.get("note"):
                data["note"] = self.smart.value["note"]
        if self.pve and isinstance(self.pve.value, dict):
            v = self.pve.value
            if "error" in v:
                data["pve_error"] = v["error"]
            else:
                data["guests"] = v["guests"]
                data["disks"] = data.get("disks", []) + v["storage"]
                data["pve_version"] = v["version"]
                health += v["health"]
        data["health"] = health
        if self.profile == "vm":
            data["temp_c"] = None  # a VM's "sensors" are emulated
        return data


def snapshot(cpu, extras=None):
    load = _read("/proc/loadavg").split()
    up = _read("/proc/uptime").split()
    hostname = (_read("/etc/hostname").strip() if ROOT else "") or socket.gethostname()
    data = {
        "agent": "homelab-dash/1",
        "hostname": hostname,
        "time": int(time.time()),
        "uptime_s": int(float(up[0])) if up else None,
        "cpu_pct": cpu.pct,
        "cores": os.cpu_count(),
        "load1": float(load[0]) if load else None,
        "temp_c": temperature(),
        "disks": disks(),
    }
    data.update(memory())
    if extras:
        data["profile"] = extras.profile
        data["virt"] = getattr(extras, "virt", "")
        extras.add(data)
    return data


def serve():
    ap = argparse.ArgumentParser(description="Homelab dashboard host agent")
    ap.add_argument("--profile", default=os.environ.get("AGENT_PROFILE", "auto"), choices=("auto",) + PROFILES)
    ap.add_argument("--print", action="store_true", help="print one snapshot and exit")
    args = ap.parse_args()
    detected, virt = detect_profile()
    profile = detected if args.profile == "auto" else args.profile
    extras = Extras(profile)
    extras.virt = virt
    listen = os.environ.get("AGENT_LISTEN", "0.0.0.0:9101")
    host, _, port = listen.rpartition(":")
    token = os.environ.get("AGENT_TOKEN", "")
    cpu = CpuSampler()
    cpu.start()
    if args.print:
        time.sleep(6)
        print(json.dumps(snapshot(cpu, extras), indent=2))
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if token and self.headers.get("Authorization", "") != f"Bearer {token}":
                self.send_response(401)
                self.end_headers()
                return
            if self.path.split("?")[0] not in ("/", "/metrics.json"):
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(snapshot(cpu, extras)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer((host or "0.0.0.0", int(port)), H)
    print(f"homelab agent ({profile}{', auto-detected' if args.profile == 'auto' else ''}) listening on {listen}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    serve()
