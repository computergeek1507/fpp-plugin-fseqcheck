#!/usr/bin/env python3
"""
fseqcheck.py - checks that every sequence in a playlist is on every system
that will play it, and holds data for all of that system's output channels.

    fseqcheck.py "Main Playlist"
    fseqcheck.py --all --csv report.csv

Run it on the player. Everything is read through FPP's web API, on this box
and on each MultiSync remote; nothing is changed on any of them.

Exit code: 0 everything is OK, 1 something is a problem, a warning or not
checked, 2 the check could not run.
Standard library only, so it runs on any FPP image without pip.
"""

import argparse
import concurrent.futures as cf
import csv
import json
import os
import re
import signal
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

REMOTE_MODE = 8             # FPPMode::REMOTE_MODE
FIRST_NON_FPP_TYPE = 0x80   # MultiSyncSystemType values below this run full FPP
ESPIXELSTICK_TYPES = (0xC2, 0xC3)
MAX_PLAYLIST_DEPTH = 5      # same limit as fppd
MAX_SYSTEMS_AT_ONCE = 8
MAX_REPLY = 8 * 1024 * 1024
# What fppd reports (0-based) when a system has no outputs at all.
NO_OUTPUTS = [(0, 7)]

STOP = threading.Event()


# --------------------------------------------------------------------------
# Channel ranges: sorted lists of inclusive (first, last), 0-based as in the
# API and in FSEQ files. Only text and results shown to people are 1-based.
# --------------------------------------------------------------------------

def merge(ranges):
    out = []
    for a, b in sorted(ranges):
        if b < a:
            continue
        if out and a <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def subtract(need, have):
    """The parts of `need` that are not in `have`."""
    out = []
    have = merge(have)
    for a, b in merge(need):
        for c, d in have:
            if d < a:
                continue
            if c > b:
                break
            if c > a:
                out.append((a, c - 1))
            a = d + 1
            if a > b:
                break
        if a <= b:
            out.append((a, b))
    return out


def count(ranges):
    return sum(b - a + 1 for a, b in ranges)


def text(ranges, limit=6):
    parts = ["%d-%d" % (a + 1, b + 1) for a, b in ranges[:limit]]
    if len(ranges) > limit:
        parts.append("and %d more" % (len(ranges) - limit))
    return ", ".join(parts)


def parse_ranges(s):
    """fppd's channelRanges: "0-1499,3000-4499"."""
    return merge([(int(a), int(b)) for a, b in re.findall(r"(\d+)-(\d+)", str(s or ""))])


def fseq_ranges(meta):
    """Channels an FSEQ holds, from /api/sequence/<name>/meta."""
    sparse = meta.get("Ranges")
    if sparse:
        return merge([(int(r["Start"]), int(r["Start"]) + int(r["Length"]) - 1) for r in sparse])
    n = int(meta.get("ChannelCount") or 0)
    return [(0, n - 1)] if n > 0 else []


def saved_at(meta):
    """When an FSEQ was saved, from its ID, or None if the ID isn't a time.

    xLights uses the time in microseconds, or in seconds if the file was made
    from a version 1 FSEQ, and keeps the ID when it uploads to a controller.
    """
    try:
        t = int(meta.get("ID") or 0)
    except ValueError:
        return None
    if t > 10 ** 14:
        t /= 1e6
    return t if 10 ** 9 < t < time.time() + 7 * 86400 else None


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, message, code=0):
        Exception.__init__(self, message)
        self.code = code


