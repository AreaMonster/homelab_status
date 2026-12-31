#!/usr/bin/env python3
"""Homelab dashboard host agent.

A tiny, dependency-free metrics agent for Linux hosts. It serves one JSON
document at http://<host>:9101/metrics.json. The collector polls it once a
minute.

It has three versions, picked with --profile (or AGENT_PROFILE), or detected
automatically:

  vm         virtual machines and LXC containers: CPU (per core, I/O wait),
             memory, disks, network and disk traffic, load, uptime, the
             busiest processes and Docker containers. No temperatures or disk
             health (a VM has no real sensors).
  baremetal  physical machines: everything above, plus CPU and drive
             temperatures, SMART health per drive, ZFS pool and mdadm RAID
             health. SMART needs smartmontools and root. Power: watts of the
             CPU and RAM (Intel/AMD energy counters), NVIDIA cards, and servers
             that measure themselves (IPMI, needs ipmitool).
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
  AGENT_DOCKER   0 to leave Docker containers out (default 1: read them from
                 the Docker socket when it's there)
  DOCKER_SOCKET  path to the Docker socket (default /var/run/docker.sock)
  AGENT_INSTALL  where a TrueNAS install lives (set by install.sh truenas)
  HOST_ROOT      prefix for /proc, /sys and mount points when the agent runs
                 in a container (default: empty)
"""
import argparse
import glob
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import zlib
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("HOST_ROOT", "").rstrip("/")
# Network filesystems are left out on purpose: a dead NFS server would hang statvfs.
REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs",
           "vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "bcachefs"}
PROFILES = ("vm", "baremetal", "proxmox")
SKIP_MOUNT_PREFIXES = ("/boot", "/snap", "/var/lib/docker", "/var/lib/containers", "/run", "/proc", "/sys")

VERSION = "2026.12.31.1"   # bump only when this file changes; the dashboard compares agents with this


def _p(path):
    return ROOT + path


def _read(path, default=""):
    try:
        with open(_p(path)) as f:
            return f.read()
    except OSError:
        return default


DISK_RE = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
VIRTUAL_NIC = ("lo", "veth", "tap", "fwbr", "fwpr", "fwln", "docker", "br-", "virbr", "vnet", "cali", "flannel",
               "cni", "kube", "tun", "wg", "tailscale", "zt", "vmbr", "bond", "dummy", "ifb")
CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


