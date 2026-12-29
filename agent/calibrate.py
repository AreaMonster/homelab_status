#!/usr/bin/env python3
"""Measure what this machine really draws, using the house's power meter.

The processor, memory and NVIDIA cards measure themselves. The board, drives,
fans and the power supply's losses don't. This script finds that missing part:

  1. It switches all processor cores between idle and full load a few times and
     compares the jumps with the house meter (a Fronius Smart Meter behind the
     inverter). That gives a factor for the losses.
  2. It turns the machine off once for a few minutes. The dashboard's collector
     sees how far the house total drops, which gives the base load. The machine's
     own clock turns it back on.

Run it once per machine, after dark (panels at 0 W) and while the house is quiet:

  sudo python3 /opt/homelab-agent/calibrate.py               start now
  sudo python3 /opt/homelab-agent/calibrate.py --at 23:30    start at 23:30
  sudo python3 /opt/homelab-agent/calibrate.py --status      how far it is
  sudo python3 /opt/homelab-agent/calibrate.py --cancel      stop it
  sudo python3 /opt/homelab-agent/calibrate.py --no-shutdown only the load test

It keeps running in the background, so you can close the terminal.
"""
import argparse
import json
import multiprocessing
import os
import shutil
import statistics
import subprocess
import sys
import time
import urllib.request

import agent

UNIT = "homelab-calibrate"
OFF_S = 420          # the clock starts the machine this long after it was set
FAST = float(os.environ.get("CAL_SPEED", "1"))   # tests run the same steps faster


def nap(s):
    time.sleep(s / FAST)


def say(*a):
    print(*a, flush=True)


# ---- house meter -----------------------------------------------------------

def read_house(base):
    """(watts the house takes from the grid, watts from the panels)"""
    last = None
    for path in ("/api/status/powerflow", "/solar_api/v1/GetPowerFlowRealtimeData.fcgi", "/status/powerflow"):
        try:
            with urllib.request.urlopen(base.rstrip("/") + path, timeout=5) as r:
                d = json.loads(r.read(1 << 20))
            site = d.get("site") or ((d.get("Body") or {}).get("Data") or {}).get("Site") or {}
            if site.get("P_Grid") is not None:
                return float(site["P_Grid"]), float(site.get("P_PV") or 0)
            last = ValueError("no house meter in the inverter's data")
        except (OSError, ValueError, AttributeError, TypeError) as e:
            last = e
    raise last


def meter():
    """What the dashboard last told the agent: (state, inverter address, seconds ago)."""
    m = agent.read_json(agent.METER_FILE) or {}
    state, _, url = str(m.get("state") or "").partition(" ")
    return state, url if url.startswith(("http://", "https://")) else "", time.time() - float(m.get("ts") or 0)


# ---- this machine ----------------------------------------------------------

def parts_joules_gpu():
    return time.monotonic(), agent.rapl_read(), sum(g["w"] for g in agent.gpu_power()) if shutil.which("nvidia-smi") else 0.0


def burn(stop):
    try:
        os.nice(19)   # anything real on this machine goes first
    except OSError:
        pass
    x = 1.0
    while not stop.is_set():
        for _ in range(20000):
            x = x * 1.0000001 + 1e-9
            if x > 1e6:
                x = 1.0


class Load:
    def __enter__(self):
        self.stop = multiprocessing.Event()
        self.ps = [multiprocessing.Process(target=burn, args=(self.stop,), daemon=True) for _ in range(os.cpu_count() or 1)]
        for p in self.ps:
            p.start()

    def __exit__(self, *a):
        self.stop.set()
        for p in self.ps:
            p.join(5)
            if p.is_alive():
                p.terminate()


def measure(url, seconds, settle):
    """Let things settle, then return (median house watts, own measured watts)."""
    nap(settle)
    t0, e0, g0 = parts_joules_gpu()
    house, gpu, end = [], [g0], time.monotonic() + (seconds - settle) / FAST
    while time.monotonic() < end:
        try:
            grid, pv = read_house(url)
            if pv > 20:
                raise Problem("the solar panels started producing")
            house.append(grid + pv)
        except (OSError, ValueError):
            pass
        nap(1.5)
    t1, e1, g1 = parts_joules_gpu()
    gpu.append(g1)
    if len(house) < 4:
        raise Problem("the inverter stopped answering")
    own = sum(agent.rapl_joules(e0, e1).values()) / (t1 - t0) + sum(gpu) / len(gpu)
    return statistics.median(house), own


class Problem(Exception):
    pass