# These are all local addresses, so never go through a configured proxy.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(base, path, timeout=15, tries=2):
    last = None
    for attempt in range(tries):
        if STOP.is_set():
            raise ApiError("stopped")
        try:
            with _opener.open(base + path, timeout=timeout) as r:
                body = r.read(MAX_REPLY + 1)
            if len(body) > MAX_REPLY:
                raise ApiError("reply too large")
            return json.loads(body.decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise ApiError("it has a UI password set, so its files can't be read", e.code)
            raise ApiError("HTTP error %d" % e.code, e.code)
        except ValueError:
            raise ApiError("unexpected reply")
        except OSError as e:
            reason = getattr(e, "reason", e)
            last = ApiError("no answer (%s)" % reason)
            if attempt + 1 < tries:
                STOP.wait(0.5)
    raise last


def q(name):
    return urllib.parse.quote(name, safe="")


def base_url(address, port):
    host = "[%s]" % address if ":" in address else address
    return "http://" + host + ("" if port in (0, 80) else ":%d" % port)


# --------------------------------------------------------------------------
# Playlists
# --------------------------------------------------------------------------

class Sequences:
    """Sequences in play order, with the playlists each one was found in."""

    def __init__(self):
        self.found = {}
        self.notes = []
        self.disabled = 0

    def note(self, s):
        if s not in self.notes:
            self.notes.append(s)

    def add_playlist(self, base, name, depth=0, top=None):
        top = top or name
        if depth >= MAX_PLAYLIST_DEPTH:
            self.note("Playlist '%s' nests sub-playlists too deeply (or includes itself); "
                      "FPP stops at %d levels." % (top, MAX_PLAYLIST_DEPTH))
            return
        try:
            data = get(base, "/api/playlist/" + q(name))
        except ApiError as e:
            if depth == 0 and e.code != 404:
                raise
            data = None
        if not isinstance(data, dict):
            self.note("Playlist '%s' does not exist%s." %
                      (name, "" if depth == 0 else " (used in '%s')" % top))
            return
        for section in ("leadIn", "mainPlaylist", "leadOut"):
            entries = data.get(section)
            for e in entries if isinstance(entries, list) else []:
                if isinstance(e, dict):
                    self.add_entry(base, e, depth, top)

    def add_entry(self, base, e, depth, top):
        kind = e.get("type")
        if str(e.get("enabled", 1)).lower() in ("0", "false"):
            if kind in ("sequence", "both", "playlist"):
                self.disabled += 1
            return
        if kind in ("sequence", "both"):
            name = str(e.get("sequenceName") or "")
            if name:
                lists = self.found.setdefault(name, [])
                if top not in lists:
                    lists.append(top)
        elif kind == "playlist":
            self.add_playlist(base, str(e.get("name") or ""), depth + 1, top)
        elif kind == "dynamic":
            self.note("Playlist '%s' has a dynamic entry. What it plays is only known when it "
                      "runs, so it is not checked." % top)


# --------------------------------------------------------------------------
# Systems
# --------------------------------------------------------------------------

def new_system(info, role, port=None):
    return {
        "name": info.get("hostname") or info.get("address") or "?",
        "address": info.get("address") or "",
        "addresses": [info.get("address") or ""],
        "port": int(port if port is not None else info.get("port") or 80),
        "uuid": info.get("uuid") or "",
        "role": role,
        "type": info.get("type") or "",
        "type_id": int(info.get("typeId") or 0),
        "version": info.get("version") or "",
        "ranges": [],
        "no_outputs": False,
        "ready": False,
        "status": "unknown",
        "notes": [],
        "results": {},
    }


def same_box(sys_, info):
    if sys_["uuid"] and info.get("uuid"):
        return sys_["uuid"] == info["uuid"]
    return bool(info.get("hostname")) and sys_["name"] == info["hostname"]


def setting(base, name):
    try:
        v = get(base, "/api/settings/" + name)
    except ApiError:
        return ""
    return str((v.get("value") if isinstance(v, dict) else "") or "")


def find_systems(base, port, notes):
    try:
        known = get(base, "/api/fppd/multiSyncSystems")["systems"]
        local = next(s for s in known if s.get("local"))
    except (ApiError, KeyError, TypeError, StopIteration) as e:
        raise ApiError("Could not read this player's outputs from fppd. Is fppd running? (%s)" % e)

    systems = [new_system(local, "player", port)]
    ignored = []
    for s in known:
        if s.get("local") or same_box(systems[0], s):
            continue
        if int(s.get("fppMode") or 0) != REMOTE_MODE:
            if int(s.get("typeId") or 0) < FIRST_NON_FPP_TYPE:
                name = s.get("hostname") or s.get("address")
                if name not in ignored:
                    ignored.append(name)
            continue
        # A box on both WiFi and Ethernet is listed once per address.
        twin = next((x for x in systems[1:] if same_box(x, s)), None)
        if twin:
            twin["addresses"].append(s.get("address") or "")
        else:
            systems.append(new_system(s, "remote"))

    # Remotes typed in by hand may never have been discovered.
    seen = set()
    for s in known:
        seen.update((str(s.get("address") or "").lower(), str(s.get("hostname") or "").lower()))
    for key in ("MultiSyncRemotes", "MultiSyncExtraRemotes"):
        for a in setting(base, key).split(","):
            a = a.strip().strip('"').strip()
            if re.match(r"^[A-Za-z0-9._:-]+$", a) and a.lower() not in seen:
                seen.add(a.lower())
                systems.append(new_system({"address": a, "typeId": 1}, "remote"))

    if ignored:
        notes.append("Not checked because they are not in remote mode: %s." % ", ".join(ignored))
    if len(systems) == 1:
        notes.append("No MultiSync remotes were found, so only this player was checked.")
    elif not local.get("multisync"):
        notes.append("MultiSync is turned off on this player, so the remotes will not follow it.")
    return systems


def player_is_busy(base):
    try:
        st = get(base, "/api/fppd/status")
        return int(st.get("status") or 0) != 0 or st.get("status_name") not in (None, "idle")
    except (ApiError, ValueError, AttributeError):
        return True


class Checker:
    def __init__(self, base, port, systems, seqs, progress):
        self.base = base
        self.port = port
        self.systems = systems
        self.seqs = seqs
        self.progress = progress
        self.reference = {}     # sequence -> the player's own metadata

    # -- one result ---------------------------------------------------------

    def put(self, s, seq, status, problem="", missing=(), file=""):
        s["results"][seq] = {
            "status": status,
            "problem": problem,
            "missing": [[a + 1, b + 1] for a, b in missing],
            "missing_channels": count(missing),
            "file": file,
        }
        self.progress()

    def skip_rest(self, s, why):
        for seq in self.seqs:
            if seq not in s["results"]:
                self.put(s, seq, "unknown", why)

    # -- getting a system ready ---------------------------------------------

    def connect(self, s):
        """Finds an address that answers and reads the live output ranges."""
        err = None
        for address in s["addresses"]:
            url = self.base if s["role"] == "player" else base_url(address, s["port"])
            try:
                reply = get(url, "/api/fppd/multiSyncSystems?localOnly=1", timeout=8)
                info = reply["systems"][0]
            except ApiError as e:
                err = err or e
                # fppd being down gives a gateway error from a box that is up.
                if e.code >= 500:
                    s["address"] = address
                    err = ApiError("fppd is not running on it", e.code)
                continue
            except (KeyError, IndexError, TypeError):
                err = err or ApiError("unexpected reply")
                continue
            s["address"] = address
            s["name"] = info.get("hostname") or s["name"]
            s["uuid"] = info.get("uuid") or s["uuid"]
            s["type"] = info.get("type") or s["type"]
            s["version"] = info.get("version") or s["version"]
            s["ranges"] = parse_ranges(info.get("channelRanges"))
            s["no_outputs"] = s["ranges"] in ([], NO_OUTPUTS)
            s["ready"] = True
            if s["no_outputs"]:
                s["notes"].append("No channel outputs found, so only the files are checked.")
            if s["role"] == "remote" and int(info.get("fppMode") or 0) != REMOTE_MODE:
                s["notes"].append("In the MultiSync remotes list, but not in remote mode.")
            return url
        raise err or ApiError("no address")

    # -- checking -----------------------------------------------------------

    def run(self, s):
        try:
            if s["type_id"] in ESPIXELSTICK_TYPES:
                self.check_espixelstick(s)
            elif s["type_id"] >= FIRST_NON_FPP_TYPE:
                s["notes"].append("Not an FPP system, so its files can't be read over the network.")
                self.skip_rest(s, "Can't be checked on this kind of controller")
            else:
                self.check_fpp(s)
        except ApiError as e:
            if not s["notes"] or not s["ready"]:
                s["notes"].append("Could not be checked: %s." % e)
            self.skip_rest(s, str(e)[:1].upper() + str(e)[1:])
        except Exception as e:      # one odd reply must not end the whole check
            s["notes"].append("Could not be checked: %s: %s." % (type(e).__name__, e))
            self.skip_rest(s, "Unexpected reply")

    def check_fpp(self, s):
        url = self.connect(s)
        files = get(url, "/api/sequence")
        if not isinstance(files, list):
            raise ApiError("unexpected list of sequences")
        files = set(str(f) + ".fseq" for f in files)

        for seq in self.seqs:
            if STOP.is_set():
                raise ApiError("stopped")
            name = self.file_played(s, seq, files)
            if name not in files:
                fallback = s["role"] == "remote" and "fallback.fseq" in files
                self.put(s, seq, "error", "File is not on this system" +
                         (" (it would play fallback.fseq instead)" if fallback else ""))
                continue
            try:
                meta = get(url, "/api/sequence/%s/meta" % q(name), timeout=30)
            except ApiError as e:
                self.put(s, seq, "unknown", str(e)[:1].upper() + str(e)[1:], file=name)
                if not e.code:      # it stopped answering
                    raise
                continue
            self.judge(s, seq, name, meta)

    @staticmethod
    def file_played(s, seq, files):
        """A remote prefers Name-HOSTNAME.fseq, then Name_HOSTNAME.fseq."""
        if s["role"] == "remote":
            stem, ext = os.path.splitext(seq)
            for sep in "-_":
                name = stem + sep + s["name"] + ext
                if name in files:
                    return name
        return seq

    def judge(self, s, seq, name, meta):
        have = fseq_ranges(meta) if isinstance(meta, dict) else []
        if not have or int(meta.get("NumFrames") or 0) <= 0:
            self.put(s, seq, "error", "File can't be read; it may be damaged or cut off", file=name)
            return
        if s["role"] == "player":
            self.reference[seq] = meta

        if not s["no_outputs"]:
            missing = subtract(s["ranges"], have)
            if missing:
                total = count(s["ranges"])
                if count(missing) == total:
                    why = "File has no data for any of this system's outputs"
                else:
                    why = "File has no data for output channels %s (%d of %d)" % (
                        text(missing), count(missing), total)
                self.put(s, seq, "error", why, missing, name)
                return

        why = self.differs(seq, name, meta)
        self.put(s, seq, "warn" if why else "ok", why, file=name)

    def differs(self, seq, name, meta):
        """Is this copy from another render than the player's?"""
        ref = self.reference.get(seq)
        if not ref or ref is meta:
            return ""
        for key in ("NumFrames", "StepTime"):
            if int(ref.get(key) or 0) != int(meta.get(key) or 0):
                return "Different length or frame rate than the player's copy (%s frames at %s ms, player has %s at %s ms)" % (
                    meta.get("NumFrames"), meta.get("StepTime"), ref.get("NumFrames"), ref.get("StepTime"))
        # Version 1 files have no ID of their own; FPP gives the file's date.
        # A Name-HOSTNAME file is meant to be a separate render.
        v2 = all(str(m.get("Version", "")).startswith("2") for m in (ref, meta))
        if v2 and name == seq and str(ref.get("ID")) != str(meta.get("ID")):
            mine, theirs = saved_at(meta), saved_at(ref)
            if not mine or not theirs:
                return "Not the same render as the player's copy"
            fmt = "%Y-%m-%d %H:%M:%S"
            return "%s render than the player's copy (saved %s, player's %s)%s" % (
                "Older" if mine < theirs else "Newer",
                time.strftime(fmt, time.localtime(mine)), time.strftime(fmt, time.localtime(theirs)),
                "" if mine < theirs else "; the player has the old one")
        return ""

    def check_espixelstick(self, s):
        s["notes"].append("ESPixelStick: checked for the file only; it doesn't report its channels.")
        url = base_url(s["address"], s["port"])
        for seq in self.seqs:
            if STOP.is_set():
                raise ApiError("stopped")
            # Asking an ESPixelStick about a file stops whatever it is playing.
            if player_is_busy(self.base):
                raise ApiError("asking an ESPixelStick about a file stops its playback, "
                               "so it is only checked while this player is idle")
            try:
                meta = get(url, "/api/sequence/%s/meta" % q(seq))
            except ApiError as e:
                if e.code == 404:
                    self.put(s, seq, "error", "File is not on this system, or it isn't set to FPP Remote")
                    continue
                raise
            s["ready"] = True
            why = self.differs(seq, seq, meta)
            self.put(s, seq, "warn" if why else "ok", why, file=seq)

    # -- whole show ---------------------------------------------------------

    def unused(self, seq):
        """Channels in the player's file that no checked system outputs."""
        meta = self.reference.get(seq)
        if not meta or any(not s["ready"] or s["type_id"] >= FIRST_NON_FPP_TYPE for s in self.systems):
            return []
        out = []
        for s in self.systems:
            if not s["no_outputs"]:
                out += s["ranges"]
        return subtract(fseq_ranges(meta), out) if out else []


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

class Report:
    def __init__(self, path, title):
        self.path = path
        self.lock = threading.RLock()
        self.last = 0
        self.systems = []
        self.data = {
            "state": "running", "pid": os.getpid(), "started": time.time(), "finished": None,
            "title": title, "done": 0, "total": 0, "message": "", "notes": [],
            "systems": [], "sequences": [], "counts": {},
        }

    def tick(self):
        with self.lock:
            self.data["done"] += 1
            if time.time() - self.last > 0.5:
                self.write()

    def write(self):
        with self.lock:
            self.last = time.time()
            counts = {"ok": 0, "warn": 0, "error": 0, "unknown": 0}
            rows = []
            for s in self.systems:
                r = dict(s, results=dict(s["results"]), notes=list(s["notes"]))
                r["channels"] = "" if s["no_outputs"] else text(s["ranges"], 50)
                r["ranges"] = [[a + 1, b + 1] for a, b in s["ranges"]]
                del r["addresses"], r["uuid"]
                have = [x["status"] for x in r["results"].values()]
                for x in have:
                    counts[x] += 1
                r["status"] = next((x for x in ("error", "unknown", "warn") if x in have),
                                   "ok" if have else "unknown")
                rows.append(r)
            self.data["systems"] = rows
            self.data["counts"] = counts
            if not self.path:
                return
            # Written aside and renamed, so the page never reads half a file.
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(self.path)))
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f)
            os.chmod(tmp, 0o664)
            os.replace(tmp, self.path)

    def finish(self, state, message=""):
        with self.lock:
            self.data.update(state=state, message=message, finished=time.time())
            self.write()