class Sampler(threading.Thread):
    """Samples /proc every few seconds so a request gets current rates:
    CPU (total, per core, I/O wait, steal), network and disk traffic, and the
    busiest processes."""

    def __init__(self, every=5):
        super().__init__(daemon=True)
        self.every = every
        self.pct = None
        self.cpu = {}
        self.net = {}
        self.io = {}
        self.procs = []
        self._n = 0
        self._last = self._snap()
        self._lproc = (time.monotonic(), self._proc_snap())

    @staticmethod
    def _cpu_lines():
        out = {}
        for line in _read("/proc/stat").splitlines():
            if not line.startswith("cpu"):
                break
            parts = line.split()
            vals = [int(x) for x in parts[1:9]] + [0] * (8 - len(parts[1:9]))
            out[parts[0]] = vals
        return out

    @staticmethod
    def _nics():
        """Physical (or the VM's virtual) network cards, not bridges or VM taps.
        A container has no such card, so then everything but loopback counts."""
        rows = {}
        for line in _read("/proc/net/dev").splitlines()[2:]:
            name, _, rest = line.partition(":")
            name, parts = name.strip(), rest.split()
            if len(parts) >= 9:
                rows[name] = (int(parts[0]), int(parts[8]))
        phys = {n: v for n, v in rows.items() if os.path.exists(_p(f"/sys/class/net/{n}/device"))
                and not n.startswith(VIRTUAL_NIC)}
        return phys or {n: v for n, v in rows.items() if n != "lo" and not n.startswith(("veth", "docker", "br-"))}

    @staticmethod
    def _disks():
        out = {}
        for line in _read("/proc/diskstats").splitlines():
            parts = line.split()
            if len(parts) >= 13 and DISK_RE.match(parts[2]):
                out[parts[2]] = (int(parts[5]) * 512, int(parts[9]) * 512, int(parts[12]))
        return out

    @staticmethod
    def _proc_snap():
        snap = {}
        try:
            pids = [p for p in os.listdir(_p("/proc")) if p.isdigit()]
        except OSError:
            return snap
        for pid in pids:
            try:
                with open(_p(f"/proc/{pid}/stat")) as f:
                    raw = f.read()
            except OSError:
                continue
            l, r = raw.find("("), raw.rfind(")")
            rest = raw[r + 2:].split()
            if len(rest) < 22:
                continue
            ticks = int(rest[11]) + int(rest[12])
            rss = int(rest[21]) * 4096
            snap[pid] = (raw[l + 1:r], ticks, rss)
        return snap

    def _snap(self):
        return {"t": time.monotonic(), "cpu": self._cpu_lines(), "net": self._nics(), "io": self._disks()}

    def _procs(self, dt):
        cur = self._proc_snap()
        last, self._lproc = self._lproc, (time.monotonic(), cur)
        if not last:
            return
        dt = time.monotonic() - last[0]
        if dt <= 0:
            return
        rows = {}
        for pid, (name, ticks, rss) in cur.items():
            prev = last[1].get(pid)
            cpu = 100.0 * (ticks - prev[1]) / CLK_TCK / dt if prev and prev[0] == name else 0.0
            # threads of one program (php-fpm, postgres) are added up under its name
            if not rss and "/" in name:
                name = name.split("/")[0]  # kernel threads: kworker/3:1 -> kworker
            r = rows.setdefault(name, {"name": name[:40], "cpu": 0.0, "mem": 0, "n": 0})
            r["cpu"] += max(0.0, cpu)
            r["mem"] += rss
            r["n"] += 1
        top = [r for r in sorted(rows.values(), key=lambda r: -r["cpu"])[:6] if r["cpu"] >= 0.05]
        top += [r for r in sorted(rows.values(), key=lambda r: -r["mem"])[:6] if r not in top]
        for r in top:
            r["cpu"] = round(r["cpu"], 1)
        self.procs = top

    def run(self):
        while True:
            time.sleep(self.every)
            try:
                self._tick()
            except Exception:  # noqa: BLE001  never let one odd /proc file stop sampling
                pass

    def _tick(self):
        cur, last = self._snap(), self._last
        self._last = cur
        dt = cur["t"] - last["t"]
        if dt <= 0:
            return

        def pct(a, b):
            tot = sum(b) - sum(a)
            if tot <= 0:
                return None
            idle = (b[3] + b[4]) - (a[3] + a[4])
            return {"busy": round(max(0.0, min(100.0, 100.0 * (tot - idle) / tot)), 1),
                    "iowait": round(100.0 * max(0, b[4] - a[4]) / tot, 1),
                    "steal": round(100.0 * max(0, b[7] - a[7]) / tot, 1),
                    "system": round(100.0 * max(0, (b[2] + b[5] + b[6]) - (a[2] + a[5] + a[6])) / tot, 1)}
        tot = pct(last["cpu"].get("cpu", []), cur["cpu"].get("cpu", [])) if "cpu" in cur["cpu"] and "cpu" in last["cpu"] else None
        if tot:
            self.pct = tot["busy"]
            cores = [pct(last["cpu"][k], v) for k, v in cur["cpu"].items() if k != "cpu" and k in last["cpu"]]
            self.cpu = {"iowait": tot["iowait"], "steal": tot["steal"], "system": tot["system"],
                        "cores": [c["busy"] if c else None for c in cores]}
        nics = []
        rx = tx = 0.0
        for n, (r, t) in cur["net"].items():
            if n in last["net"]:
                dr, dtx = max(0, r - last["net"][n][0]) / dt, max(0, t - last["net"][n][1]) / dt
                rx, tx = rx + dr, tx + dtx
                nics.append({"name": n, "rx": round(dr), "tx": round(dtx)})
        self.net = {"rx": round(rx), "tx": round(tx), "nics": nics}
        disks = []
        rd = wr = 0.0
        for n, (r, w, busy) in cur["io"].items():
            if n in last["io"]:
                a = last["io"][n]
                dr, dw = max(0, r - a[0]) / dt, max(0, w - a[1]) / dt
                rd, wr = rd + dr, wr + dw
                disks.append({"name": n, "read": round(dr), "write": round(dw),
                              "busy": round(min(100.0, max(0, busy - a[2]) / (dt * 10)), 1)})
        self.io = {"read": round(rd), "write": round(wr), "disks": disks}
        self._n += 1
        if self._n % 2 == 1:
            self._procs(dt)


def is_truenas():
    return os.path.exists(_p("/usr/bin/midclt"))


def system_info():
    """Facts that don't change while the agent runs."""
    osr = {}
    for line in _read("/etc/os-release").splitlines():
        k, _, v = line.partition("=")
        osr[k] = v.strip().strip('"')
    model = ""
    for line in _read("/proc/cpuinfo").splitlines():
        if line.startswith(("model name", "Model", "Hardware")):
            model = line.partition(":")[2].strip()
            break
    model = re.sub(r"\s+", " ", re.sub(r"\((R|TM)\)|CPU @.*$|\d+-Core Processor", "", model)).strip()
    name = osr.get("PRETTY_NAME", "")
    if is_truenas():
        name = f"TrueNAS {_read('/etc/version').strip()[:40]}".strip()
    return {"os": name, "kernel": _read("/proc/sys/kernel/osrelease").strip(),
            "cpu_model": model[:80], "arch": os.uname().machine}


def arc_reclaimable():
    """ZFS keeps its read cache (ARC) outside the kernel's own cache figures, so Linux
    counts it as used. All of it above the minimum is given back when needed."""
    v = {}
    for line in _read("/proc/spl/kstat/zfs/arcstats").splitlines():
        p = line.split()
        if len(p) == 3 and p[0] in ("size", "c_min") and p[2].isdigit():
            v[p[0]] = int(p[2])
    return max(0, v.get("size", 0) - v.get("c_min", 0))