def fit(blocks):
    """blocks: [(house, own)] idle, load, idle, load ... idle. Returns (factor, spread)."""
    ks = []
    for i in range(1, len(blocks) - 1, 2):
        dh = blocks[i][0] - (blocks[i - 1][0] + blocks[i + 1][0]) / 2
        dc = blocks[i][1] - (blocks[i - 1][1] + blocks[i + 1][1]) / 2
        if dc > 10:
            ks.append(dh / dc)
    if len(ks) < 3:
        raise Problem("full load made no clear difference to the processor's own power reading")
    k = statistics.median(ks)
    # how far the median itself can be off, from how much the rounds disagree
    return k, 1.5 * statistics.median(abs(x - k) for x in ks) / len(ks) ** 0.5


# ---- the run ---------------------------------------------------------------

STATE = {}


def save(phase, **kw):
    STATE.update(phase=phase, ts=int(time.time()), **kw)
    if not agent.write_json(agent.CAL_FILE, STATE):
        raise Problem(f"can't write {agent.CAL_FILE}")


def wait_meter(ok, seconds, why):
    end = time.monotonic() + seconds / FAST
    while time.monotonic() < end:
        if ok(*meter()):
            return
        nap(2)
    raise Problem(why)


def set_alarm(seconds):
    p = subprocess.run(["rtcwake", "-m", "no", "-s", str(int(seconds))], capture_output=True, text=True)
    if p.returncode:
        raise Problem("the clock can't turn this machine on again: " + (p.stderr or p.stdout).strip()[:150])


def worker(url, shutdown):
    run = time.strftime("%Y%m%d-%H%M%S")
    STATE.clear()
    try:
        save("load", run=run, step="load test")
        blocks = [measure(url, 40, 10)]
        for n in range(1, 17):
            save("load", step=f"load test, round {n}")
            with Load():
                blocks.append(measure(url, 40, 10))
            blocks.append(measure(url, 40, 12))
            say(f"round {n}: idle {blocks[-3][0]:.0f} W house / {blocks[-3][1]:.0f} W here, "
                f"load {blocks[-2][0]:.0f} W house / {blocks[-2][1]:.0f} W here")
            if n >= 8:
                k, err = fit(blocks)
                if err <= 0.05:
                    break
        else:
            k, err = fit(blocks)
        say(f"factor {k:.3f} (+/- {err:.3f})")
        if not 0.9 <= k <= 1.7 or err > 0.12:
            raise Problem("the house was too busy to see this machine. Try again late in the evening")
        if not shutdown:
            save("done", k=round(k, 3), k_err=round(err, 3), step="load test only")
            return
        save("armed", k=round(k, 3), k_err=round(err, 3), step="waiting for the dashboard to watch the meter")
        wait_meter(lambda st, _, age: st == "sampling:" + run and age < 150 / FAST, 400,
                   "the dashboard didn't start watching the meter")
        save("armed", step="last idle reading")
        house, own = measure(url, 100, 10)
        set_alarm(OFF_S)
        save("off", own=round(own, 1), step="off for a few minutes")
        told = time.time()
        wait_meter(lambda st, _, age: time.time() - age > told + 1, 150, "the dashboard stopped asking")
        nap(8)   # time for the collector to pass it on, so nobody gets a false alarm
        set_alarm(OFF_S)
        say("turning off now")
        subprocess.run(["systemctl", "poweroff"], check=True)
        nap(300)
        raise Problem("the machine didn't turn off")
    except Problem as e:
        failed(str(e))
    except Exception as e:  # noqa: BLE001
        failed(repr(e)[:200])


def failed(why):
    say("stopped:", why)
    subprocess.run(["rtcwake", "-m", "disable"], capture_output=True)
    STATE.update(phase="failed", ts=int(time.time()), error=why)
    agent.write_json(agent.CAL_FILE, STATE)