CSV_HEADERS = ["Sequence", "System", "Address", "Role", "Result", "Problem",
               "Missing Channels", "Missing Count", "File", "Playlists"]
WORDS = {"ok": "OK", "warn": "Warning", "error": "Problem", "unknown": "Not checked"}


def write_csv(path, data):
    def safe(v):    # a name starting with = or @ must not run as a formula
        v = str(v)
        return "'" + v if v[:1] in ("=", "+", "-", "@") else v
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADERS)
        for seq in data["sequences"]:
            for s in data["systems"]:
                r = s["results"].get(seq["name"])
                if r:
                    w.writerow([safe(x) for x in (
                        seq["name"], s["name"], s["address"], s["role"], WORDS[r["status"]], r["problem"],
                        " ".join("%d-%d" % tuple(m) for m in r["missing"]), r["missing_channels"],
                        r["file"], "; ".join(seq["playlists"]))])


def print_report(data):
    for s in data["systems"]:
        print("%-7s %s (%s)  channels %s" % (s["role"], s["name"], s["address"],
                                                  s["channels"] or ("none" if s["ready"] else "unknown")))
        for n in s["notes"]:
            print("        " + n)
    print()
    for seq in data["sequences"]:
        # A system that was never reached has said so once, above.
        bad = [(s, s["results"][seq["name"]]) for s in data["systems"]
               if s["results"].get(seq["name"], {}).get("status", "ok") != "ok"
               and (s["ready"] or s["results"][seq["name"]]["status"] != "unknown")]
        print("%s  %s" % ("ok  " if not bad else "  !!", seq["name"]))
        for s, r in bad:
            print("        %s: %s: %s" % (s["name"], WORDS[r["status"]], r["problem"]))
    for n in data["notes"]:
        print("Note: " + n)
    c = data["counts"]
    print("\n%d OK, %d problems, %d warnings, %d not checked" % (c["ok"], c["error"], c["warn"], c["unknown"]))


