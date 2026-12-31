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
            "version": "demo", "status": "Mining", "mode": "pplns", "network": "mainnet", "worker": "demo-rig",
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
/* ---- BlkShirtPool look: the colors of blkshirtpool.com's front page */
@font-face{font-family:Wordmark;src:url(theme/wordmark.ttf)} /* letters of "Pirata One", renamed, SIL Open Font License 1.1 */
:root[data-look=pool]{--page:#0e0f0a;--card:#171810;--line:#3d2a1b;--ink:#e6d9b4;--soft:#a69f82;--hash:#d9581f;--glow:#e8d9ae;--heat:#e0a83a;--net:#7fa3b5;--share:#d8bd74;
--good:#6fb155;--warn:#e0a83a;--bad:#d8403c;--tip:#0e0f0a;--tipline:#8f3f17;--up:#83c268;--down:#ee7d73;--top:#e8c66a}
[data-look=pool] body{background:none}
[data-look=pool] body::before{content:"";position:fixed;inset:0;z-index:-1;background:url(theme/background.svg) center top/cover #0e0f0a}
[data-look=pool] .pool{display:block}
[data-look=pool] #banner{display:grid;justify-items:center;text-align:center;padding:10px 0 16px}
#banner img{width:210px;height:210px;object-fit:contain;filter:drop-shadow(0 0 26px rgba(196,72,29,.28))}
#banner .word{font:60px/1 Wordmark,serif;letter-spacing:.03em;margin-top:14px;color:#ead9ae;text-shadow:0 0 18px rgba(196,72,29,.35)}#banner .word i{font-style:normal;color:#c9501f}
#banner .tag{margin-top:10px;color:#a69f82;font-size:13px;letter-spacing:.3em;text-transform:uppercase}
[data-look=pool] .sec{display:flex;align-items:center;gap:14px;margin-top:14px;color:#ead9ae;font:25px/1.1 Wordmark,serif;letter-spacing:.03em}
.sec::after{content:"";flex:1;height:1px;background:#6b3216}
[data-look=pool] .card{position:relative;border-radius:0;border-color:#7d3817;background-image:radial-gradient(circle,#9a4319 2.6px,transparent 3.2px),radial-gradient(circle,#9a4319 2.6px,transparent 3.2px),radial-gradient(circle,#9a4319 2.6px,transparent 3.2px),radial-gradient(circle,#9a4319 2.6px,transparent 3.2px);
background-size:10px 10px;background-repeat:no-repeat;background-position:4px 4px,calc(100% - 4px) 4px,4px calc(100% - 4px),calc(100% - 4px) calc(100% - 4px);padding:18px 20px}
[data-look=pool] button{border-radius:0;border-color:#7d3817;text-transform:uppercase;letter-spacing:.08em;font-size:11.5px;background:#171810;color:#cfc29a}
[data-look=pool] button[aria-pressed=true]{border-color:#b4481a;background:#b4481a;color:#fff}
[data-look=pool] h1{display:none}
[data-look=pool] h2,[data-look=pool] .tile>span:first-child{font-size:12px;font-weight:500;letter-spacing:.13em;text-transform:uppercase;color:#e0703a}
[data-look=pool] #rate,[data-look=pool] .tile b{color:#f0e2bb}
[data-look=pool] #notice{border-color:var(--warn)}
@media(max-width:900px){#banner img{width:150px;height:150px}#banner .word{font-size:44px}#banner .tag{font-size:11px;letter-spacing:.15em}}
</style>
<script>{let l=new URLSearchParams(location.search).get("look");try{l=l||localStorage.kv5look}catch(e){}document.documentElement.dataset.look=l=="pool"?"pool":"dark"}</script></head><body><main>
<div class="pool" id="banner"><img src="theme/logo.webp" alt="Blackshirt Crypto"><div class="word">KV5 <i>Miner</i></div><div class="tag">blkshirtpool.com</div></div>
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

function draw(){const m=data.miner,cpu=data.cpu,[code,title,detail]=data.state,on=m&&code!="off",j=on?m.job:{},rate=on?m.hashrate:null,pool=m&&{solo:"Solo",pplns:"PPLNS",stratum:"Solo"}[m.mode];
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
 put("foot",on?[pool?pool+" pool "+m.endpoint:m.mode=="rpc"?"Own node "+m.endpoint:m.mode,m.network,m.light_mode?"light memory":"full dataset","KV5X "+m.version,"pays to "+m.address].join("  |  "):"");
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
#   web-theme/logo.png         the logo at the top (square, about 500 pixels, clear background)
#   web-theme/background.jpg   the background
# The 1.0.4 names shield and vault still work.
# .png, .jpg and .webp all work. Without them, the built-in pictures are used.
OLD_NAMES = {"logo": "shield", "background": "vault"}
PICTURE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}


def own_picture(path):
    """Your replacement for a built-in picture, or None."""
    name = os.path.splitext(os.path.basename(path))[0]
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web-theme")
    for base in (name, OLD_NAMES.get(name, name)):
        for ending, kind in PICTURE_TYPES.items():
            try:
                with open(os.path.join(folder, base + ending), "rb") as f:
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
AAEAAAAOAIAAAwBgR0RFRgARAEIAACCIAAAAFkdQT1PZuegKAAAgoAAAAIhHU1VCbIx0hQAAISgAAAAaT1MvMoQWfTIAAAFoAAAAYGNtYXAAygFf
AAAC0AAAAFRnYXNwAAAAEAAAIIAAAAAIZ2x5ZsGKmI8AAAOsAAAa9GhlYWQdd7O5AAAA7AAAADZoaGVhBjYBdAAAASQAAAAkaG10eGazA0oAAAHI
AAABCGxvY2HZeNMJAAADJAAAAIZtYXhwAEYAPQAAAUgAAAAgbmFtZSVfOXUAAB6gAAABwHBvc3T/uAAyAAAgYAAAACAAAQAAAAEAQjxX6o5fDzz1
CAsD6AAAAADMt7+YAAAAAOdbsJX/xv9MAn8DGQAAAAgAAgAAAAAAAAABAAAD7v7pAAACgf/G/8cCfwABAAAAAAAAAAAAAAAAAAAAQgABAAAAQgA8
AAMAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAAMBiQGQAAUAAAKKAlgAAABLAooCWAAAAV4AMgFWAAAAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAHB5
cnMAQAAgAHoD7v7pAAAD7gEXAAAAAQAAAAACUgMZAAAAIAACANwAAAC+AAABfQAeAN0AMgGvADIA8P/1AYMACAGaAAMBkQABAa8AJgGvADIBcgAK
Aa8AMgGvADIBr//2AaUACQGUADIBrwAJAZQAMgFf//YBpQAyAa7/9gDc//YA3P/SAar/9gFwAAkCgP/2Aa7/9gGvADIBpf/2Aa8AMgGw//YBqQAm
AW3/xgGuAAEBrwABAoEAAQHIABYBjP/aAXIACgGaAB4BrgAKAZQAMgGuADIBqQAyAUD/9QGvADIBrgAKANwACQDc/9IBrgAKANwACQKAAAEBrgAB
Aa8AMgGuAAIBrwAyAXwAAQGVACEA3AAJAa4AAQGuAAECgQABAbQADAGvAAIBcgAKAAAAAgAAAAMAAAAUAAMAAQAAABQABABAAAAADAAIAAIABAAg
AC4AOQBaAHr//wAAACAALQAwAEEAYf///+H/1f/U/83/xwABAAAAAAAAAAAAAAAAAAAAAAAAABAAJgBaAIAAwAEPAUMBhgG4AdoCGAJKAoQCxALy
AyADVAOGA7sD/gQkBEsEkQS4BQ0FSQVtBaQF0wYXBmUGkwbQBv4HRQeKB8AH7AgrCGAIjAjLCPsJNAlnCaMJ0AoECkoKZwq5CvMLFwtRC4ULtQwE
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
MhcWFREUBiMiJwYiJjURNCc1NxYWFREUMzI3NhYyNxE0JicRAQQxbAEJLgUCdgEUGC7WGi8fbjo3MW0WJjsPEHkZLBQqLwGnNwoWPCcWAjsYLk3+
tglUPj5VJAEuNwoWPQkpEf7LXwYvNwkBGDQjAf7eAAEADAAAAbgCOwArAAATNTczFzc1NCYnJzU3MhYVFRQHFxYzFQcjJwcVFBYXFxUHIiY1NTQ3
Jy4CDGgcdRkUCgtgCDR0ZQ0pbRx+GxQKC2AINHdOBxcSAegVPewMTx0hAwIWOS0UnBAqvBUWPf0NXh0hAgMWOS0UqxAsnw8QAgAAAQAC/0wBfQI7
ACYAAAERFAYGIyImJyc1MzI2NwYjIiY1ETQnNTcWFhURFBYzETQnNTcWFgF9REwOGVQeHSInZCFxER8xMW0WJiwuKWUWJgH3/nMmjWseDw8eWUo1
TzEBEzcKFj0JKRL+8UYvATQ9CBY5CSkAAAEACgAAAWgCUgAbAAA3MjczFwYGIyEmNRMjIgcjJzY2MzMyNzMWFhUD1D0IFjkMJhL++hTrVz0IFjkM
JhKGPQgWDivjYiFSEx49IgFwIVITHiETZQr+kgAAAAYATgADAAEECQAAAPYAAAADAAEECQABABwA9gADAAEECQACAA4BEgADAAEECQADACgBIAAD
AAEECQAEABwA9gADAAEECQAGACoBSABDAG8AcAB5AHIAaQBnAGgAdAAgACgAYwApACAAMgAwADEAMgAsACAAUgBvAGQAcgBpAGcAbwAgAEYAdQBl
AG4AegBhAGwAaQBkAGEALAAgAE4AaQBjAG8AbABhAHMAIABNAGEAcwBzAGkAIAAoAHcAdwB3AC4AdABhAGkAcAAuAGMAbwBtAC4AYQByACAALwAg
AGEAYgBjAC4AdABhAGkAcAAuAGMAbwBtAC4AYQByACkALAAgAHcAaQB0AGgAIABSAGUAcwBlAHIAdgBlAGQAIABGAG8AbgB0ACAATgBhAG0AZQAg
ACcAUABpAHIAYQB0AGEAJwBLAFYANQBYACAATABlAHQAdABlAHIAaQBuAGcAUgBlAGcAdQBsAGEAcgBLAFYANQBYACAATABlAHQAdABlAHIAaQBu
AGcAIAAxAC4AMAAuADUASwBWADUAWABMAGUAdAB0AGUAcgBpAG4AZwAtAFIAZQBnAHUAbABhAHIAAwAAAAAAAP+1ADIAAAAAAAAAAAAAAAAAAAAA
AAAAAAABAAH//wAPAAEAAAAMAAAAAAAAAAIAAQABAEEAAQAAAAEAAAAKAB4ALAABbGF0bgAIAAQAAAAA//8AAQAAAAFrZXJuAAgAAAABAAAAAQAE
AAIAAAABAAgAAQAUAAQAAAAFACIAKAAyAEQASgABAAUAKwAsAC0AOQA9AAEAKAAUAAIAKP/OADb/7AAEACj/sAAs/9sANv/UADz/7AABACj/xAAB
ACj/9gABAAAACgAWABgAAWxhdG4ACAAAAAAAAAAAAAA=
"""),
    "/theme/logo.webp": ("image/webp", """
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
HKodg1jUpGAAAAAA
"""),
    "/theme/background.svg": ("image/svg+xml", """
PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAxNjAwIDEwMDAiIHByZXNlcnZlQXNwZWN0UmF0aW89
InhNaWRZTWluIHNsaWNlIj48ZGVmcz48cmFkaWFsR3JhZGllbnQgaWQ9ImEiIGN4PSIuMzUiIGN5PSIuMzUiIHI9Ii44Ij48c3RvcCBvZmZzZXQ9
IjAiIHN0b3AtY29sb3I9IiMyZTJmMjciLz48c3RvcCBvZmZzZXQ9IjEiIHN0b3AtY29sb3I9IiMxNDE1MGYiLz48L3JhZGlhbEdyYWRpZW50Pjxy
YWRpYWxHcmFkaWVudCBpZD0iYiIgY3g9Ii40IiBjeT0iLjQiIHI9Ii44Ij48c3RvcCBvZmZzZXQ9IjAiIHN0b3AtY29sb3I9IiM0NTIyMGYiLz48
c3RvcCBvZmZzZXQ9IjEiIHN0b3AtY29sb3I9IiMxYTBmMDgiLz48L3JhZGlhbEdyYWRpZW50PjwvZGVmcz48cmVjdCB3aWR0aD0iMTYwMCIgaGVp
Z2h0PSIxMDAwIiBmaWxsPSIjMGUwZjBhIi8+PGNpcmNsZSBjeD0iMjEwIiBjeT0iMTkwIiByPSIxMjgiIGZpbGw9InVybCgjYSkiLz48Y2lyY2xl
IGN4PSIxMzk1IiBjeT0iMTYwIiByPSIxMDQiIGZpbGw9InVybCgjYikiLz48Y2lyY2xlIGN4PSI5NSIgY3k9IjU2MCIgcj0iNTQiIGZpbGw9InVy
bCgjYSkiLz48ZyBmaWxsPSIjZDljZmFlIj48Y2lyY2xlIGN4PSIxMjc1IiBjeT0iMjYxIiByPSIwLjkiIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xl
IGN4PSI5NTMiIGN5PSI3OTQiIHI9IjAuNyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjMyMSIgY3k9IjExNSIgcj0iMC45IiBvcGFjaXR5
PSIwLjgiLz48Y2lyY2xlIGN4PSI1MDQiIGN5PSIzODkiIHI9IjAuNyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iMjYiIGN5PSI3NDgiIHI9
IjAuNyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iNTcyIiBjeT0iMTg2IiByPSIxLjMiIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUgY3g9IjE1
NjAiIGN5PSI4MTYiIHI9IjAuNyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iMTI2NSIgY3k9IjYzMiIgcj0iMS4zIiBvcGFjaXR5PSIwLjQi
Lz48Y2lyY2xlIGN4PSIyNzAiIGN5PSIxIiByPSIwLjciIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUgY3g9IjE1ODQiIGN5PSIyMjAiIHI9IjAuNyIg
b3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iNTkyIiBjeT0iMzIxIiByPSIwLjciIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUgY3g9IjM3MiIgY3k9
Ijk2MyIgcj0iMC43IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSI2MTEiIGN5PSIyMiIgcj0iMC45IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xl
IGN4PSIzMzkiIGN5PSI5NTgiIHI9IjAuNyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iMTMzIiBjeT0iMzM5IiByPSIwLjkiIG9wYWNpdHk9
IjAuMjUiLz48Y2lyY2xlIGN4PSIxMjIwIiBjeT0iNjk0IiByPSIwLjkiIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xlIGN4PSI2MzQiIGN5PSIzNjMi
IHI9IjAuOSIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iMTQyNiIgY3k9IjMyMyIgcj0iMC43IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4
PSI5NjciIGN5PSI3MjEiIHI9IjAuNyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjUyNCIgY3k9Ijk5OCIgcj0iMC43IiBvcGFjaXR5PSIw
LjYiLz48Y2lyY2xlIGN4PSI4MjciIGN5PSIxOCIgcj0iMS4zIiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSI3NzAiIGN5PSI1OTIiIHI9IjAu
NyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iOTUiIGN5PSI3MjQiIHI9IjAuNyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iMjQzIiBj
eT0iNzczIiByPSIwLjciIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjcwNSIgY3k9IjUyNCIgcj0iMC45IiBvcGFjaXR5PSIwLjYiLz48Y2ly
Y2xlIGN4PSIxNTg4IiBjeT0iNDczIiByPSIwLjciIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjYwNSIgY3k9IjM3IiByPSIxLjMiIG9wYWNp
dHk9IjAuMjUiLz48Y2lyY2xlIGN4PSI0MjYiIGN5PSIzNDgiIHI9IjAuOSIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iNjk2IiBjeT0iMjgy
IiByPSIwLjciIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjE0MDQiIGN5PSIzMjQiIHI9IjAuOSIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBj
eD0iMTYwIiBjeT0iNjQxIiByPSIwLjciIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9Ijk5MCIgY3k9IjE2NSIgcj0iMC43IiBvcGFjaXR5PSIw
LjI1Ii8+PGNpcmNsZSBjeD0iMTIzMCIgY3k9IjU0NiIgcj0iMS4zIiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iNDg2IiBjeT0iNzU4IiBy
PSIwLjkiIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjkzMyIgY3k9IjY2NiIgcj0iMS4zIiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSIx
MTQiIGN5PSI5MzgiIHI9IjAuNyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iNjg0IiBjeT0iODU4IiByPSIwLjciIG9wYWNpdHk9IjAuNCIv
PjxjaXJjbGUgY3g9IjE0OTgiIGN5PSI1NzciIHI9IjAuNyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iMjE4IiBjeT0iMTcyIiByPSIxLjMi
IG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjMwNSIgY3k9IjYwIiByPSIxLjMiIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjI4OSIgY3k9
IjQ2NCIgcj0iMC43IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSI5OTkiIGN5PSI3MDUiIHI9IjAuOSIgb3BhY2l0eT0iMC44Ii8+PGNpcmNs
ZSBjeD0iNTYxIiBjeT0iMjk4IiByPSIxLjMiIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjMwMCIgY3k9IjExNSIgcj0iMS4zIiBvcGFjaXR5
PSIwLjQiLz48Y2lyY2xlIGN4PSIxMjg0IiBjeT0iOTU5IiByPSIxLjMiIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjM2OCIgY3k9IjkxIiBy
PSIxLjMiIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjEwNTUiIGN5PSI4MDAiIHI9IjAuOSIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9
IjE1ODYiIGN5PSIzNjQiIHI9IjAuNyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iNzQ0IiBjeT0iNTcyIiByPSIwLjkiIG9wYWNpdHk9IjAu
OCIvPjxjaXJjbGUgY3g9IjU0MiIgY3k9Ijc4OCIgcj0iMC45IiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSIxMzMwIiBjeT0iMTgyIiByPSIw
LjciIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjExMjAiIGN5PSI3OTIiIHI9IjAuOSIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iMTM3
NSIgY3k9IjI4MCIgcj0iMS4zIiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSIxMDI0IiBjeT0iNjYyIiByPSIwLjkiIG9wYWNpdHk9IjAuNiIv
PjxjaXJjbGUgY3g9IjU2MCIgY3k9IjY1OSIgcj0iMC45IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSI3MTYiIGN5PSI5NDQiIHI9IjAuNyIg
b3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iNzQ2IiBjeT0iOTc5IiByPSIwLjkiIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUgY3g9IjEwODQiIGN5
PSIxNzAiIHI9IjAuNyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iOTc3IiBjeT0iMjg5IiByPSIwLjciIG9wYWNpdHk9IjAuOCIvPjxjaXJj
bGUgY3g9IjM1MSIgY3k9IjYzMSIgcj0iMS4zIiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSIxMjc3IiBjeT0iNTY2IiByPSIwLjkiIG9wYWNp
dHk9IjAuMjUiLz48Y2lyY2xlIGN4PSI0MDAiIGN5PSIxNjMiIHI9IjEuMyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iNDQ4IiBjeT0iNzc3
IiByPSIwLjciIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xlIGN4PSI5NjUiIGN5PSIyMzEiIHI9IjAuNyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUg
Y3g9IjI3MyIgY3k9IjExMyIgcj0iMC45IiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSI5ODgiIGN5PSIxOTgiIHI9IjAuNyIgb3BhY2l0eT0i
MC44Ii8+PGNpcmNsZSBjeD0iOTUyIiBjeT0iMzU5IiByPSIxLjMiIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xlIGN4PSIxMjA4IiBjeT0iMjA5IiBy
PSIwLjciIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjEiIGN5PSIzNTgiIHI9IjEuMyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iODM5
IiBjeT0iODg3IiByPSIwLjciIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjczIiBjeT0iNTYzIiByPSIwLjkiIG9wYWNpdHk9IjAuMjUiLz48
Y2lyY2xlIGN4PSI2MDQiIGN5PSI1NTgiIHI9IjAuOSIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iNzIwIiBjeT0iODM4IiByPSIwLjciIG9w
YWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjgzOCIgY3k9IjgzMiIgcj0iMC45IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSIyOTEiIGN5PSIx
NjAiIHI9IjEuMyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iNDA3IiBjeT0iOTkxIiByPSIwLjciIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xl
IGN4PSI3MTkiIGN5PSI4NDAiIHI9IjAuNyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iMjIxIiBjeT0iMzMzIiByPSIwLjciIG9wYWNpdHk9
IjAuNiIvPjxjaXJjbGUgY3g9IjEyODkiIGN5PSI4OTciIHI9IjEuMyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iODg0IiBjeT0iMTAwMCIg
cj0iMC43IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSI1OTYiIGN5PSI0OTEiIHI9IjEuMyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0i
MzI1IiBjeT0iNjEwIiByPSIwLjkiIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjEwMTYiIGN5PSIyNTciIHI9IjEuMyIgb3BhY2l0eT0iMC4y
NSIvPjxjaXJjbGUgY3g9IjY1MyIgY3k9Ijk2NyIgcj0iMC45IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSI1ODYiIGN5PSIxNDYiIHI9IjEu
MyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjI0OSIgY3k9IjY3NSIgcj0iMS4zIiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSI2MDAi
IGN5PSI0MCIgcj0iMC43IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSIyNyIgY3k9IjQ5MSIgcj0iMC45IiBvcGFjaXR5PSIwLjQiLz48Y2ly
Y2xlIGN4PSI5NzEiIGN5PSI4MDAiIHI9IjAuNyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iMTAwMyIgY3k9IjI3NCIgcj0iMC43IiBvcGFj
aXR5PSIwLjYiLz48Y2lyY2xlIGN4PSI2MDAiIGN5PSI1MDQiIHI9IjEuMyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjMzIiBjeT0iNzc4
IiByPSIwLjciIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjU3OCIgY3k9IjU0NiIgcj0iMC45IiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4
PSIxNDk3IiBjeT0iNTQyIiByPSIwLjciIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjcxNiIgY3k9IjM2OSIgcj0iMC43IiBvcGFjaXR5PSIw
LjI1Ii8+PGNpcmNsZSBjeD0iNSIgY3k9IjI1OCIgcj0iMS4zIiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iMTQwNyIgY3k9IjU1OCIgcj0i
MC43IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iODc5IiBjeT0iNzk3IiByPSIxLjMiIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9Ijc4
OSIgY3k9IjQ4NyIgcj0iMS4zIiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSI2MDciIGN5PSI0NzYiIHI9IjAuNyIgb3BhY2l0eT0iMC42Ii8+
PGNpcmNsZSBjeD0iNiIgY3k9IjcxMSIgcj0iMS4zIiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSIxMzI3IiBjeT0iNzk5IiByPSIxLjMiIG9w
YWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjI5MiIgY3k9IjE2OSIgcj0iMS4zIiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSI2NzciIGN5PSI1
NTAiIHI9IjAuNyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iMTE5OSIgY3k9IjU1NCIgcj0iMC43IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNs
ZSBjeD0iMTUwMCIgY3k9IjIzNSIgcj0iMC45IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iMTI4IiBjeT0iNjc5IiByPSIwLjciIG9wYWNp
dHk9IjAuNiIvPjxjaXJjbGUgY3g9IjE0NzkiIGN5PSI0MzkiIHI9IjAuNyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iMTQzNiIgY3k9IjQ5
OCIgcj0iMC43IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iMjUwIiBjeT0iMjI0IiByPSIwLjciIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUg
Y3g9IjU5OSIgY3k9IjcyMiIgcj0iMS4zIiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSIzNzQiIGN5PSI2MjUiIHI9IjAuNyIgb3BhY2l0eT0i
MC44Ii8+PGNpcmNsZSBjeD0iMzMwIiBjeT0iNjgiIHI9IjAuNyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjExMzciIGN5PSIxMTAiIHI9
IjEuMyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjU3MyIgY3k9IjU4IiByPSIwLjciIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjEy
NzciIGN5PSIxMzciIHI9IjAuNyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iMTg3IiBjeT0iMzIyIiByPSIxLjMiIG9wYWNpdHk9IjAuOCIv
PjxjaXJjbGUgY3g9IjcyMyIgY3k9Ijk2MSIgcj0iMC45IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iMjgzIiBjeT0iNzE0IiByPSIwLjki
IG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUgY3g9IjExNjQiIGN5PSI2NDYiIHI9IjAuOSIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iNTM5IiBj
eT0iNjQiIHI9IjAuNyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iMTUzNyIgY3k9IjI5MCIgcj0iMC43IiBvcGFjaXR5PSIwLjQiLz48Y2ly
Y2xlIGN4PSI3NjAiIGN5PSI0NjQiIHI9IjEuMyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iMjY4IiBjeT0iNzMwIiByPSIwLjciIG9wYWNp
dHk9IjAuNiIvPjxjaXJjbGUgY3g9IjE3NCIgY3k9IjU4NiIgcj0iMC43IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iMjU1IiBjeT0iNTE4
IiByPSIxLjMiIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUgY3g9Ijc5OCIgY3k9Ijg5NyIgcj0iMS4zIiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4
PSI2NjIiIGN5PSIxMTAiIHI9IjAuNyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iMTA5IiBjeT0iODY4IiByPSIwLjciIG9wYWNpdHk9IjAu
OCIvPjxjaXJjbGUgY3g9IjEzOTQiIGN5PSI4MTMiIHI9IjAuNyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjE3MSIgY3k9Ijk5NiIgcj0i
MS4zIiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSIyODYiIGN5PSI3MTgiIHI9IjEuMyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iNDgx
IiBjeT0iMjk2IiByPSIwLjkiIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9Ijc5MCIgY3k9IjM4NyIgcj0iMC43IiBvcGFjaXR5PSIwLjYiLz48
Y2lyY2xlIGN4PSIxMzI2IiBjeT0iMzAzIiByPSIxLjMiIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjEwNTkiIGN5PSIzNyIgcj0iMC43IiBv
cGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSI4MTAiIGN5PSI2NCIgcj0iMC43IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iNjciIGN5PSIx
OTAiIHI9IjAuNyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iODAiIGN5PSI1MDEiIHI9IjEuMyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBj
eD0iMCIgY3k9IjQzNyIgcj0iMS4zIiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSIxMjY4IiBjeT0iOTQzIiByPSIxLjMiIG9wYWNpdHk9IjAu
NiIvPjxjaXJjbGUgY3g9Ijk1MyIgY3k9IjQ3MiIgcj0iMC43IiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSIzMTYiIGN5PSI2NjkiIHI9IjAu
NyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9Ijc2NyIgY3k9Ijg4OSIgcj0iMS4zIiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSIzMTEi
IGN5PSI1NjUiIHI9IjAuOSIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjU2OCIgY3k9IjgzOCIgcj0iMC43IiBvcGFjaXR5PSIwLjYiLz48
Y2lyY2xlIGN4PSIxMzc2IiBjeT0iMjQwIiByPSIwLjciIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjY1IiBjeT0iMzUyIiByPSIwLjkiIG9w
YWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjEyMCIgY3k9IjcwNCIgcj0iMC43IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSI5NjYiIGN5PSI4
NjkiIHI9IjAuNyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjEzNjkiIGN5PSIzMzIiIHI9IjAuOSIgb3BhY2l0eT0iMC44Ii8+PGNpcmNs
ZSBjeD0iMTM4MSIgY3k9IjI0NSIgcj0iMC43IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iNDExIiBjeT0iNzMxIiByPSIwLjciIG9wYWNp
dHk9IjAuNCIvPjxjaXJjbGUgY3g9IjEzNDQiIGN5PSI4MCIgcj0iMS4zIiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSIxMzkzIiBjeT0iMzE5
IiByPSIwLjciIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9Ijc0MCIgY3k9IjI4OSIgcj0iMC43IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4
PSIzMzQiIGN5PSI3OTQiIHI9IjAuNyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iMTM3NiIgY3k9IjIxMyIgcj0iMC43IiBvcGFjaXR5PSIw
LjgiLz48Y2lyY2xlIGN4PSIxNDg3IiBjeT0iOTk4IiByPSIwLjkiIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xlIGN4PSI5NDYiIGN5PSI2MiIgcj0i
MS4zIiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSIzNDciIGN5PSI0NiIgcj0iMC43IiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSIxOTIi
IGN5PSI3MzMiIHI9IjAuNyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iMTAwNSIgY3k9Ijk0IiByPSIxLjMiIG9wYWNpdHk9IjAuMjUiLz48
Y2lyY2xlIGN4PSIxMzk4IiBjeT0iMjQ5IiByPSIwLjciIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjgxMyIgY3k9IjgwMCIgcj0iMC43IiBv
cGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iNTIzIiBjeT0iODUzIiByPSIxLjMiIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjYyNiIgY3k9
IjY1NSIgcj0iMC43IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iMzk4IiBjeT0iMTgzIiByPSIxLjMiIG9wYWNpdHk9IjAuNCIvPjxjaXJj
bGUgY3g9IjEwODgiIGN5PSIyMzkiIHI9IjAuNyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iMjIxIiBjeT0iODgiIHI9IjAuNyIgb3BhY2l0
eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjE0OTUiIGN5PSIyMTkiIHI9IjAuNyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iMTEwNSIgY3k9IjM2
NiIgcj0iMS4zIiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSIxMTcwIiBjeT0iNzg2IiByPSIxLjMiIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUg
Y3g9IjE0ODYiIGN5PSIxMiIgcj0iMC45IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSI0NTgiIGN5PSI1NjciIHI9IjAuNyIgb3BhY2l0eT0i
MC40Ii8+PGNpcmNsZSBjeD0iNjM4IiBjeT0iNDk0IiByPSIwLjciIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjgyNCIgY3k9IjMyMCIgcj0i
MC43IiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSIxMDk5IiBjeT0iODMiIHI9IjEuMyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iMTQy
NyIgY3k9Ijg2IiByPSIxLjMiIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUgY3g9IjU2NCIgY3k9IjYyIiByPSIxLjMiIG9wYWNpdHk9IjAuNCIvPjxj
aXJjbGUgY3g9Ijk4IiBjeT0iNzIwIiByPSIwLjciIG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9Ijc2NSIgY3k9IjkwNiIgcj0iMC43IiBvcGFj
aXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iODYxIiBjeT0iNzg3IiByPSIwLjkiIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjE1NDAiIGN5PSI3
ODciIHI9IjAuNyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iMTMzOSIgY3k9Ijk2MiIgcj0iMC43IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNs
ZSBjeD0iOTA1IiBjeT0iMTQ2IiByPSIwLjciIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xlIGN4PSIxNDM2IiBjeT0iNDM3IiByPSIwLjkiIG9wYWNp
dHk9IjAuMjUiLz48Y2lyY2xlIGN4PSI3ODMiIGN5PSI1NzUiIHI9IjAuNyIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iMTM1IiBjeT0iMzEz
IiByPSIwLjciIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUgY3g9IjUzNyIgY3k9IjUwOSIgcj0iMC45IiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4
PSI2OSIgY3k9IjY1IiByPSIwLjciIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xlIGN4PSIyNDkiIGN5PSI1MSIgcj0iMC43IiBvcGFjaXR5PSIwLjYi
Lz48Y2lyY2xlIGN4PSI4OTIiIGN5PSI4ODAiIHI9IjAuOSIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjQ3MyIgY3k9IjU0MCIgcj0iMS4z
IiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSI3NDIiIGN5PSIyMDYiIHI9IjAuOSIgb3BhY2l0eT0iMC42Ii8+PGNpcmNsZSBjeD0iMjUiIGN5
PSIxNjciIHI9IjAuNyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjU0OSIgY3k9IjU0MyIgcj0iMC43IiBvcGFjaXR5PSIwLjQiLz48Y2ly
Y2xlIGN4PSI5MTMiIGN5PSI3ODMiIHI9IjEuMyIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iMjQyIiBjeT0iMzQxIiByPSIwLjkiIG9wYWNp
dHk9IjAuOCIvPjxjaXJjbGUgY3g9IjQ2NyIgY3k9IjQ3MiIgcj0iMS4zIiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSI5MDQiIGN5PSI0OSIg
cj0iMC43IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSIxMDA2IiBjeT0iNjEwIiByPSIwLjciIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xlIGN4
PSIyNTkiIGN5PSI4MzMiIHI9IjEuMyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjQyNSIgY3k9IjEiIHI9IjAuNyIgb3BhY2l0eT0iMC40
Ii8+PGNpcmNsZSBjeD0iOTg3IiBjeT0iNzIxIiByPSIwLjkiIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9Ijk1MCIgY3k9IjIyMCIgcj0iMC43
IiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSI0MTEiIGN5PSIzMTAiIHI9IjAuOSIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iNzUwIiBj
eT0iMzYwIiByPSIwLjciIG9wYWNpdHk9IjAuMjUiLz48Y2lyY2xlIGN4PSIxMjY1IiBjeT0iNTA2IiByPSIxLjMiIG9wYWNpdHk9IjAuNiIvPjxj
aXJjbGUgY3g9IjI5MiIgY3k9IjE0NiIgcj0iMC43IiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSI3ODEiIGN5PSIzOCIgcj0iMC43IiBvcGFj
aXR5PSIwLjQiLz48Y2lyY2xlIGN4PSI4MTMiIGN5PSIxMDEiIHI9IjAuOSIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iMTU0NiIgY3k9IjMz
MSIgcj0iMS4zIiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSIxMDkzIiBjeT0iNjM4IiByPSIwLjciIG9wYWNpdHk9IjAuNCIvPjxjaXJjbGUg
Y3g9Ijc3MCIgY3k9IjcwNSIgcj0iMC43IiBvcGFjaXR5PSIwLjI1Ii8+PGNpcmNsZSBjeD0iMTA0OCIgY3k9IjYxOSIgcj0iMC43IiBvcGFjaXR5
PSIwLjgiLz48Y2lyY2xlIGN4PSI0NSIgY3k9IjMyNCIgcj0iMC43IiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSIxMDUxIiBjeT0iMzkyIiBy
PSIxLjMiIG9wYWNpdHk9IjAuOCIvPjxjaXJjbGUgY3g9IjkyMSIgY3k9IjgwNiIgcj0iMC43IiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSI4
NTMiIGN5PSIzNzEiIHI9IjAuNyIgb3BhY2l0eT0iMC40Ii8+PGNpcmNsZSBjeD0iNTgxIiBjeT0iMjkzIiByPSIwLjciIG9wYWNpdHk9IjAuMjUi
Lz48Y2lyY2xlIGN4PSIxNzgiIGN5PSI3OTIiIHI9IjAuOSIgb3BhY2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iNjI4IiBjeT0iOTkxIiByPSIwLjci
IG9wYWNpdHk9IjAuNiIvPjxjaXJjbGUgY3g9IjE0NjYiIGN5PSIyNDAiIHI9IjAuNyIgb3BhY2l0eT0iMC4yNSIvPjxjaXJjbGUgY3g9IjE1NDIi
IGN5PSI5MCIgcj0iMC45IiBvcGFjaXR5PSIwLjYiLz48Y2lyY2xlIGN4PSIxNDA4IiBjeT0iODIwIiByPSIwLjciIG9wYWNpdHk9IjAuOCIvPjxj
aXJjbGUgY3g9IjEwNTgiIGN5PSI5NCIgcj0iMC43IiBvcGFjaXR5PSIwLjQiLz48Y2lyY2xlIGN4PSI3MDAiIGN5PSI5OTgiIHI9IjEuMyIgb3Bh
Y2l0eT0iMC44Ii8+PGNpcmNsZSBjeD0iNiIgY3k9IjY4NyIgcj0iMS4zIiBvcGFjaXR5PSIwLjgiLz48Y2lyY2xlIGN4PSIzNjQiIGN5PSI3Njgi
IHI9IjAuNyIgb3BhY2l0eT0iMC42Ii8+PC9nPjwvc3ZnPg==
"""),
}


if __name__ == "__main__":
    main()