def check(args):
    """Everything that could go wrong later, checked while someone is still looking."""
    if os.geteuid():
        sys.exit("Run this with sudo.")
    if agent.detect_profile()[0] != "baremetal":
        sys.exit("This is for physical machines. VMs are part of their host, and servers with IPMI measure themselves.")
    if not agent.rapl_read():
        sys.exit("This processor doesn't report its own power, so there is nothing to compare the house meter with.\n"
                 "Set idle and full-load watts for this host on the dashboard instead.")
    for tool in ("systemd-run",) + (() if args.no_shutdown else ("rtcwake",)):
        if not shutil.which(tool):
            sys.exit(f"{tool} is missing on this machine.")
    state, url, age = meter()
    url = args.inverter or url
    if age > 180 and not (args.no_shutdown and args.inverter):
        sys.exit("The dashboard isn't asking this agent about the house meter yet.\n"
                 "Update the dashboard's probe (it needs the [solar] part in its config), wait a minute and try again.")
    if not url:
        sys.exit("No inverter address. Add --inverter http://<its IP address>")
    try:
        grid, pv = read_house(url)
    except Exception as e:  # noqa: BLE001
        sys.exit(f"The inverter at {url} doesn't answer from this machine: {e}")
    say(f"House meter: {grid + pv:.0f} W, solar: {pv:.0f} W")
    if pv > 20 and not args.at:
        sys.exit("The panels are still producing. Run this after dark, or add --at 23:00")
    if not args.no_shutdown:
        try:
            set_alarm(600)
        except Problem as e:
            sys.exit(f"{e}\nUse --no-shutdown for the load test alone.")
        subprocess.run(["rtcwake", "-m", "disable"], capture_output=True)
    return url


def delay(at):
    try:
        h, m = (int(x) for x in at.split(":"))
        now = time.localtime()
        then = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, h, m, 0, 0, 0, -1))
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError
    except ValueError:
        sys.exit("Give the time like 23:30")
    if then <= time.time():
        then = time.mktime((now.tm_year, now.tm_mon, now.tm_mday + 1, h, m, 0, 0, 0, -1))
    return int(then - time.time())


def status():
    s = agent.read_json(agent.CAL_FILE) or {}
    words = {"load": "running", "armed": "running", "off": "turning off", "back": "back on, the dashboard is working out the result",
             "done": "finished", "failed": "stopped"}
    say("Calibration:", words.get(s.get("phase"), "not started yet"), "-", s.get("error") or s.get("step") or "")
    if s.get("k"):
        say(f"Factor for losses: {s['k']} (+/- {s.get('k_err')})")
    p = subprocess.run(["systemctl", "list-timers", UNIT + ".timer", "--no-legend"], capture_output=True, text=True)
    if p.stdout.strip():
        say("Waiting to start:", p.stdout.strip())


def main():
    ap = argparse.ArgumentParser(description="Measure this machine's power against the house meter")
    ap.add_argument("--inverter", default="", help="address of the Fronius inverter (default: what the dashboard uses)")
    ap.add_argument("--at", default="", help="start at this time, like 23:30")
    ap.add_argument("--no-shutdown", action="store_true", help="only the load test")
    ap.add_argument("--yes", action="store_true", help="don't ask")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--cancel", action="store_true")
    ap.add_argument("--worker", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.worker:
        return worker(args.worker, not args.no_shutdown)
    if args.status:
        return status()
    if args.cancel:
        subprocess.run(["systemctl", "stop", UNIT + ".timer", UNIT + ".service"], capture_output=True)
        failed("cancelled")
        return
    url = check(args)
    wait = delay(args.at) if args.at else 0
    say("\nThis takes about " + ("12" if args.no_shutdown else "25") + " minutes" + (f" and starts at {args.at}" if args.at else "") + ":")
    say("  - about 12 minutes of switching between idle and full load")
    if not args.no_shutdown:
        say(f"  - then this machine TURNS OFF and starts again by itself after about {OFF_S // 60} minutes.")
        say("    Everything running on it is offline for that time. If it stays off, press its power button.")
    if not args.yes:
        try:
            if input("Type yes to go ahead: ").strip().lower() != "yes":
                sys.exit("Nothing was done.")
        except EOFError:
            sys.exit("Nothing was done. Add --yes to skip the question.")
    subprocess.run(["systemctl", "stop", UNIT + ".timer", UNIT + ".service"], capture_output=True)
    subprocess.run(["systemctl", "reset-failed", UNIT + ".service"], capture_output=True)
    cmd = ["systemd-run", "--quiet", "--collect", "--unit", UNIT] + ([f"--on-active={wait}", "--timer-property=AccuracySec=1s"] if wait else [])
    for e in ("AGENT_CAL_FILE", "AGENT_METER_FILE", "CAL_SPEED"):
        if os.environ.get(e):
            cmd.append(f"--setenv={e}={os.environ[e]}")
    cmd += [sys.executable, os.path.abspath(__file__), "--worker", url] + (["--no-shutdown"] if args.no_shutdown else [])
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        sys.exit("Could not start it: " + p.stderr.strip())
    say(("Set for " + args.at if wait else "Started") + ". You can close this terminal.")
    say(f"See how far it is: sudo python3 {os.path.abspath(__file__)} --status")


if __name__ == "__main__":
    main()