def check(base, port, names, report):
    data = report.data
    if names is None:
        names = get(base, "/api/playlists")
    seqs = Sequences()
    for name in names:
        seqs.add_playlist(base, name)
    data["notes"] = seqs.notes
    if seqs.disabled:
        seqs.note("Skipped %d disabled playlist entr%s." % (seqs.disabled, "y" if seqs.disabled == 1 else "ies"))
    order = list(seqs.found)
    data["sequences"] = [{"name": n, "playlists": seqs.found[n]} for n in order]
    if not order:
        raise ApiError("There are no sequences to check in this playlist.")

    systems = report.systems = find_systems(base, port, seqs.notes)
    data["total"] = len(order) * len(systems)
    report.write()

    checker = Checker(base, port, systems, order, report.tick)
    checker.run(systems[0])     # the player first: remotes are compared with it
    with cf.ThreadPoolExecutor(MAX_SYSTEMS_AT_ONCE) as pool:
        list(pool.map(checker.run, systems[1:]))
    if STOP.is_set():
        return

    # Usually the same few channels in every sequence, so say it once.
    unused = {}
    for name in order:
        left = checker.unused(name)
        if left:
            unused.setdefault(text(left), []).append(name)
    for channels, names in unused.items():
        seqs.note("No system outputs channels %s, which are in the player's copy of %s." % (
            channels, names[0] if len(names) == 1 else "%d sequences" % len(names)))
    for s in systems[1:]:
        ages = [x["problem"].split(" ")[0] for x in s["results"].values() if " render than " in x["problem"]]
        if len(ages) > 1:
            s["notes"].append("%d of %d sequences are a different render than the player's: %s." % (
                len(ages), len(order), ", ".join("%d %s" % (ages.count(a), a.lower())
                                                 for a in ("Older", "Newer") if a in ages)))