def memory():
    info = {}
    for line in _read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        parts = v.split()
        if parts:
            info[k] = int(parts[0]) * 1024
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    arc = min(arc_reclaimable(), max(0, total - avail))
    used = max(0, total - avail - arc)
    swap_total = info.get("SwapTotal", 0)
    swap_used = max(0, swap_total - info.get("SwapFree", 0))
    cache = info.get("Cached", 0) + info.get("Buffers", 0) + info.get("SReclaimable", 0) + arc
    return {
        "mem_total": total,
        "mem_used": used,
        "mem_cache": min(cache, max(0, total - used)),
        "mem_pct": round(100.0 * used / total, 1) if total else None,
        "swap_total": swap_total,
        "swap_used": swap_used,
        "swap_pct": round(100.0 * swap_used / swap_total, 1) if swap_total else None,
    }


_POOLS = {"t": 0.0, "v": {}, "sets": []}


def zfs_pools():
    """{pool: (used, available)} with everything in it: datasets, snapshots and VM disks.
    A mount only knows about its own dataset, which can be nearly empty in a full pool."""
    if not _POOLS["t"] or time.monotonic() - _POOLS["t"] > 30:
        rc, out = _run(["zfs", "list", "-Hp", "-d", "1", "-t", "filesystem,volume",
                        "-o", "name,used,available,type"], timeout=10)
        pools, sets = {}, []
        for line in out.splitlines() if rc == 0 else []:
            p = line.split("\t")
            if len(p) != 4 or not p[1].isdigit() or not p[2].isdigit():
                continue
            pool, _, name = p[0].partition("/")
            if not name:
                pools[pool] = (int(p[1]), int(p[2]))
            elif pool != "boot-pool" and (not name.startswith(".") or int(p[1]) >= 1 << 30):
                sets.append({"pool": pool, "name": name[:80], "used": int(p[1]), "vol": p[3] == "volume"})
        sets.sort(key=lambda x: (x["pool"], -x["used"]))
        _POOLS.update(t=time.monotonic(), v=pools or _POOLS["v"], sets=sets[:60] if pools else _POOLS["sets"])
    return _POOLS["v"]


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
            if fs == "zfs" and key in zfs_pools():
                used, free = zfs_pools()[key]
                if used + free >= 1 << 30:
                    out.append({"mount": f"{key} (ZFS pool)", "total": used + free, "used": used,
                                "pct": round(100.0 * used / (used + free), 1)})
                continue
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
        drives.append({"dev": dev, "model": model, "temp_c": temp, "hours": hours, "ok": passed, **smart_counters(j)})
    return {"health": health, "drives": drives}


# The counters that go up before a drive dies, so a rise can be flagged early.
_ATA_IDS = {5: "realloc", 197: "pending", 198: "uncorrectable", 199: "crc", 187: "reported_uncorrect"}


def smart_counters(j):
    out = {}
    for a in (j.get("ata_smart_attributes") or {}).get("table") or []:
        key = _ATA_IDS.get(a.get("id"))
        raw = (a.get("raw") or {}).get("value")
        if key and isinstance(raw, int):
            out[key] = raw & 0xFFFFFFFF if key != "crc" else raw & 0xFFFFFFFFFFFF   # some drives pack extra data in the high bytes
    nv = j.get("nvme_smart_health_information_log") or {}
    if nv:
        for src, key in (("media_errors", "media_errors"), ("percentage_used", "wear_pct"),
                         ("available_spare", "spare_pct"), ("critical_warning", "critical_warning")):
            if isinstance(nv.get(src), int):
                out[key] = nv[src]
    return out


class DockerSocket(http.client.HTTPConnection):
    def __init__(self, path, timeout=5):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def _docker_get(path, sock):
    c = DockerSocket(sock)
    try:
        c.request("GET", path)
        r = c.getresponse()
        body = r.read(4 << 20)
        if r.status != 200:
            raise RuntimeError(f"Docker said {r.status}")
        return json.loads(body)
    finally:
        c.close()


_DOCKER_PREV = {}


