#!/usr/bin/env python3
"""kv5_web.py - an optional, view-only web page for the KV5X miner.

    python3 kv5_web.py                 then open http://127.0.0.1:8055
    python3 kv5_web.py --tailscale     also reachable over your Tailscale network
    python3 kv5_web.py --demo          look around with made-up numbers

First turn on the miner's stats file: add this line to kv5x.config, restart
the miner, and keep this file in the same folder:

    "stats_file": "kv5x-stats.json",

What it reads:  the miner's stats file, plus CPU temperature, load and clock
                speed from Linux.
What it writes: kv5-web-history.jsonl, so the graphs survive a restart.
What it can't do: it never opens kv5x.config and can't control the miner.

Needs only Python 3.8 or newer. CPU temperature and load need Linux.
"""
import argparse
import base64
import collections
import glob
import ipaddress
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

POLL_SECONDS = 2          # how often to read the stats file and the CPU
SAMPLE_SECONDS = 10       # one graph point per this many seconds
KEEP_SECONDS = 24 * 3600  # how much history to keep
STALE_SECONDS = 15        # stats file older than this = miner not running
BLOCK_SECONDS = 60        # KV5's block time target
POINTS = 180              # points per graph sent to the browser
RANGES = {"1": 1, "6": 6, "24": 24}


# ------------------------------------------------------------- small helpers
def number(value):
    """Only let real, finite numbers through."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def words(value, limit=240):
    return value[:limit] if isinstance(value, str) else None


def read_text(path):
    try:
        with open(path, errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


# ----------------------------------------------------------------- the CPU
class Cpu:
    """CPU temperature, load and clock speed, read from Linux's /proc and /sys."""

    CHIPS = ("coretemp", "k10temp", "zenpower", "cpu_thermal")
    LABELS = ("Package id 0", "Tdie", "Tctl")

    def __init__(self):
        info = read_text("/proc/cpuinfo") or ""
        m = re.search(r"^model name\s*:\s*(.+)$", info, re.M)
        self.model = m.group(1) if m else None
        self.sensor, self.limit = self.find_sensor()
        self.before = {}
        self.proc_before = None

    def find_sensor(self):
        best = None
        for chip in glob.glob("/sys/class/hwmon/hwmon*"):
            if read_text(chip + "/name") not in self.CHIPS:
                continue
            for path in sorted(glob.glob(chip + "/temp*_input")):
                label = read_text(path.replace("_input", "_label"))
                rank = self.LABELS.index(label) if label in self.LABELS else 9
                if best is None or rank < best[0]:
                    best = (rank, path)
        if best:
            limit = read_text(best[1].replace("_input", "_crit")) or ""
            limit = int(limit) / 1000 if limit.isdigit() else None
            return best[1], limit if limit and 60 <= limit <= 115 else None
        for zone in glob.glob("/sys/class/thermal/thermal_zone*"):
            if read_text(zone + "/type") in ("x86_pkg_temp", "cpu-thermal", "cpu_thermal"):
                return zone + "/temp", None
        return None, None

    def read(self, pid=None):
        out = {"model": self.model, "temp": None, "limit": self.limit, "load": None,
               "cores": [], "ghz": None, "miner_load": None}
        raw = read_text(self.sensor) if self.sensor else None
        if raw and re.fullmatch(r"-?\d+", raw) and 0 < int(raw) < 150000:
            out["temp"] = int(raw) / 1000

        now, total_delta = {}, 0
        for line in (read_text("/proc/stat") or "").splitlines():
            f = line.split()
            if f and f[0].startswith("cpu"):
                ticks = [int(x) for x in f[1:9]]
                now[f[0]] = (sum(ticks), ticks[3] + ticks[4])      # all, idle
        for name, (total, idle) in now.items():
            if name not in self.before:
                continue
            d_total = total - self.before[name][0]
            d_idle = idle - self.before[name][1]
            load = max(0.0, min(100.0, 100 * (1 - d_idle / d_total))) if d_total > 0 else 0.0
            if name == "cpu":
                out["load"], total_delta = load, d_total
            else:
                out["cores"].append(round(load))
        self.before = now

        # The miner's own share of the whole CPU
        ticks = None
        if isinstance(pid, int) and pid > 0:
            stat = read_text("/proc/%d/stat" % pid)
            if stat and "(kv5x-cli)" in stat:
                f = stat.rsplit(")", 1)[1].split()
                ticks = (pid, int(f[11]) + int(f[12]))
        if ticks and self.proc_before and self.proc_before[0] == pid and total_delta > 0:
            out["miner_load"] = max(0.0, min(100.0, 100 * (ticks[1] - self.proc_before[1]) / total_delta))
        self.proc_before = ticks

        mhz = [float(x) for x in re.findall(r"^cpu MHz\s*:\s*([\d.]+)", read_text("/proc/cpuinfo") or "", re.M)]
        if mhz:
            out["ghz"] = sum(mhz) / len(mhz) / 1000
        return out


# --------------------------------------------------------------- the miner
def read_miner(path):
    """Read the stats file and copy out only the fields the page uses."""
    try:
        with open(path) as f:
            raw = json.load(f)
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError):
        return None, "unreadable"
    if not isinstance(raw, dict) or raw.get("schema") != 1:
        return None, "format"
    job = raw.get("job") if isinstance(raw.get("job"), dict) else {}
    m = {k: words(raw.get(k)) for k in
         ("version", "status", "mode", "network", "worker", "address", "endpoint")}
    m.update({k: number(raw.get(k)) for k in
              ("time", "uptime", "threads", "threads_available", "hashrate", "hashrate_avg",
               "hashes", "accepted", "rejected", "blocks_found", "best", "pid")})
    m["running"] = raw.get("running") is not False
    m["light_mode"] = raw.get("light_mode") is True
    if m["endpoint"]:                       # never show a login that is part of an address
        m["endpoint"] = m["endpoint"].rsplit("@", 1)[-1]
    m["job"] = {k: number(job.get(k)) for k in
                ("height", "network_difficulty", "pool_difficulty", "best", "age")}
    m["events"] = []
    listed = raw.get("events") if isinstance(raw.get("events"), list) else []
    for e in listed[-50:]:
        if isinstance(e, dict) and number(e.get("time")) is not None and words(e.get("text")):
            text = words(e["text"])
            diff = number(e.get("difficulty"))
            if diff is None:                # older miners only say it in words
                found = re.search(r"\| diff (\d+(?:\.\d+)?)", text)
                diff = float(found.group(1)) if found else None
            m["events"].append({"time": e["time"], "type": words(e.get("type"), 20) or "info",
                                "text": text, "difficulty": diff})
    return m, None


def describe(miner, problem, now):
    """One plain-English state: (code, title, detail)."""
    if problem == "missing":
        return "off", "No stats from the miner yet", \
            'Start the miner and this page together with: bash start.sh'
    if problem:
        return "off", "Can't read the miner's stats", "The stats file is damaged or from a different miner version."
    if not miner["running"]:
        return "off", "Miner is stopped", "Start kv5x-cli to begin mining."
    if now - (miner["time"] or 0) > STALE_SECONDS:
        return "off", "Miner is not running", "It stopped updating without shutting down cleanly."
    status = miner["status"] or "Starting"
    if status == "Mining":
        if miner["hashrate"]:
            return "mining", "Mining", ""
        return "wait", "Starting up", "The miner has work and is getting up to speed."
    if status.startswith("Preparing"):
        return "wait", "Loading memory", "RandomX fills its memory first. Hashing starts by itself."
    errors = [e["text"] for e in miner["events"] if e["type"] == "error"]
    if status in ("Disconnected", "Reconnecting"):
        return "bad", "Not connected", errors[-1] if errors else "The miner keeps retrying."
    return "wait", status, ""