def main():
    ap = argparse.ArgumentParser(description="Check a playlist's sequences against every system's outputs.")
    ap.add_argument("playlist", nargs="*", help="playlist name(s)")
    ap.add_argument("--all", action="store_true", help="check every playlist")
    ap.add_argument("--port", type=int, default=80, help="this player's web port (default 80)")
    ap.add_argument("--csv", metavar="FILE", help="also save the results as CSV")
    ap.add_argument("--status", metavar="FILE", help="write progress and results as JSON")
    ap.add_argument("-q", action="store_true", help="print nothing")
    a = ap.parse_args()
    if not a.all and not a.playlist:
        ap.error("give a playlist name, or --all")

    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    report = Report(a.status, "All playlists" if a.all else ", ".join(a.playlist))
    report.write()
    try:
        check(base_url("127.0.0.1", a.port), a.port, None if a.all else a.playlist, report)
    except Exception as e:
        stopped = STOP.is_set()
        report.finish("stopped" if stopped else "failed", "" if stopped else str(e))
        if not stopped:
            print("fseqcheck: %s" % e, file=sys.stderr)
        return 2
    report.finish("stopped" if STOP.is_set() else "done")
    if a.csv:
        write_csv(a.csv, report.data)
    if not a.q:
        print_report(report.data)
    if STOP.is_set():
        return 2
    c = report.data["counts"]
    return 1 if c["error"] or c["warn"] or c["unknown"] else 0


if __name__ == "__main__":
    sys.exit(main())