def docker_scan():
    """Containers on this machine, from the Docker socket (read only: GET requests)."""
    sock = os.environ.get("DOCKER_SOCKET") or _p("/var/run/docker.sock")
    if os.environ.get("AGENT_DOCKER", "1") == "0" or not os.path.exists(sock):
        return None
    try:
        lst = _docker_get("/containers/json?all=1", sock)
    except PermissionError:
        return {"error": "No access to the Docker socket. Rerun install.sh to give the agent access."}
    except (OSError, RuntimeError, ValueError) as e:
        return {"error": f"Docker isn't answering: {str(e)[:80]}"}
    out, now = [], time.monotonic()
    for c in lst[:200]:
        cid = c.get("Id", "")
        name = (c.get("Names") or ["/" + cid[:12]])[0].lstrip("/")
        labels = c.get("Labels") or {}
        item = {"id": cid[:12], "name": name[:60], "image": str(c.get("Image", ""))[:80],
                "state": c.get("State", ""), "status": str(c.get("Status", ""))[:60],
                "project": str(labels.get("com.docker.compose.project", ""))[:40],
                "created": c.get("Created")}
        ports = sorted({p.get("PublicPort") for p in c.get("Ports") or [] if p.get("PublicPort")})
        if ports:
            item["ports"] = ports[:8]
        try:
            ins = _docker_get(f"/containers/{cid}/json", sock)
            st = ins.get("State") or {}
            item["restarts"] = ins.get("RestartCount", 0)
            item["health"] = (st.get("Health") or {}).get("Status", "")
            item["exit_code"] = st.get("ExitCode")
            item["started"] = st.get("StartedAt", "")[:19]
            item["policy"] = ((ins.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name", "")
        except (OSError, RuntimeError, ValueError):
            pass
        if item["state"] == "running":
            try:
                stt = _docker_get(f"/containers/{cid}/stats?stream=false&one-shot=true", sock)
                cpu = (stt.get("cpu_stats") or {})
                tot = (cpu.get("cpu_usage") or {}).get("total_usage", 0)
                sysu = cpu.get("system_cpu_usage", 0)
                ncpu = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
                mem = stt.get("memory_stats") or {}
                cache = (mem.get("stats") or {}).get("inactive_file", 0)
                item["mem"] = max(0, mem.get("usage", 0) - cache) or None
                item["mem_limit"] = mem.get("limit")
                nets = stt.get("networks") or {}
                rx = sum(n.get("rx_bytes", 0) for n in nets.values())
                tx = sum(n.get("tx_bytes", 0) for n in nets.values())
                prev = _DOCKER_PREV.get(cid)
                if prev and sysu > prev[1]:
                    item["cpu_pct"] = round(max(0.0, (tot - prev[0]) / (sysu - prev[1]) * ncpu * 100), 1)
                    dt = now - prev[4]
                    if dt > 0:
                        item["net_in"] = round(max(0, rx - prev[2]) / dt)
                        item["net_out"] = round(max(0, tx - prev[3]) / dt)
                _DOCKER_PREV[cid] = (tot, sysu, rx, tx, now)
            except (OSError, RuntimeError, ValueError, TypeError):
                pass
        out.append(item)
    out.sort(key=lambda x: (x["project"], x["name"]))
    return {"containers": out}


def _ver_key(v):
    return [int(x) if x.isdigit() else x for x in re.split(r"[.\-+~]", v)]


def updates_scan():
    """Pending package updates (counted from the apt lists the system keeps fresh
    itself) and whether a reboot is needed. Never installs or downloads anything."""
    if is_truenas():
        return {"error": "TrueNAS updates itself as a whole"}
    out = {}
    rc, txt = _run(["apt-get", "-s", "-q", "-o", "Debug::NoLocking=1", "-o", "Dir::Cache::pkgcache=",
                    "-o", "Dir::Cache::srcpkgcache=", "dist-upgrade"], timeout=120)
    if rc == 0:
        pk, sec = [], 0
        for line in txt.splitlines():
            if line.startswith("Inst "):
                parts = line.split()
                pk.append(parts[1])
                if "security" in line.lower():
                    sec += 1
        out["packages"] = len(pk)
        out["security"] = sec
        out["names"] = sorted(pk)[:40]
        try:
            stamp = max(os.path.getmtime(p) for p in ("/var/lib/apt/lists", "/var/lib/apt/periodic/update-success-stamp")
                        if os.path.exists(p))
            out["lists_age_h"] = round((time.time() - stamp) / 3600, 1)
        except ValueError:
            pass
    reasons = []
    if os.path.exists(_p("/run/reboot-required")) or os.path.exists(_p("/var/run/reboot-required")):
        pkgs = _read("/run/reboot-required.pkgs").split()
        reasons.append("updates installed" + (f" ({', '.join(sorted(set(pkgs))[:4])})" if pkgs else ""))
    running = os.uname().release if not ROOT else _read("/proc/sys/kernel/osrelease").strip()
    try:
        kernels = [k for k in os.listdir(_p("/lib/modules")) if os.path.isdir(_p(f"/lib/modules/{k}/kernel"))]
    except OSError:
        kernels = []
    if kernels and running and running in kernels:
        newest = max(kernels, key=_ver_key)
        if newest != running and _ver_key(newest) > _ver_key(running):
            reasons.append(f"newer kernel {newest} installed")
    out["reboot"] = bool(reasons)
    if reasons:
        out["reboot_why"] = "; ".join(reasons)
    return out


def image_updates_scan():
    """For each image the containers use: is there a newer one under the same tag?
    Asks the registry through the Docker daemon, about every 6 hours."""
    sock = os.environ.get("DOCKER_SOCKET") or _p("/var/run/docker.sock")
    if os.environ.get("AGENT_DOCKER", "1") == "0" or not os.path.exists(sock):
        return {}
    try:
        lst = _docker_get("/containers/json?all=1", sock)
    except (OSError, RuntimeError, ValueError):
        return {}
    out = {}
    for ref in sorted({c.get("Image", "") for c in lst})[:60]:
        if not ref or ref.startswith("sha256:") or "@" in ref:
            continue
        full = ref if ":" in ref.rsplit("/", 1)[-1] else ref + ":latest"
        try:
            local = _docker_get(f"/images/{urllib.parse.quote(full, safe='/:')}/json", sock)
            digests = {d.split("@", 1)[1] for d in local.get("RepoDigests") or [] if "@" in d}
            remote = _docker_get(f"/distribution/{urllib.parse.quote(full, safe='/:')}/json", sock)
            rd = (remote.get("Descriptor") or {}).get("digest")
            if rd and digests:
                out[ref] = rd not in digests
        except (OSError, RuntimeError, ValueError):
            continue  # private registry, rate limit, offline: just unknown
        time.sleep(1)
    return out


_GUEST_COUNTERS = {}


def proxmox_scan():
    node = socket.gethostname().split(".")[0]

    def pvesh(path):
        rc, out = _run(["pvesh", "get", path, "--output-format", "json"], timeout=30)
        if rc != 0:
            raise RuntimeError(f"pvesh {path} failed (the proxmox version needs root)")
        return json.loads(out)

    guests = []
    now = time.monotonic()
    last = _GUEST_COUNTERS.get("t"), _GUEST_COUNTERS.get("v", {})
    counters = {}
    for kind, path in (("vm", f"/nodes/{node}/qemu"), ("ct", f"/nodes/{node}/lxc")):
        for g in pvesh(path):
            vid = int(g.get("vmid", 0))
            c = tuple(int(g.get(k) or 0) for k in ("netin", "netout", "diskread", "diskwrite"))
            counters[vid] = c
            rates = {}
            if last[0] and vid in last[1] and now > last[0]:
                dt = now - last[0]
                rates = {k: round(max(0, c[i] - last[1][vid][i]) / dt)
                         for i, k in enumerate(("net_in", "net_out", "disk_read", "disk_write"))}
            guests.append({
                "id": vid, "type": kind, "name": g.get("name", ""),
                "status": g.get("status", "unknown"),
                "cpu_pct": round(float(g.get("cpu") or 0) * 100, 1),
                "cpus": g.get("cpus"), "mem": g.get("mem"), "maxmem": g.get("maxmem"),
                "disk": g.get("disk") or None, "maxdisk": g.get("maxdisk") or None,
                "uptime_s": g.get("uptime"), "template": bool(g.get("template")),
                "tags": str(g.get("tags") or "")[:60], **rates,
            })
    _GUEST_COUNTERS.update(t=now, v=counters)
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


_VM_TICKS = {}


def _proc_usage(pid, cpus):
    """CPU % (of the VM's own cores), memory and run time of a VM's process."""
    try:
        f = _read(f"/proc/{int(pid)}/stat").rpartition(")")[2].split()
        ticks, start = int(f[11]) + int(f[12]), int(f[19])
        rss = int(_read(f"/proc/{int(pid)}/statm").split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (TypeError, ValueError, IndexError):
        return {}
    hz, now = os.sysconf("SC_CLK_TCK"), time.monotonic()
    old = _VM_TICKS.get((pid, start))
    _VM_TICKS[(pid, start)] = (now, ticks)
    out = {"mem": rss, "uptime_s": max(0, int(float(_read("/proc/uptime").split()[0]) - start / hz))}
    if old and now > old[0]:
        out["cpu_pct"] = round(min(100.0, 100 * (ticks - old[1]) / hz / (now - old[0]) / max(1, cpus or 1)), 1)
    return out


def truenas_scan():
    """VMs and containers TrueNAS runs. Which kinds exist depends on its version."""
    def call(method):
        rc, out = _run(["midclt", "call", method], timeout=30)
        try:
            v = json.loads(out) if rc == 0 else []
        except ValueError:
            v = []
        return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []

    guests = []

    def add(gid, kind, x, state, pid, cpus, maxmem):
        running = str(state or "").upper() == "RUNNING"
        guests.append({"id": gid, "type": kind, "name": str(x.get("name") or "")[:60],
                       "status": "running" if running else str(state or "unknown").lower(),
                       "cpu_pct": None, "cpus": cpus or None, "mem": None, "maxmem": maxmem or None,
                       **(_proc_usage(pid, cpus) if running and pid else {})})

    def num(v):
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    for x in call("vm.query"):
        st = x.get("status") if isinstance(x.get("status"), dict) else {}
        cpus = max(1, num(x.get("vcpus"))) * max(1, num(x.get("cores"))) * max(1, num(x.get("threads")))
        add(num(x.get("id")), "vm", x, st.get("state"), st.get("pid"), cpus, num(x.get("memory")) << 20)
    for x in call("container.query"):      # newer versions
        st = x.get("status") if isinstance(x.get("status"), dict) else {}
        add(100000 + num(x.get("id")), "ct", x, st.get("state"), None, 0, num(x.get("memory")) << 20)
    for x in call("virt.instance.query"):  # 25.04
        add(1000000 + zlib.crc32(str(x.get("id")).encode()) % 1000000, "vm" if x.get("type") == "VM" else "ct",
            x, x.get("status"), None, num(x.get("cpu")), num(x.get("memory")))
    return {"guests": sorted(guests, key=lambda g: g["id"])}


def _pvesh(path, *args, timeout=30):
    rc, out = _run(["pvesh", "get", path, *args, "--output-format", "json"], timeout=timeout)
    if rc != 0:
        raise RuntimeError(f"pvesh {path} failed")
    return json.loads(out)


def backup_scan():
    """Newest backup of each VM/LXC on this node's backup storages, the backup jobs, and how the
    latest backup runs went. Read only."""
    node = socket.gethostname().split(".")[0]
    latest, errors = {}, []
    for st in _pvesh(f"/nodes/{node}/storage", "--content", "backup"):
        if not st.get("active") or not st.get("enabled", 1):
            continue
        name = st.get("storage")
        try:
            for b in _pvesh(f"/nodes/{node}/storage/{name}/content", "--content", "backup", timeout=60):
                vid, ts = b.get("vmid"), int(b.get("ctime") or 0)
                if vid is None or not ts:
                    continue
                vid = int(vid)
                cur = latest.get(vid)
                if not cur or ts > cur["last"]:
                    latest[vid] = {"last": ts, "size": b.get("size"), "storage": name,
                                   "verified": (b.get("verification") or {}).get("state")}
                latest[vid]["count"] = (cur or {}).get("count", 0) + 1
        except (RuntimeError, ValueError) as e:
            errors.append(f"{name}: {e}")
    jobs, covered, all_guests, exclude = [], set(), False, set()
    try:
        for j in _pvesh("/cluster/backup"):
            if not j.get("enabled", 1):
                continue
            jobs.append({"id": str(j.get("id") or "")[:40], "schedule": str(j.get("schedule") or j.get("starttime") or "")[:60],
                         "storage": str(j.get("storage") or "")[:40]})
            if j.get("all"):
                all_guests = True
                exclude |= {int(x) for x in str(j.get("exclude") or "").replace(" ", "").split(",") if x.isdigit()}
            covered |= {int(x) for x in str(j.get("vmid") or "").replace(" ", "").split(",") if x.isdigit()}
    except (RuntimeError, ValueError):
        pass
    runs = []
    try:
        for t in _pvesh(f"/nodes/{node}/tasks", "--typefilter", "vzdump", "--limit", "10"):
            if t.get("endtime"):
                runs.append({"start": int(t.get("starttime") or 0), "end": int(t["endtime"]),
                             "ok": t.get("status") == "OK", "status": str(t.get("status") or "")[:120],
                             "vmid": str(t.get("id") or "")[:20]})
    except (RuntimeError, ValueError):
        pass
    return {"latest": {str(k): v for k, v in latest.items()}, "jobs": jobs, "all": all_guests,
            "covered": sorted(covered), "exclude": sorted(exclude), "runs": runs[:10], "errors": errors[:5]}


# --------------------------------------------------------------------------
# Power
# --------------------------------------------------------------------------

def rapl_read():
    """The CPU's own energy counters: {zone: (kind, joules, wraps at joules)}.

    Only whole packages and RAM. "core" and "uncore" are parts of the package, and
    "psys" (the whole board) is wired up wrong on too many boards to trust."""
    out = {}
    for d in glob.glob(_p("/sys/class/powercap/intel-rapl:*")):
        z = d[len(ROOT):]
        name = _read(z + "/name").strip()
        kind = "cpu" if name.startswith("package") else "ram" if name == "dram" else None
        uj = _read(z + "/energy_uj").strip()
        if kind and uj.isdigit():
            top = _read(z + "/max_energy_range_uj").strip()
            out[os.path.basename(z)] = (kind, int(uj) / 1e6, int(top) / 1e6 if top.isdigit() else 0)
    return out


def rapl_joules(a, b):
    """Joules used between two readings, per kind. The counters wrap around."""
    out = {}
    for z, (kind, j1, top) in b.items():
        if z in a:
            d = j1 - a[z][1]
            if d < 0:
                d += top
            if d >= 0:
                out[kind] = out.get(kind, 0.0) + d
    return out


def gpu_power():
    """Watts per NVIDIA card, read by the card itself."""
    rc, txt = _run(["nvidia-smi", "--query-gpu=name,power.draw", "--format=csv,noheader,nounits"], timeout=15)
    out = []
    for line in txt.splitlines() if rc == 0 else []:
        name, _, w = line.rpartition(",")
        try:
            out.append({"name": name.replace("NVIDIA", "").strip()[:60], "w": round(float(w), 1)})
        except ValueError:
            continue   # "[N/A]": the card doesn't measure itself
    return out


def parse_psus(txt):
    """`ipmitool sdr type "Power Supply"` -> [{n, w, ok, detail}], one per power supply.
    Boards list the same supply on several lines, so lines are grouped by entity (10.1, 10.2...)."""
    sup = {}
    for line in txt.splitlines():
        c = [x.strip() for x in line.split("|")]
        if len(c) < 5 or not re.fullmatch(r"10\.\d+", c[3]):
            continue
        name, ent, val = c[0], c[3], c[4]
        x = sup.setdefault(ent, {"n": int(ent.split(".")[1]), "w": None, "here": False, "bad": []})
        m = re.search(r"([\d.]+) Watts", val)
        if m:
            x["w"] = max(x["w"] or 0.0, float(m.group(1)))
        if re.search(r"presence detected|device present", val, re.I):
            x["here"] = True
        if not re.search(r"presence|output|redundan", name, re.I):
            for k, t in (("ac lost", "no mains power"), ("failure detected", "failure detected"),
                         ("predictive failure", "about to fail"), ("config error", "configuration error")):
                if k in val.lower():
                    x["bad"].append(t)
    out = []
    for x in sorted(sup.values(), key=lambda x: x["n"]):
        if x["here"]:
            # without mains it always reports a failure too: name the cause only
            bad = [b for b in x["bad"] if b.startswith("no mains")] or x["bad"]
            out.append({"n": x["n"], "w": x["w"], "ok": not bad, "detail": ", ".join(bad) or "OK"})
    return out


def ipmi_power():
    """A server's own power reading: {"w": watts or None, "psus": [...]}, or None without IPMI."""
    if not any(os.path.exists(p) for p in ("/dev/ipmi0", "/dev/ipmi/0", "/dev/ipmidev/0")):
        return None
    psus = parse_psus(_run(["ipmitool", "sdr", "type", "Power Supply"], timeout=40)[1])
    _, txt = _run(["ipmitool", "dcmi", "power", "reading"], timeout=20)
    m = re.search(r"Instantaneous power reading:\s*(\d+) Watts", txt)
    w = float(m.group(1)) if m else 0.0
    if not w:
        w = sum(x["w"] or 0 for x in psus)
    return {"w": round(w, 1) or None, "psus": psus}


def count_hdds():
    """Spinning disks: each one draws a few watts that nothing in the machine measures."""
    n = 0
    for d in glob.glob(_p("/sys/block/sd*")):
        z = d[len(ROOT):]
        if _read(z + "/queue/rotational").strip() == "1" and _read(z + "/size").strip() not in ("", "0"):
            n += 1
    return n


class PowerMeter(threading.Thread):
    """Averages of the last half minute, so one short spike between two checks doesn't mislead."""

    def __init__(self, every=5, keep=30):
        super().__init__(daemon=True)
        self.every, self.keep = every, keep
        self.rapl = deque()
        self.gpu = deque()
        self.hdds = count_hdds()

    def run(self):
        n = 0
        while True:
            try:
                now = time.monotonic()
                r = rapl_read()
                if r:
                    self.rapl.append((now, r))
                if n % 2 == 0 and shutil.which("nvidia-smi"):
                    self.gpu.append((now, gpu_power()))
                for q in (self.rapl, self.gpu):
                    while len(q) > 2 and now - q[0][0] > self.keep + 1:
                        q.popleft()
            except Exception as e:  # noqa: BLE001
                print("power reading failed:", repr(e), flush=True)
            n += 1
            time.sleep(self.every)

    def value(self):
        out, r = {}, list(self.rapl)
        if len(r) > 1:
            (t0, a), (t1, b) = r[0], r[-1]
            for kind, j in rapl_joules(a, b).items():
                out[kind] = round(j / (t1 - t0), 1)
        g = [x for _, x in self.gpu if x]
        if g:
            last = g[-1]
            for i, c in enumerate(last):
                w = [x[i]["w"] for x in g if len(x) == len(last)]
                last[i] = {**c, "w": round(sum(w) / len(w), 1)}
            out["gpu"] = last
        if out:
            out["hdds"] = self.hdds
        return out


# Two small files link this agent with calibrate.py on the same machine:
# METER_FILE holds what the dashboard says about the house meter (from its requests),
# CAL_FILE holds where the calibration is and what it found.
METER_FILE = os.environ.get("AGENT_METER_FILE", "/run/homelab-agent-meter.json")
CAL_FILE = os.environ.get("AGENT_CAL_FILE", os.path.join(HERE, "power.json"))


def read_json(path):
    try:
        with open(path) as f:
            c = json.load(f)
        return c if isinstance(c, dict) else None
    except (OSError, ValueError):
        return None


def write_json(path, data):
    try:
        with open(path + ".tmp", "w") as f:
            json.dump(data, f)
        os.replace(path + ".tmp", path)
        return True
    except OSError:
        return False


class Extras:
    """The profile-specific parts of a snapshot, refreshed in the background."""

    def __init__(self, profile):
        self.profile = profile
        self.smart = Background(smart_scan, 600) if profile in ("baremetal", "proxmox") else None
        self.pve = Background(proxmox_scan, 20) if profile == "proxmox" else None
        self.nas = Background(truenas_scan, 20) if is_truenas() and profile == "baremetal" else None
        self.backups = Background(backup_scan, 1800) if profile == "proxmox" else None
        self.power = PowerMeter() if profile in ("baremetal", "proxmox") else None
        self.ipmi = Background(ipmi_power, 30) if profile in ("baremetal", "proxmox") else None
        self.docker = Background(docker_scan, 20)
        self.updates = Background(updates_scan, 6 * 3600)
        self.images = Background(image_updates_scan, 6 * 3600)
        for t in (self.smart, self.pve, self.nas, self.backups, self.docker, self.updates, self.images, self.power, self.ipmi):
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
            if self.backups and isinstance(self.backups.value, dict) and "error" not in self.backups.value:
                data["backups"] = self.backups.value
        if self.nas and isinstance(self.nas.value, dict) and self.nas.value.get("guests"):
            data["guests"] = self.nas.value["guests"]
        dk = self.docker.value
        if isinstance(dk, dict):
            if "error" in dk:
                data["docker_error"] = dk["error"]
            else:
                data["containers"] = dk.get("containers", [])
                imgs = self.images.value if isinstance(self.images.value, dict) else {}
                for c in data["containers"]:
                    if c.get("image") in imgs:
                        c["update"] = imgs[c["image"]]
        if isinstance(self.updates.value, dict) and "error" not in self.updates.value:
            data["updates"] = self.updates.value
        if self.power:
            pw, ip = self.power.value(), self.ipmi.value
            if isinstance(ip, dict) and "error" not in ip:
                if ip["w"]:
                    pw["ipmi"] = ip["w"]
                if ip["psus"]:
                    pw["psus"] = ip["psus"]
                    health += [{"name": f"Power supply {x['n']}", "ok": x["ok"], "detail": x["detail"], "kind": "psu"}
                               for x in ip["psus"]]
            cal = read_json(CAL_FILE)
            if cal:
                pw["cal"] = cal
            if pw:
                data["power"] = pw
        data["health"] = health
        if self.profile == "vm":
            data["temp_c"] = None  # a VM's "sensors" are emulated
        return data


def snapshot(cpu, extras=None):
    load = _read("/proc/loadavg").split()
    procs = load[3].split("/") if len(load) > 3 else []
    up = _read("/proc/uptime").split()
    hostname = (_read("/etc/hostname").strip() if ROOT else "") or socket.gethostname()
    data = {
        "agent": "homelab-dash/2", "agent_version": VERSION,
        "hostname": hostname,
        "time": int(time.time()),
        "uptime_s": int(float(up[0])) if up else None,
        "cpu_pct": cpu.pct,
        "cores": os.cpu_count(),
        "load1": float(load[0]) if load else None,
        "load5": float(load[1]) if len(load) > 1 else None,
        "load15": float(load[2]) if len(load) > 2 else None,
        "procs": int(procs[1]) if len(procs) > 1 else None,
        "cpu": cpu.cpu,
        "net": cpu.net,
        "io": cpu.io,
        "top": cpu.procs,
        "temp_c": temperature(),
        "disks": disks(),
    }
    if _POOLS["sets"]:
        data["datasets"] = _POOLS["sets"]
    data.update(memory())
    data.update(SYSINFO)
    if os.environ.get("AGENT_INSTALL"):
        data["install"] = os.environ["AGENT_INSTALL"]
    if extras:
        data["profile"] = extras.profile
        data["virt"] = getattr(extras, "virt", "")
        extras.add(data)
    return data


SYSINFO = {}


def serve():
    ap = argparse.ArgumentParser(description="Homelab dashboard host agent")
    ap.add_argument("--profile", default=os.environ.get("AGENT_PROFILE", "auto"), choices=("auto",) + PROFILES)
    ap.add_argument("--print", action="store_true", help="print one snapshot and exit")
    args = ap.parse_args()
    detected, virt = detect_profile()
    profile = detected if args.profile == "auto" else args.profile
    extras = Extras(profile)
    extras.virt = virt
    SYSINFO.update(system_info())
    listen = os.environ.get("AGENT_LISTEN", "0.0.0.0:9101")
    host, _, port = listen.rpartition(":")
    token = os.environ.get("AGENT_TOKEN", "")
    cpu = Sampler()
    cpu.start()
    cal = read_json(CAL_FILE) if extras.power else None
    if cal and cal.get("phase") == "off" and not args.print:
        write_json(CAL_FILE, {**cal, "phase": "back"})   # started again after the calibration's shutdown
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
            seen = self.headers.get("X-Homelab-Meter")
            if seen and extras.power:
                write_json(METER_FILE, {"state": seen[:200], "ts": time.time()})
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