class Watcher(threading.Thread):
    def __init__(self, stats_path, history_path, demo=False):
        super().__init__(daemon=True)
        self.stats_path, self.history_path, self.demo = stats_path, history_path, demo
        self.lock = threading.Lock()
        self.cpu = Cpu()
        self.miner = None
        self.cpu_now = self.cpu.read()
        self.state = ("wait", "Looking for the miner", "")
        self.samples = collections.deque()   # [time, H/s, C, load %, network difficulty, best share]
        self.blocks = collections.deque(maxlen=60)   # [height, time first seen, difficulty, seconds or None]
        self.best_share = None
        self.seen = None                     # events already counted, None before the first look
        self.next_sample = 0
        self.last_look = 0
        self.lines = 0
        if not demo:
            self.load_history()

    # --- history file: one small JSON line per point
    def load_history(self):
        cutoff = time.time() - KEEP_SECONDS
        try:
            with open(self.history_path) as f:
                for line in f:
                    try:
                        row = json.loads(line)
                        if "s" in row and len(row["s"]) == 6 and row["s"][0] > cutoff:
                            self.samples.append(row["s"])
                        elif "b" in row and len(row["b"]) == 4 and row["b"][1] > cutoff:
                            self.blocks.append(row["b"])
                    except (ValueError, TypeError, KeyError):
                        continue             # skip a half-written line
        except OSError:
            pass
        self.rewrite_history()

    def rewrite_history(self):
        try:
            with open(self.history_path + ".tmp", "w") as f:
                for b in self.blocks:
                    f.write(json.dumps({"b": b}) + "\n")
                for s in self.samples:
                    f.write(json.dumps({"s": s}) + "\n")
            os.replace(self.history_path + ".tmp", self.history_path)
            self.lines = len(self.samples) + len(self.blocks)
        except OSError as e:
            print("Can't save graph history:", e.strerror, file=sys.stderr, flush=True)

    def save(self, row):
        if self.demo:
            return
        try:
            with open(self.history_path, "a") as f:
                f.write(json.dumps(row) + "\n")
            self.lines += 1
        except OSError:
            pass
        if self.lines > 2 * KEEP_SECONDS / SAMPLE_SECONDS:
            self.rewrite_history()           # drop everything older than a day

    # --- one look at everything
    def look(self):
        now = time.time()
        miner, problem = read_miner(self.stats_path)
        state = describe(miner, problem, now)
        cpu = self.cpu.read(miner["pid"] if miner else None)
        live = miner if state[0] != "off" else None
        with self.lock:
            self.miner, self.state, self.cpu_now = miner, state, cpu
            self.record(now, live, cpu, state[0] == "mining")

    def record(self, now, miner, cpu, mining):
        if miner:
            # Several events can carry the same second, so compare whole events, not times
            seen = {(e["time"], e["text"]) for e in miner["events"]}
            for e in miner["events"]:
                new = self.seen is not None and (e["time"], e["text"]) not in self.seen
                if new and e["type"] in ("accepted", "block") and e["difficulty"]:
                    self.best_share = max(self.best_share or 0, e["difficulty"])
            self.seen = seen
            if miner["mode"] == "rpc" and mining and miner["job"]["best"]:
                # No shares when mining to your own node, so use the best hash of the current block
                self.best_share = max(self.best_share or 0, miner["job"]["best"])
            height, diff = miner["job"]["height"], miner["job"]["network_difficulty"]
            if mining and height and diff and (not self.blocks or height != self.blocks[-1][0]):
                last = self.blocks[-1] if self.blocks else None
                # Only time a block when we saw both it and the one right before it
                watched = last and height == last[0] + 1 and now - self.last_look < 10
                block = [height, round(now, 1), diff, round(now - last[1], 1) if watched else None]
                self.blocks.append(block)
                self.save({"b": block})
        # A gap here means the time of the next block can't be trusted
        self.last_look = now if miner and mining else 0
        if now >= self.next_sample:
            self.next_sample = now + SAMPLE_SECONDS - 0.5
            r = lambda v, n=1: None if v is None else round(v, n)
            row = [round(now), r(miner["hashrate"]) if miner else None, r(cpu["temp"]), r(cpu["load"]),
                   r(miner["job"]["network_difficulty"]) if miner and mining else None, r(self.best_share)]
            self.best_share = None
            self.samples.append(row)
            self.save({"s": row})
            while self.samples and self.samples[0][0] < now - KEEP_SECONDS:
                self.samples.popleft()

    def run(self):
        while True:
            try:
                self.look()
            except Exception as e:           # keep watching whatever happens
                print("Watcher problem:", repr(e), file=sys.stderr, flush=True)
            time.sleep(POLL_SECONDS)

    def snapshot(self, hours):
        """Everything the page needs, with each graph averaged into POINTS points."""
        with self.lock:
            now = time.time()
            width = hours * 3600 / POINTS
            groups = collections.defaultdict(list)
            for s in self.samples:
                if s[0] >= now - hours * 3600:
                    groups[int(s[0] // width)].append(s)
            graph = []
            for g in sorted(groups):
                # The real middle of these samples. The slot's own middle can lie in the
                # future while the newest slot is still filling, and run off the graph
                row = [min(now, sum(s[0] for s in groups[g]) / len(groups[g]))]
                for col in range(1, 6):
                    got = [s[col] for s in groups[g] if s[col] is not None]
                    # shares: keep the best one. Everything else: the average
                    row.append(None if not got else max(got) if col == 5 else round(sum(got) / len(got), 2))
                graph.append(row)
            miner = dict(self.miner) if self.miner else None
            if miner:
                miner.pop("pid", None)
            return {"now": now, "demo": self.demo, "miner": miner, "cpu": self.cpu_now,
                    "state": self.state, "graph": graph, "step": max(width, SAMPLE_SECONDS),
                    "blocks": list(self.blocks), "block_seconds": BLOCK_SECONDS}


# ---------------------------------------------------------------- demo mode
class Demo(Watcher):
    """Made-up numbers, so people can see the page before they mine."""

    def __init__(self):
        super().__init__(os.devnull, os.devnull, demo=True)
        self.random = random.Random(5)
        self.accepted, self.height, self.diff, self.found, self.top = 0, 250000, 4.0e6, 0, 0
        self.events, self.next_block, self.temp = collections.deque(maxlen=50), 0, 45.0
        self.began = time.time() - 6 * 3600
        t = self.began
        while t < time.time():
            self.tick(t, SAMPLE_SECONDS)
            t += SAMPLE_SECONDS

    def tick(self, now, step):
        rnd = self.random
        rate = 8900 + 180 * math.sin(now / 1900) + rnd.gauss(0, 70)
        self.temp += (71 + 4 * math.sin(now / 2600) - self.temp) * min(1, step / 90) + rnd.gauss(0, .25)
        load = 52 + 2 * math.sin(now / 700) + rnd.gauss(0, .8)
        if now >= self.next_block:
            self.height += 1
            self.diff *= math.exp(rnd.gauss(0, .035) + .04 * math.log(4.0e6 / self.diff))
            self.next_block = now + max(step, rnd.expovariate(1 / BLOCK_SECONDS))
            self.job_start, self.job_best = now, 0
        for _ in range(min(12, int(step * rate / 8192 + rnd.random()))):
            d = 8192 / max(1e-4, rnd.random())
            self.accepted, self.job_best = self.accepted + 1, max(self.job_best, d)
            self.top, self.found = max(self.top, d), self.found + (d >= self.diff)
            self.events.append({"time": now, "type": "accepted", "difficulty": d,
                                "text": "ACCEPTED SHARE demo | diff %.2f | %.2fx target" % (d, d / 8192)})
        self.miner = {
            "version": "demo", "status": "Mining", "mode": "stratum", "network": "mainnet", "worker": "demo-rig",
            "address": "sample data, not a real address", "endpoint": "pool.example.com:3333",
            "time": now, "uptime": now - self.began, "threads": 12, "threads_available": 24, "hashrate": rate,
            "hashrate_avg": 8890.0, "hashes": 8890.0 * (now - self.began), "accepted": self.accepted, "rejected": 1,
            "blocks_found": self.found, "best": self.top, "running": True, "light_mode": False, "events": list(self.events),
            "job": {"height": self.height, "network_difficulty": self.diff, "pool_difficulty": 8192,
                    "best": self.job_best, "age": now - self.job_start}}
        cores = [max(0, min(100, round((97 if i % 2 == 0 else 6) + rnd.gauss(0, 3)))) for i in range(24)]
        self.cpu_now = {"model": "Sample 12-core CPU", "temp": self.temp, "limit": 95, "load": load,
                        "cores": cores, "ghz": 4.2 + rnd.gauss(0, .03), "miner_load": load - 2}
        self.state = ("mining", "Mining", "")
        self.last_look = now
        self.record(now, self.miner, self.cpu_now, True)

    def look(self):
        with self.lock:
            self.tick(time.time(), POLL_SECONDS)


# ----------------------------------------------------------------- the page
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>KV5X miner</title><link rel="icon" href="data:,">
<style>
:root{color-scheme:dark;--page:#080c12;--card:#0f1620;--line:#1e2a39;--ink:#e8eff7;--soft:#90a2b6;
--hash:#00a3bf;--glow:#00dfff;--heat:#e76624;--net:#9887ef;--share:#0aac23;--good:#0aac23;--warn:#fbb315;--bad:#dc3c3d;--tip:#16202e;--tipline:#33465c;--up:#5fdc79;--down:#ff8b8b;--top:#ffb454}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:14px/1.45 ui-monospace,"Cascadia Mono","JetBrains Mono","DejaVu Sans Mono",Menlo,Consolas,monospace}
main{max-width:1240px;margin:auto;padding:18px 16px 32px;display:grid;gap:12px}
h1{font-size:17px;margin:0;color:var(--glow)}h2{font-size:14px;margin:0;font-weight:600}
.soft{color:var(--soft);font-size:12.5px}
header,.row{display:flex;flex-wrap:wrap;gap:8px 18px;align-items:center;justify-content:space-between}
.left{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px;min-width:0}
#state{display:inline-flex;gap:8px;align-items:center;font-weight:600}
#icon{width:20px;height:20px;border-radius:50%;display:grid;place-items:center;font-size:12px;font-weight:700;color:#08110a;background:var(--soft)}
.mining #icon{background:var(--good)}.wait #icon{background:var(--warn)}.bad #icon,.off #icon{background:var(--bad);color:#fff}
#notice{border-color:var(--warn)}
button{font:inherit;font-size:12.5px;padding:5px 11px;border:1px solid var(--line);background:none;color:var(--soft);border-radius:6px;cursor:pointer}
button[aria-pressed=true]{color:var(--ink);border-color:var(--hash)}
button:focus-visible{outline:2px solid var(--glow);outline-offset:2px}
.hero{display:grid;grid-template-columns:250px 1fr;gap:20px;align-items:stretch}
#rate{font-size:54px;font-weight:600;line-height:1.05;letter-spacing:-2px;margin:4px 0 12px}
#rate small{font-size:18px;color:var(--soft);letter-spacing:0;margin-left:8px}
dl{margin:0;display:grid;grid-template-columns:auto 1fr;gap:5px 14px}dt{color:var(--soft)}dd{margin:0;text-align:right;overflow-wrap:anywhere}
.g2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.cpu{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,1fr) minmax(0,1fr);gap:12px}
.dials{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin-top:8px}
.dial{text-align:center}.dial svg{width:100%;max-width:130px;display:block;margin:auto}
#cores{display:grid;gap:3px;grid-template-columns:repeat(auto-fill,minmax(16px,1fr));margin:12px 0 6px}
#cores i{height:16px;border-radius:3px;border:1px solid var(--line)}
.tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
.tile b{display:block;font-size:23px;font-weight:600;margin:2px 0}
.plot{position:relative;margin-top:8px;touch-action:pan-y}.plot svg{width:100%;height:100%;display:block;overflow:visible}
.tip{position:absolute;top:0;pointer-events:none;background:var(--tip);border:1px solid var(--tipline);border-radius:6px;padding:4px 8px;font-size:12.5px;white-space:nowrap;z-index:2}
.none{position:absolute;inset:0;display:grid;place-items:center;text-align:center;color:var(--soft)}
.key{display:inline-flex;gap:14px;flex-wrap:wrap}.key span::before{content:"";display:inline-block;margin-right:6px;vertical-align:middle}
.key .dot::before{width:8px;height:8px;border-radius:50%;background:var(--share)}.key .ln::before{width:16px;height:2px;background:var(--net)}
ul{list-style:none;margin:8px 0 0;padding:0;height:264px;overflow:auto}
li{display:grid;grid-template-columns:auto 1fr;gap:12px;padding:3px 0;overflow-wrap:anywhere}
li span:first-child{color:var(--soft)}li.accepted,li.block{color:var(--up)}li.rejected,li.error{color:var(--down)}li.best{color:var(--top)}li.block{font-weight:700}
footer{text-align:center;overflow-wrap:anywhere}
[hidden]{display:none!important}
@media(max-width:900px){.hero,.cpu,.g2{grid-template-columns:minmax(0,1fr)}.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}}
.pool{display:none}
/* ---- BlkShirtPool look: colors from the site's pool-theme.css, chart colors stepped so they can be told apart */
@font-face{font-family:Wordmark;src:url(theme/wordmark.ttf)} /* three letters of "Pirata One", renamed, SIL Open Font License 1.1 */
:root[data-look=pool]{--page:#0c0f12;--card:#161a1f;--line:#2e343c;--ink:#d8d4c8;--soft:#93a0ad;--hash:#1fa58c;--glow:#7e96a8;--heat:#cf6240;--net:#6f8fdc;--share:#b98a1f;
--good:#7ddb7d;--warn:#e0b33c;--bad:#d9685c;--tip:#0c0f12;--tipline:#5a6470;--up:#7ddb7d;--down:#e88a7f;--top:#e0b33c}
[data-look=pool] body{background:none}
[data-look=pool] body::before{content:"";position:fixed;inset:0;z-index:-1;background:linear-gradient(rgba(12,15,18,.45),rgba(12,15,18,.78)),url(theme/vault.webp) center/cover #0c0f12}
[data-look=pool] .pool{display:block}
[data-look=pool] #banner{display:flex;align-items:center;justify-content:center;gap:6px;padding:14px 0 18px}
#banner img{height:150px;filter:drop-shadow(0 12px 24px rgba(0,0,0,.55))}
#banner .word{font:64px/1 Wordmark,serif;letter-spacing:.1em;color:#c5cad0;text-shadow:0 0 16px rgba(127,216,196,.25)}#banner .word i{font-style:normal;color:#7e96a8}
#banner .badge{display:inline-block;margin:8px 0;padding:3px 11px;background:#a8543a;color:#fff;font-size:12px;font-weight:700;letter-spacing:.25em;border-radius:3px}
#banner .tag{color:#9fb3c3;font-size:13px;letter-spacing:.25em;text-transform:uppercase}
[data-look=pool] .sec{display:flex;align-items:center;gap:12px;margin-top:12px;color:#9fb3c3;font-size:12.5px;letter-spacing:.3em;text-transform:uppercase}
.sec::after{content:"";flex:1;height:1px;background:var(--line)}
[data-look=pool] .card{border-radius:0;box-shadow:0 8px 20px rgba(0,0,0,.35)}
[data-look=pool] button{border-radius:3px;text-transform:uppercase;letter-spacing:.08em;font-size:11.5px;background:rgba(22,26,31,.8)}
[data-look=pool] button[aria-pressed=true]{border-color:#a8543a;background:#a8543a;color:#fff}
[data-look=pool] h1{display:none}
[data-look=pool] h2,[data-look=pool] .tile>span:first-child{font-size:12px;font-weight:500;letter-spacing:.13em;text-transform:uppercase;color:var(--soft)}
[data-look=pool] #rate,[data-look=pool] .tile b{color:#a9c0d1}
[data-look=pool] footer{color:#a7b2bd}
@media(max-width:900px){#banner img{height:104px}#banner .word{font-size:46px}#banner .tag{font-size:11px;letter-spacing:.15em}}
</style>
<script>{let l=new URLSearchParams(location.search).get("look");try{l=l||localStorage.kv5look}catch(e){}document.documentElement.dataset.look=l=="pool"?"pool":"dark"}</script></head><body><main>
<div class="pool" id="banner"><img src="theme/shield.svg" alt=""><div><div class="word" aria-label="KV5">KV<i>5</i></div><div class="badge">MINER</div><div class="tag">BlkShirtPool</div></div></div>
<header><div class="left"><h1>KV5X</h1><span id="state"><span id="icon">…</span><span id="title">Connecting</span></span><span class="soft" id="worker"></span></div>
<div class="left"><span class="soft" id="live"></span><span><button data-h="1">1 hour</button> <button data-h="6">6 hours</button> <button data-h="24">24 hours</button></span><button id="look"></button></div></header>
<div class="card" id="notice" hidden></div>
<div class="pool sec">Your miner</div>
<section class="card hero"><div><div class="soft">Hashrate</div><div id="rate">--</div><dl id="mine"></dl></div><div><h2>Hashrate over time</h2><div class="plot" id="p-rate" style="height:230px"></div></div></section>
<section class="cpu"><div class="card"><div class="row"><h2>CPU</h2><button id="unit"></button></div><div class="dials"><div class="dial" id="d-temp"></div><div class="dial" id="d-load"></div><div class="dial" id="d-thr"></div></div>
<div id="cores" role="img"></div><div class="soft" id="cpuinfo"></div></div>
<div class="card"><h2>CPU temperature</h2><div class="plot" id="p-temp" style="height:215px"></div></div>
<div class="card"><h2>CPU usage</h2><div class="plot" id="p-load" style="height:215px"></div></div></section>
<div class="pool sec">KV5 network</div>
<section class="tiles"><div class="card tile"><span class="soft">Network block</span><b id="height">--</b><span class="soft" id="jobage"></span></div>
<div class="card tile"><span class="soft">Network hashrate</span><b id="nethash">--</b><span class="soft">estimated from difficulty</span></div>
<div class="card tile"><span class="soft">Your part of the network</span><b id="part">--</b><span class="soft" id="eta"></span></div>
<div class="card tile"><span class="soft">Blocks found</span><b id="found">--</b><span class="soft">accepted since the miner started</span></div></section>
<section class="g2"><div class="card"><h2>Network difficulty</h2><div class="plot" id="p-diff" style="height:200px"></div></div>
<div class="card"><h2>Time each block took</h2><div class="plot" id="p-blocks" style="height:200px"></div></div></section>
<section class="g2"><div class="card"><div class="row"><h2>How close you came to a block</h2><span class="soft key"><span class="dot">your best try</span><span class="ln">needed for a block</span></span></div><div class="plot" id="p-luck" style="height:250px"></div></div>
<div class="card"><h2>Recent events</h2><ul id="events" tabindex="0"></ul></div></section>
<footer class="soft" id="foot"></footer>
</main><script>
const $=id=>document.getElementById(id),NS="http://www.w3.org/2000/svg";let hours=1,data=null,lastOk=0,busy=false;
let fahr=false;try{fahr=localStorage.kv5unit=="F"}catch(e){}
const num=n=>{if(n==null)return"--";const u=["","K","M","G","T","P","E"];let i=0;while(n>=999.95&&i<6){n/=1000;i++}return(i?n.toFixed(2):String(Math.round(n)))+u[i]};
const hs=n=>n==null?"--":num(n).replace(/([KMGTPE]?)$/," $1H/s");
const axisNum=n=>{const u=["","K","M","G","T","P","E"];let i=0;while(n>=1000&&i<6){n/=1000;i++}return+n.toFixed(2)+u[i]};
const dur=s=>s==null||!isFinite(s)?"--":s<90?Math.round(s)+" sec":s<5400?Math.round(s/60)+" min":s<172800?(s/3600).toFixed(1)+" hours":s<63072000?(s/86400).toFixed(1)+" days":num(s/31536000)+" years";
const deg=c=>fahr?c*9/5+32:c,degs=c=>c==null?"--":Math.round(deg(c))+(fahr?"°F":"°C"),pct=n=>n==null?"--":Math.round(n)+"%";
const clock=(t,s)=>new Date(t*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit",...(s?{second:"2-digit"}:{})});
// textContent only: nothing from the miner is ever treated as HTML
const put=(id,v)=>{$(id).textContent=v};
const list=(id,rows)=>$(id).replaceChildren(...rows.flatMap(([k,v])=>{const a=document.createElement("dt"),b=document.createElement("dd");a.textContent=k;b.textContent=v??"--";return[a,b]}));
const el=(p,n,a,txt)=>{const e=document.createElementNS(NS,n);for(const k in a)e.setAttribute(k,a[k]);if(txt!=null)e.textContent=txt;p.append(e);return e};

// ---- arc gauge: fill 0..1, colour carries severity, the words say it too
function dial(id,fill,big,small,color){const s=document.createElementNS(NS,"svg");s.setAttribute("viewBox","0 0 120 116");s.setAttribute("role","img");s.setAttribute("aria-label",small+" "+big);
 const r=48,at=f=>{const a=(135+270*f)*Math.PI/180;return(60+r*Math.cos(a)).toFixed(2)+" "+(56+r*Math.sin(a)).toFixed(2)},arc=f=>`M${at(0)}A${r} ${r} 0 ${270*f>180?1:0} 1 ${at(f)}`;
 el(s,"path",{d:arc(1),fill:"none",stroke:color,"stroke-opacity":.18,"stroke-width":9,"stroke-linecap":"round"});
 if(fill>0)el(s,"path",{d:arc(Math.min(1,fill)),fill:"none",stroke:color,"stroke-width":9,"stroke-linecap":"round"});
 el(s,"text",{x:60,y:62,"text-anchor":"middle","font-size":big.length>5?17:22,"font-weight":600,fill:"var(--ink)"},big);
 el(s,"text",{x:60,y:112,"text-anchor":"middle","font-size":11.5,fill:"var(--soft)"},small);$(id).replaceChildren(s)}

// ---- time charts. Hovering one shows the same moment on all of them
const charts={};
// left edge of the graphs: the chosen range, or less while there is little history
const from=()=>Math.max(data.now-hours*3600,Math.min(data.now-600,data.graph.length?data.graph[0][0]-data.step/2:0));
function frame(id,empty){const box=$(id),W=box.clientWidth,H=box.clientHeight;box.replaceChildren();delete charts[id];
 if(empty){const n=document.createElement("div");n.className="none";n.textContent=empty;box.append(n);return null}
 const svg=document.createElementNS(NS,"svg");svg.setAttribute("viewBox",`0 0 ${W} ${H}`);svg.setAttribute("role","img");box.append(svg);
 const tip=document.createElement("div");tip.className="tip";tip.hidden=true;box.append(tip);return{box,svg,tip,W,H,L:54,R:8,T:8,B:22}}
function scaleTo(lo,hi,n){const raw=(hi-lo)/n||1,p=10**Math.floor(Math.log10(raw)),st=p*[1,2,2.5,5,10].find(k=>p*k>=raw*.999),a=Math.floor(lo/st+1e-9)*st,out=[];for(let v=a;v<hi+st*.999;v+=st)out.push(v);return out}
function axes(c,ticks,y,label,t0,t1){for(const v of ticks){el(c.svg,"line",{x1:c.L,x2:c.W-c.R,y1:y(v),y2:y(v),stroke:"var(--line)"});el(c.svg,"text",{x:c.L-7,y:y(v)+4,"text-anchor":"end","font-size":11,fill:"var(--soft)"},label(v))}
 const n=c.W>560?4:2;for(let i=0;i<=n;i++)el(c.svg,"text",{x:c.L+(c.W-c.L-c.R)*i/n,y:c.H-4,"font-size":11,fill:"var(--soft)","text-anchor":i==0?"start":i==n?"end":"middle"},clock(t0+(t1-t0)*i/n))}
function hover(id,c,pts,X,Y,say,color){const line=el(c.svg,"line",{y1:c.T,y2:c.H-c.B,stroke:"var(--soft)",visibility:"hidden"}),dot=el(c.svg,"circle",{r:4,fill:color,stroke:"var(--card)","stroke-width":2,visibility:"hidden"});
 charts[id]={clear(){c.tip.hidden=true;line.setAttribute("visibility","hidden");dot.setAttribute("visibility","hidden")},
  show(t){const p=pts.reduce((a,b)=>Math.abs(b[0]-t)<Math.abs(a[0]-t)?b:a);if(Math.abs(p[0]-t)>data.step*4)return this.clear();const x=X(p[0]);line.setAttribute("x1",x);line.setAttribute("x2",x);dot.setAttribute("cx",x);dot.setAttribute("cy",Y(p));line.setAttribute("visibility","visible");dot.setAttribute("visibility","visible");
   c.tip.textContent=say(p)+", "+clock(p[0]);c.tip.hidden=false;c.tip.style.left=Math.max(0,Math.min(x+10,c.W-c.tip.offsetWidth))+"px"}};
 c.box.onpointermove=e=>{const px=e.clientX-c.box.getBoundingClientRect().left,t=from()+(data.now-from())*(px-c.L)/(c.W-c.L-c.R);for(const k in charts)charts[k].show(t)};
 c.box.onpointerleave=()=>{for(const k in charts)charts[k].clear()}}
function timeChart(id,col,color,o){const conv=o.conv||(v=>v),pts=data.graph.map(g=>[g[0],g[col]==null?null:conv(g[col])]),good=pts.filter(p=>p[1]!=null&&(!o.skipZero||p[1]>0));
 const c=frame(id,good.length<2?o.empty:"");if(!c)return;c.svg.setAttribute("aria-label",o.name);
 const vals=good.map(p=>p[1]),hiV=Math.max(...vals),loV=Math.min(...vals),pad=Math.max((hiV-loV)*.15,hiV*.01),ticks=o.fixed||(o.zero?scaleTo(0,hiV,3):scaleTo(Math.max(0,Math.min(loV-pad,(hiV+loV-(o.span||0))/2)),Math.max(hiV+pad,(hiV+loV+(o.span||0))/2),3));
 const lo=ticks[0],hi=ticks[ticks.length-1],t1=data.now,t0=from(),X=t=>c.L+(c.W-c.L-c.R)*(t-t0)/(t1-t0),Y=v=>c.T+(c.H-c.T-c.B)*(1-(v-lo)/(hi-lo));
 axes(c,ticks,Y,o.axis,t0,t1);
 const grad=el(el(c.svg,"defs",{}),"linearGradient",{id:id+"g",x1:0,x2:0,y1:0,y2:1});el(grad,"stop",{offset:0,"stop-color":color,"stop-opacity":.38});el(grad,"stop",{offset:1,"stop-color":color,"stop-opacity":.02});
 const runs=[];let run=null;for(const p of pts){if(p[1]==null){run=null;continue}if(!run||p[0]-run[run.length-1][0]>data.step*2.5)runs.push(run=[]);run.push(p)}
 for(const r of runs){const d=r.map(p=>X(p[0]).toFixed(1)+" "+Y(p[1]).toFixed(1)).join("L"),b=Y(lo);if(r.length>1&&lo==0)el(c.svg,"path",{d:`M${X(r[0][0]).toFixed(1)} ${b}L${d}L${X(r[r.length-1][0]).toFixed(1)} ${b}Z`,fill:`url(#${id}g)`});el(c.svg,"path",{d:"M"+d+(r.length>1?"":"h.1"),fill:"none",stroke:color,"stroke-width":2,"stroke-linejoin":"round","stroke-linecap":"round"})}
 hover(id,c,pts.filter(p=>p[1]!=null),X,p=>Y(p[1]),p=>o.say(p[1]),color)}

// ---- best share per slot against the difficulty a block needs (each step up is 10x)
function luck(){const pts=data.graph.filter(g=>g[5]),need=data.graph.filter(g=>g[4]);const c=frame("p-luck",pts.length&&need.length?"":"Your best tries show up here");if(!c)return;c.svg.setAttribute("aria-label","Best share in each time slot compared with the network difficulty");
 const all=[...pts.map(g=>g[5]),...need.map(g=>g[4])],lo=Math.floor(Math.log10(Math.min(...all))),hi=Math.ceil(Math.log10(Math.max(...all))+.05),ticks=[];for(let i=lo;i<=hi;i++)ticks.push(10**i);
 const t1=data.now,t0=from(),X=t=>c.L+(c.W-c.L-c.R)*(t-t0)/(t1-t0),Y=v=>c.T+(c.H-c.T-c.B)*(1-(Math.log10(v)-lo)/(hi-lo));axes(c,ticks,Y,axisNum,t0,t1);
 let d="",prev=null;for(const g of need){d+=(!prev||g[0]-prev>data.step*2.5?"M":"L")+X(g[0]).toFixed(1)+" "+Y(g[4]).toFixed(1);prev=g[0]}el(c.svg,"path",{d,fill:"none",stroke:"var(--net)","stroke-width":2});
 const now={};for(const g of need)now[g[0]]=g[4];
 for(const g of pts){const hit=now[g[0]]&&g[5]>=now[g[0]];el(c.svg,"circle",{cx:X(g[0]),cy:Y(g[5]),r:hit?6:3,fill:"var(--share)","fill-opacity":hit?1:.75,stroke:hit?"var(--ink)":"none","stroke-width":2})}
 hover("p-luck",c,pts,X,g=>Y(g[5]),g=>"best try "+num(g[5])+(now[g[0]]?g[5]>=now[g[0]]?", enough for a block":", "+(100*g[5]/now[g[0]]).toPrecision(2)*1+"% of a block":""),"var(--share)")}

// ---- one bar per block, newest on the right
function blocks(){const b=data.blocks.filter(x=>x[3]!=null).slice(-40),goal=data.block_seconds,c=frame("p-blocks",b.length<2?"Bars appear as new blocks arrive":"");if(!c)return;c.svg.setAttribute("aria-label","Seconds each recent block took");
 const most=Math.max(goal*1.5,...b.map(x=>x[3])),st=[30,60,120,300,600,1200,3600,7200].find(k=>most/k<=4)||Math.ceil(most/14400)*3600,ticks=[...Array(Math.ceil(most/st)+1).keys()].map(i=>i*st),hi=ticks[ticks.length-1],Y=v=>c.T+(c.H-c.T-c.B)*(1-v/hi),slot=(c.W-c.L-c.R)/Math.max(b.length,12),w=Math.min(24,slot-2),X=i=>c.W-c.R-(b.length-i)*slot+(slot-w)/2;
 for(const v of ticks){el(c.svg,"line",{x1:c.L,x2:c.W-c.R,y1:Y(v),y2:Y(v),stroke:"var(--line)"});el(c.svg,"text",{x:c.L-7,y:Y(v)+4,"text-anchor":"end","font-size":11,fill:"var(--soft)"},v>=3600?+(v/3600).toFixed(1)+"h":v>=60?+(v/60).toFixed(1)+"m":v+"s")}
 b.forEach((x,i)=>{const y=Math.min(Y(x[3]),Y(0)-1),r=Math.min(3,w/2,Y(0)-y);el(c.svg,"path",{d:`M${X(i)} ${Y(0)}V${y+r}q0 ${-r} ${r} ${-r}h${w-2*r}q${r} 0 ${r} ${r}V${Y(0)}Z`,fill:"var(--net)"})});
 el(c.svg,"line",{x1:c.L,x2:c.W-c.R,y1:Y(goal),y2:Y(goal),stroke:"var(--ink)","stroke-dasharray":"5 4"});
 el(c.svg,"text",{x:c.L,y:c.H-4,"font-size":11,fill:"var(--soft)"},`Dashed line: ${goal} s goal`);el(c.svg,"text",{x:c.W-c.R,y:c.H-4,"text-anchor":"end","font-size":11,fill:"var(--soft)"},"newest: "+b[b.length-1][0].toLocaleString());
 c.box.onpointermove=e=>{const i=Math.floor((e.clientX-c.box.getBoundingClientRect().left-(c.W-c.R-b.length*slot))/slot);if(!b[i]){c.tip.hidden=true;return}c.tip.textContent=`Block ${b[i][0].toLocaleString()}: ${dur(b[i][3])}, difficulty ${num(b[i][2])}`;c.tip.hidden=false;c.tip.style.left=Math.max(0,Math.min(X(i)+w+6,c.W-c.tip.offsetWidth))+"px"};c.box.onpointerleave=()=>{c.tip.hidden=true}}

function draw(){const m=data.miner,cpu=data.cpu,[code,title,detail]=data.state,on=m&&code!="off",j=on?m.job:{},rate=on?m.hashrate:null,pool=m&&m.mode=="stratum";
 $("state").className=code;put("icon",{mining:"✓",wait:"…",bad:"!",off:"×"}[code]);put("title",title);put("worker",on?[m.worker,m.uptime!=null&&"up "+dur(m.uptime)].filter(Boolean).join(", "):"");
 const note=data.demo?"Sample data. These numbers are made up, and no miner is connected.":detail;$("notice").hidden=!note;put("notice",note);
 document.title=(rate?hs(rate):title)+" - KV5X";
 const p=hs(rate).split(" ");put("rate",p[0]);if(p[1]){const s=document.createElement("small");s.textContent=p[1];$("rate").append(s)}
 list("mine",on?[["Session average",hs(m.hashrate_avg)],["Total hashes",num(m.hashes)],...(pool?[["Accepted shares",(m.accepted??0).toLocaleString()]]:[]),["Rejected",(m.rejected??0).toLocaleString()],["Best try",num(m.best)],["Per thread",m.threads&&rate?hs(rate/m.threads):"--"]]:[]);
 const lim=cpu.limit||95,f=cpu.temp==null?0:cpu.temp/lim,hot=f>=.94?["var(--bad)","Too hot"]:f>=.84?["var(--warn)","Warm"]:["var(--good)","Good"];
 dial("d-temp",f,degs(cpu.temp),cpu.temp==null?"No sensor":hot[1],hot[0]);dial("d-load",(cpu.load||0)/100,pct(cpu.load),"CPU usage","var(--hash)");
 const ta=on&&m.threads_available||cpu.cores.length;dial("d-thr",on&&ta?m.threads/ta:0,on?m.threads+(ta?"/"+ta:""):"--","Threads mining","var(--hash)");
 $("cores").replaceChildren(...cpu.cores.map((v,i)=>{const e=document.createElement("i");e.style.background=`color-mix(in srgb,var(--hash) ${v}%,var(--card))`;e.title=`Thread ${i}: ${v}% busy`;return e}));{const n=cpu.cores.length;$("cores").style.gridTemplateColumns=`repeat(${Math.ceil(n/Math.ceil(n/16))||1},1fr)`}$("cores").setAttribute("aria-label","Load on each CPU thread: "+cpu.cores.map(v=>v+"%").join(", "));
 put("cpuinfo",[cpu.cores.length&&"One square per thread, brighter is busier",cpu.model,cpu.ghz&&cpu.ghz.toFixed(2)+" GHz",cpu.miner_load!=null&&"Miner uses "+pct(cpu.miner_load)].filter(Boolean).join(". ")+".");put("unit",fahr?"Show °C":"Show °F");
 const nh=j.network_difficulty?j.network_difficulty/data.block_seconds:null;put("height",j.height?j.height.toLocaleString():"--");put("jobage",j.age!=null?"current job is "+dur(j.age)+" old":"");put("nethash",hs(nh));
 put("part",nh&&rate?(p=>p>100?"over 100%":p<.01?"under 0.01%":p.toFixed(p<1?2:1)+"%")(100*rate/nh):"--");put("eta",nh&&rate?"a block about every "+dur(j.network_difficulty/rate)+" on average":"");put("found",on?m.blocks_found??0:"--");
 $("events").replaceChildren(...(m?m.events:[]).slice().reverse().map(e=>{const li=document.createElement("li"),a=document.createElement("span"),b=document.createElement("span");li.className=e.type;a.textContent=clock(e.time,1);b.textContent=e.text;li.append(a,b);return li}));
 put("foot",on?[pool?"Pool "+m.endpoint:m.mode=="rpc"?"Own node "+m.endpoint:m.mode,m.network,m.light_mode?"light memory":"full dataset","KV5X "+m.version,"pays to "+m.address].join("  |  "):"");
 timeChart("p-rate",1,"var(--hash)",{name:"Hashrate over time",zero:1,skipZero:1,axis:axisNum,say:hs,empty:"The graph starts once the miner is hashing"});
 timeChart("p-temp",2,"var(--heat)",{name:"CPU temperature over time",conv:deg,span:fahr?30:16,axis:v=>+v.toFixed(1)+"°",say:v=>Math.round(v)+(fahr?"°F":"°C"),empty:"No CPU temperature sensor found"});
 timeChart("p-load",3,"var(--hash)",{name:"CPU usage over time",fixed:[0,25,50,75,100],axis:v=>v+"%",say:pct,empty:"Collecting CPU usage"});
 timeChart("p-diff",4,"var(--net)",{name:"Network difficulty over time",axis:axisNum,say:num,empty:"Appears once the miner has a job"});blocks();luck()}
async function load(){if(busy)return;busy=true;try{const r=await fetch("api/data?hours="+hours,{cache:"no-store",signal:AbortSignal.timeout(8000)});if(!r.ok)throw 0;const d=await r.json();lastOk=Date.now();data=d;if(![...document.querySelectorAll(".tip")].some(t=>!t.hidden))draw()}catch(e){if(e instanceof TypeError)console.error(e)}busy=false;
 const old=(Date.now()-lastOk)/1000;put("live",!lastOk?"Can't reach the page's server":old<10?"live "+clock(data.now,1):"lost contact "+dur(old)+" ago, numbers are old")}
for(const b of document.querySelectorAll("button[data-h]")){b.setAttribute("aria-pressed",b.dataset.h==hours);b.onclick=()=>{hours=+b.dataset.h;for(const c of document.querySelectorAll("button[data-h]"))c.setAttribute("aria-pressed",c==b);load()}}
$("unit").onclick=()=>{fahr=!fahr;try{localStorage.kv5unit=fahr?"F":"C"}catch(e){}if(data)draw()};
const root=document.documentElement,named=()=>put("look",root.dataset.look=="pool"?"Dark look":"BlkShirtPool look");named();
$("look").onclick=()=>{root.dataset.look=root.dataset.look=="pool"?"dark":"pool";try{localStorage.kv5look=root.dataset.look}catch(e){}named();if(data)draw()};
onresize=()=>data&&draw();load();setInterval(load,2000);
</script></body></html>"""


# To use your own pictures in the BlkShirtPool look, put them in a folder named
# web-theme next to this file, then reload the page:
#   web-theme/shield.png   the logo at the top (about 300 pixels, clear background)
#   web-theme/vault.jpg    the background
# .png, .jpg and .webp all work. Without them, the built-in pictures are used.
PICTURE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}


def own_picture(path):
    """Your replacement for a built-in picture, or None."""
    name = os.path.splitext(os.path.basename(path))[0]
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web-theme", name)
    for ending, kind in PICTURE_TYPES.items():
        try:
            with open(base + ending, "rb") as f:
                return kind, f.read()
        except OSError:
            pass
    return None


def local_name(host):
    """True for an IP address or a home network name, False for a public website's name."""
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return bool(host) and ("." not in host or host.endswith((".ts.net", ".local", ".lan", ".home", ".home.arpa", ".internal")))


def make_handler(watcher, shared):
    class Handler(BaseHTTPRequestHandler):
        timeout = 20
        server_version, sys_version = "KV5X", ""

        # Only GET exists here. Nothing on this server can change the miner.
        def do_GET(self):
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
            if not (local_name(host) if shared else host in ("127.0.0.1", "localhost")):
                self.send_error(403)         # stops other websites reading this page through your browser
                return
            url = urlparse(self.path)
            if url.path == "/":
                body, kind = PAGE.encode(), "text/html; charset=utf-8"
            elif url.path == "/api/data":
                hours = RANGES.get(parse_qs(url.query).get("hours", ["1"])[0], 1)
                body, kind = json.dumps(watcher.snapshot(hours)).encode(), "application/json"
            elif url.path in THEME_FILES:
                # url.path is one of our own fixed names here, never free text
                kind, packed = THEME_FILES[url.path]
                own = own_picture(url.path) if kind.startswith("image/") else None
                kind, body = own or (kind, base64.b64decode(packed))
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache" if url.path in THEME_FILES else "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    return Handler


def tailscale_address():
    try:
        p = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10)
        return p.stdout.split()[0] if p.returncode == 0 and p.stdout.split() else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="View-only web page for the KV5X miner")
    ap.add_argument("--stats", default=os.path.join(here, "kv5x-stats.json"), help="the miner's stats file")
    ap.add_argument("--port", type=int, default=8055)
    ap.add_argument("--tailscale", action="store_true", help="also listen on this computer's Tailscale address")
    ap.add_argument("--bind", metavar="IP", help="also listen on this address, for example 192.168.1.20")
    ap.add_argument("--demo", action="store_true", help="show made-up numbers")
    a = ap.parse_args()

    addresses = ["127.0.0.1"]                # this computer only, unless you ask for more
    if a.tailscale:
        ip = tailscale_address()
        if not ip:
            sys.exit("Error: no Tailscale address found. Is Tailscale running?")
        addresses.append(ip)
    if a.bind:
        addresses.append(a.bind)
    shared = len(addresses) > 1              # other devices may also use this computer's name

    history = os.path.join(os.path.dirname(os.path.abspath(a.stats)), "kv5-web-history.jsonl")
    watcher = Demo() if a.demo else Watcher(a.stats, history)
    servers = []
    for ip in dict.fromkeys(addresses):      # dict.fromkeys drops repeats
        try:
            servers.append(ThreadingHTTPServer((ip, a.port), make_handler(watcher, shared)))
        except OSError as e:
            sys.exit("Error: can't use %s port %d: %s" % (ip, a.port, e.strerror))
        print("KV5 page: http://%s:%d" % (ip, a.port), flush=True)
    print("Press Ctrl+C to stop the page. The miner keeps running.", flush=True)
    watcher.start()
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print()


# ------------------------------------------- pictures for the BlkShirtPool look
# Packed as text so the page stays one file and works offline. Nothing to edit below.
THEME_FILES = {
    "/theme/wordmark.ttf": ("font/ttf", """
AAEAAAAPAIAAAwBwR0RFRgARAAUAAAY8AAAAFkdQT1MAFQAKAAAGVAAAAAxHU1VCbIp0hQAABmAAAAAYT1MvMoUZHQ4AAAF4AAAAYGNtYXAAxQ
DBAAAB7AAAAExnYXNwAAAAEAAABjQAAAAIZ2x5Zgjg/CAAAAJMAAABbmhlYWT7q8MuAAAA/AAAADZoaGVhBw4CMwAAATQAAAAkaG10eAajAB0A
AAHYAAAAFGxvY2EAiQD6AAACQAAAAAxtYXhwAE4AZQAAAVgAAAAgbmFtZTTvTG8AAAO8AAACVnBvc3T/uAAyAAAGFAAAACBwcmVwaAaMhQAAAj
gAAAAHAAEAAAABAEKzNVUFXw889QALA+gAAAAAzLe/mAAAAADMt7+Y/3v+6QOiA+4AAAAIAAIAAAAAAAAAAQAAA+7+6QAAA9T/e/9wA6IAAQAA
AAAAAAAAAAAAAAAAAAUAAQAAAAUAYgAHAAAAAAACAAAAAQABAAAAQAAAAAAAAAADAYkBkAAFAAACigJYAAAASwKKAlgAAAFeADIBVgAAAAAAAA
AAAAAAAIAAACcAAABKAAAAAAAAAABweXJzAEAAIABWA+7+6QAAA+4BFyAAAJMAAAAAAlIDGQAAACAAAgDcAAAAvgAAAa8AJgGq//YBrwABAAAA
AgAAAAMAAAAUAAMAAQAAABQABAA4AAAACgAIAAIAAgAgADUASwBW//8AAAAgADUASwBW////4f/N/7j/rgABAAAAAAAAAAAAALgB/4WwBI0AAA
AAAAAAAEMAiQC3AAEAJv/2AX0DGQAxAAATFRQzMjYzMhYdARQGIyIuAiM1Njc2MzIWMzI2PQE0IyIGIyImNRE0OwEyPwEXDgEjqhIEdAwYJeUR
BxIdFxQQGkAFDzcOChIZCG4HGSQbmD8KFzcHKhYClrgoNFY98RNdIj8qFAcOI3YQDtUtMEw3ARsTIAFSEx4AAf/2/+ABvwMDADAAAAEWBxQeAj
MVBiMiAjUHFRQWMxUHJzI3NjURNCc1Nx4BFREyNj0BNCYjNTcXIgcGFQF8Am4cLUQiXRkjdwUQGc0QFhQSKWUWJhpAEBnNEBYUEgG8BywVYWpQ
HjsBMjUCyyUgH1YgGhkzAgY9CBY5CSkR/tchEoIlIB9WIBoZMwABAAEAAAG5AwMAHQAANhYyNxE0JiM1NxciBwYVERQGIiY1ETQnNTceARURqh
wgHg8ZzRAWExPWPjcxbRYmbSIPAe8lIB9WIBoZM/3gCVReJAHtNwoWPQkpEv3HAAAAAAAIAGYAAwABBAkAAAD2AAAAAwABBAkAAQAYAPYAAwAB
BAkAAgAOAQ4AAwABBAkAAwBgARwAAwABBAkABAAYAPYAAwABBAkABQAaAXwAAwABBAkABgAmAZYAAwABBAkADgA0AbwAQwBvAHAAeQByAGkAZw
BoAHQAIAAoAGMAKQAgADIAMAAxADIALAAgAFIAbwBkAHIAaQBnAG8AIABGAHUAZQBuAHoAYQBsAGkAZABhACwAIABOAGkAYwBvAGwAYQBzACAA
TQBhAHMAcwBpACAAKAB3AHcAdwAuAHQAYQBpAHAALgBjAG8AbQAuAGEAcgAgAC8AIABhAGIAYwAuAHQAYQBpAHAALgBjAG8AbQAuAGEAcgApAC
wAIAB3AGkAdABoACAAUgBlAHMAZQByAHYAZQBkACAARgBvAG4AdAAgAE4AYQBtAGUAIAAnAFAAaQByAGEAdABhACcASwBWADUAIABXAG8AcgBk
AG0AYQByAGsAUgBlAGcAdQBsAGEAcgBLAFYANQAgAFcAbwByAGQAbQBhAHIAawAgADEALgAwADAAMQAsACAAbQBvAGQAaQBmAGkAZQBkACAAdA
BoAHIAZQBlAC0AbABlAHQAdABlAHIAIABzAHUAYgBzAGUAdABWAGUAcgBzAGkAbwBuACAAMQAuADAAMAAxAEsAVgA1AFcAbwByAGQAbQBhAHIA
awAtAFIAZQBnAHUAbABhAHIAaAB0AHQAcAA6AC8ALwBzAGMAcgBpAHAAdABzAC4AcwBpAGwALgBvAHIAZwAvAE8ARgBMAAAAAwAAAAAAAP+1AD
IAAAAAAAAAAAAAAAAAAAAAAAAAAAABAAH//wAPAAEAAAAMAAAAAAAAAAIAAQABAAQAAQAAAAEAAAAKAAoACgAAAAEAAAAKABYAFgABbGF0bgAI
AAAAAAAA
"""),
    "/theme/shield.svg": ("image/svg+xml", """
PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNDAgMjgwIj4KPGRlZnM+PGxpbmVhckdyYWRpZW
50IGlkPSJhIiB4MT0iMCIgeTE9IjAiIHgyPSIxIiB5Mj0iMSI+PHN0b3Agb2Zmc2V0PSIwIiBzdG9wLWNvbG9yPSIjOGI5YWE1Ii8+PHN0b3Ag
b2Zmc2V0PSIuNSIgc3RvcC1jb2xvcj0iIzQ2NTQ1ZiIvPjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzZkN2M4NyIvPjwvbGluZWFyR3
JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0iYiIgeDE9IjAiIHkxPSIwIiB4Mj0iMCIgeTI9IjEiPjxzdG9wIG9mZnNldD0iMCIgc3RvcC1j
b2xvcj0iIzJiM2E0NCIvPjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzEzMWIyMSIvPjwvbGluZWFyR3JhZGllbnQ+PC9kZWZzPgo8cG
F0aCBkPSJNMTIwIDhDMTUyIDMwIDE5MCAzOCAyMjYgMzhWMTI4QzIyNiAxOTYgMTg0IDI0NiAxMjAgMjcyQzU2IDI0NiAxNCAxOTYgMTQgMTI4
VjM4QzUwIDM4IDg4IDMwIDEyMCA4WiIgZmlsbD0idXJsKCNhKSIvPgo8cGF0aCBkPSJNMTIwIDI4QzE1MCA0NiAxODAgNTMgMjEwIDU0VjEyOE
MyMTAgMTg3IDE3NSAyMzAgMTIwIDI1NEM2NSAyMzAgMzAgMTg3IDMwIDEyOFY1NEM2MCA1MyA5MCA0NiAxMjAgMjhaIiBmaWxsPSJ1cmwoI2Ip
IiBzdHJva2U9IiMwYzEyMTYiIHN0cm9rZS13aWR0aD0iMiIvPgo8ZyBmaWxsPSJub25lIiBzdHJva2U9IiM3ZmQ4YzQiIHN0cm9rZS13aWR0aD
0iNyIgc3Ryb2tlLWxpbmVqb2luPSJyb3VuZCI+PHBhdGggZD0iTTEyMCA4MkwxNzIgMTEyVjE3MkwxMjAgMjAyTDY4IDE3MlYxMTJaIi8+PHBh
dGggZD0iTTY4IDExMkwxMjAgMTQyTDE3MiAxMTJNMTIwIDE0MlYyMDIiLz48L2c+CjxnIGZpbGw9IiNiOWM1Y2QiPjxjaXJjbGUgY3g9IjIyIi
BjeT0iNDYiIHI9IjQiLz48Y2lyY2xlIGN4PSIyMTgiIGN5PSI0NiIgcj0iNCIvPjxjaXJjbGUgY3g9IjIyIiBjeT0iMTI4IiByPSI0Ii8+PGNp
cmNsZSBjeD0iMjE4IiBjeT0iMTI4IiByPSI0Ii8+PGNpcmNsZSBjeD0iMTIwIiBjeT0iMTgiIHI9IjQiLz48Y2lyY2xlIGN4PSIxMjAiIGN5PS
IyNjMiIHI9IjQiLz48L2c+PC9zdmc+
"""),
    "/theme/vault.webp": ("image/webp", """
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
09SbDEwTVndFtUDo/5FCk1gAA=
"""),
}


if __name__ == "__main__":
    main()
