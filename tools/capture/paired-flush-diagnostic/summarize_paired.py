#!/usr/bin/env python3
"""Pair a standalone flush/bus-master sample run with the stock control.

Both sides use the identical stock sampler (stock-flush-comparison/sample.c):
no signal handlers, no constructor, BAR0 read only at the six stock API
boundaries. Everything the sampler cannot say about a partial result is
classified here, from logs the run already writes:

  client log  "STOCK phase=..." lines, complete or cut short, interleaved with
              the client's own "cuda enter/return" markers (same stderr);
  trace       the client's strace (-ttt): the sampler's resource0 open and
              mmap, one trace_marker openat per COMPLETED sample (its time),
              signals, and how the process ended;
  config      PAIRED config snapshots and the client's exit status.

Per side it reports PCI_COMMAND bus master per phase; every read that did not
yield a device value (all-ones, 0xbadXXXXX, memory decode off, cut short); the
flush register as a VALUE, kept apart from what is known about the page's
OWNERSHIP and LIFETIME; and PBDMA GP_GET where the bracketing status reads
agree.

Usage:
  summarize_paired.py --stock-client F [--stock-writes F]
                      --standalone-client F [--standalone-trace F]
                      [--standalone-config F] [--standalone-console F]
                      [--standalone-json F] [--inner-timeout S]
"""
import argparse
import json
import re
import sys
from pathlib import Path

PHASES = ["after_context", "before_launch", "after_launch", "before_sync", "after_sync",
          "after_download"]
HEADER = re.compile(r"STOCK phase=(\w+) command_ok=([01]) command=([0-9a-f]{4})")
FLUSH = re.compile(r" flush=([0-9a-f]{8})")
UNIT = re.compile(r" unit(\d)=([0-9a-f]{8})/([0-9a-f]{8})/([0-9a-f]{8})")
ENTER = re.compile(r"cuda enter (\w+)")
RETURN = re.compile(r"cuda return (\w+) status=(-?\d+)")
CONFIG = re.compile(r"PAIRED config phase=(\w+) command=(\w+) driver=(\S+) uptime=(\S+)")
CLIENT_RC = re.compile(r"PAIRED client rc=(\d+) uptime=(\S+)")
ALLOCATION = re.compile(r"(Maxwell UVM table) bytes=(\d+) device_address=0x([0-9a-f]+)")
FLUSH_RECORD = re.compile(r"flush page[^\n]*?(?:address|device_address)=0x([0-9a-f]+)", re.I)
STOCK_WRITE = re.compile(r"W \d+ ([0-9.]+) \d+ 0x[0-9a-f]*100c10 (0x[0-9a-f]+)")
TRACE_LINE = re.compile(r"^(\d+)\s+(\d+\.\d+) (.*)$")
RESULT = re.compile(r"\) = (-?\w+)(?: (E[A-Z]+))?")
BUS_MASTER, MEMORY = 0x4, 0x2
VALID = 1 << 13
# What the stock sampler reads between two printed fields (sample.c order).
PENDING_AFTER = {
    "header": "flush 0x100c10",
    "flush": "one of unit0 0x3080 / 0x40014 / 0x3080",
    "unit0": "one of unit1 0x3084 / 0x42014 / 0x3084",
    "unit1": "none (newline and trace marker only)",
}


def classify_word(value, memory_on):
    """kind of one BAR0 word: ok, all-ones, pri-error or not-device."""
    if not memory_on:
        return "not-device"
    if value == 0xFFFFFFFF:
        return "all-ones"
    if value >> 20 == 0xBAD:
        return "pri-error"
    return "ok"


def parse_sample(text, complete):
    m = HEADER.match(text)
    phase, ok, command = m.group(1), m.group(2) == "1", int(m.group(3), 16)
    memory_on = ok and bool(command & MEMORY)
    s = {"phase": phase, "complete": complete, "command_ok": ok, "command": command,
         "bar": "unavailable" if "bar_unavailable" in text else "mapped",
         "reads": {}, "units": {}}
    last = "header"
    if f := FLUSH.search(text):
        v = int(f.group(1), 16)
        s["reads"]["flush"] = (classify_word(v, memory_on), v)
        last = "flush"
    for unit, a, g, b in UNIT.findall(text):
        s["units"][int(unit)] = tuple((classify_word(int(x, 16), memory_on), int(x, 16))
                                      for x in (a, g, b))
        last = f"unit{unit}"
    if not complete and s["bar"] == "mapped":
        s["cut_after"] = last
        s["pending_read"] = PENDING_AFTER[last]
    return s


def parse_client(text):
    """Samples (complete or cut short), API calls, calls left open."""
    samples, calls, open_calls = [], [], []
    lines = text.split("\n")
    ends_with_newline = text.endswith("\n")
    for i, line in enumerate(lines):
        if m := ENTER.fullmatch(line):
            open_calls.append(m.group(1))
            calls.append(("enter", m.group(1)))
            continue
        if m := RETURN.fullmatch(line):
            if open_calls and open_calls[-1] == m.group(1):
                open_calls.pop()
            calls.append(("return", m.group(1), int(m.group(2))))
            continue
        if not HEADER.match(line):
            continue
        last_line = i == len(lines) - 1 or (i == len(lines) - 2 and lines[-1] == "")
        whole = len(UNIT.findall(line)) == 2 or "bar_unavailable" in line
        complete = whole and not (last_line and not ends_with_newline)
        s = parse_sample(line, complete)
        s["inside"] = open_calls[-1] if open_calls else None
        samples.append(s)
    return samples, calls, open_calls


def parse_trace(text, inner_timeout=25.0):
    """What the client's strace says about the sampler and the process's end."""
    out = {"resource0": None, "mmap": None, "markers": [], "signals": [], "end": None}
    first = last = leader = None
    resource_fd = None
    for line in (text or "").splitlines():
        m = TRACE_LINE.match(line)
        if not m:
            continue
        pid, ts, rest = int(m.group(1)), float(m.group(2)), m.group(3)
        if first is None:
            first, leader = ts, pid
        last = ts
        r = RESULT.search(rest)
        if rest.startswith("openat(") and "resource0" in rest.split(",", 2)[1]:
            out["resource0"] = {"t": ts, "result": r.group(1) if r else "unfinished",
                                "errno": r.group(2) if r else None}
            if r and r.group(1).isdigit():
                resource_fd = r.group(1)
        elif rest.startswith("mmap(") and resource_fd and f", {resource_fd}<" in rest \
                and "resource0" in rest:
            out["mmap"] = {"t": ts, "result": r.group(1) if r else "unfinished",
                           "errno": r.group(2) if r else None}
        elif rest.startswith("openat(") and "trace_marker" in rest:
            out["markers"].append(ts)
        elif rest.startswith("--- SIG"):
            out["signals"].append({"pid": pid, "t": ts, "signal": rest.split()[1]})
        elif rest.startswith("+++") and pid == leader:
            out["end"] = {"t": ts, "how": rest.strip("+ ").strip()}
    if first is None:
        out["present"] = False
        return out
    out["present"] = True
    out["first"], out["last"], out["span_s"] = first, last, round(last - first, 3)
    out["inner_timeout_s"] = inner_timeout
    if out["end"] is None:
        out["end"] = {"t": None, "how": "no exit record: client still running when the "
                      "trace stopped (guest deadline, or strace itself killed)"}
        out["inner_timeout_ended_client"] = False if last - first > inner_timeout else None
    else:
        out["inner_timeout_ended_client"] = None
    return out


def bus_master(samples, config_text):
    out = {"per_phase": {}, "config_snapshots": {}}
    for s in samples:
        out["per_phase"][s["phase"]] = (
            {"command": f"{s['command']:04x}", "bus_master": bool(s["command"] & BUS_MASTER),
             "memory_decode": bool(s["command"] & MEMORY)}
            if s["command_ok"] else {"command": None, "bus_master": None,
                                     "why": "config read failed"})
    for phase, word, driver, uptime in CONFIG.findall(config_text or ""):
        out["config_snapshots"][phase] = (
            {"command": word, "bus_master": bool(int(word, 16) & BUS_MASTER), "driver": driver,
             "uptime": float(uptime)} if word != "unreadable" else {"command": None})
    return out


def failed_reads(samples):
    out = []
    for s in samples:
        names = [("flush", s["reads"].get("flush"))]
        for unit, triple in s["units"].items():
            names += [(f"unit{unit}.status_before", triple[0]), (f"unit{unit}.gp_get", triple[1]),
                      (f"unit{unit}.status_after", triple[2])]
        for name, read in names:
            if read and read[0] != "ok":
                out.append({"phase": s["phase"], "read": name, "kind": read[0],
                            "value": f"{read[1]:08x}"})
        if s["bar"] != "mapped":
            out.append({"phase": s["phase"], "read": "bar0", "kind": "bar-unavailable"})
        if "cut_after" in s:
            out.append({"phase": s["phase"], "read": s["pending_read"], "kind": "cut-short",
                        "after_field": s["cut_after"]})
    return out


def sample_status(samples, open_calls, trace, client_rc):
    """Per phase: complete / cut short / not reached, plus why the run ended."""
    complete = [s for s in samples if s["complete"]]
    markers = (trace or {}).get("markers", [])
    per_phase = {}
    for i, s in enumerate(complete):
        per_phase[s["phase"]] = {"status": "complete",
                                 "t": markers[i] if i < len(markers) else None}
    for s in samples:
        if not s["complete"]:
            per_phase[s["phase"]] = {"status": "cut-short", "pending_read": s.get("pending_read")}
    for p in PHASES:
        per_phase.setdefault(p, {"status": "not-reached"})
    end = (trace or {}).get("end") or {}
    signals = (trace or {}).get("signals", [])
    out = {"per_phase": per_phase, "open_api_at_end": open_calls,
           "marker_count_matches": (len(markers) == len(complete)) if trace and
           trace.get("present") else None,
           "client_rc": client_rc, "process_end": end.get("how"),
           "fault_signals": [x for x in signals if x["signal"] in ("SIGBUS", "SIGSEGV")]}
    cut = [p for p, v in per_phase.items() if v["status"] == "cut-short"]
    if cut and out["fault_signals"]:
        out["cut_short_cause"] = "fault signal during the sampler's BAR read"
    elif cut and end.get("t") is None:
        out["cut_short_cause"] = ("read never returned before the run ended (stuck load, or "
                                  "the guest was stopped mid-sample)")
    elif cut:
        out["cut_short_cause"] = f"process ended mid-sample: {end.get('how')}"
    if trace and trace.get("present") and markers:
        out["phase_span_s"] = round(markers[-1] - markers[0], 3) if len(markers) > 1 else 0.0
        out["first_marker_after_trace_start_s"] = round(markers[0] - trace["first"], 3)
    return out


def flush_report(samples, writes_text=None, console_text=None):
    """Value first; ownership and lifetime only from records that establish them."""
    values = {s["phase"]: s["reads"]["flush"] for s in samples if "flush" in s["reads"]}
    good = {p: v for p, (k, v) in values.items() if k == "ok"}
    out = {"values": {p: (f"{v:08x}" if k == "ok" else f"{k}:{v:08x}")
                      for p, (k, v) in values.items()}}
    if not good:
        out["value"] = "unread"
        out["ownership"] = "unknown"
        return out
    distinct = sorted(set(good.values()))
    out["stable_across_phases"] = len(distinct) == 1
    if distinct == [0]:
        out["value"] = "zero"
        out["meaning"] = "no sysmem flush page is programmed at any sampled phase"
        out["ownership"] = "not-applicable"
        return out
    out["value"] = "nonzero"
    addresses = sorted({v << 8 for v in distinct if v})
    out["page_addresses"] = [hex(a) for a in addresses]
    evidence, against = [], []
    if writes_text:
        writes = STOCK_WRITE.findall(writes_text)
        written = {int(v, 16) for _, v in writes}
        for value in distinct:
            if value in written:
                evidence.append(f"{value:08x} was written by the driver in this boot "
                                f"({sum(1 for _, v in writes if int(v, 16) == value)} write(s) "
                                "in the guest mmiotrace): proves who programmed the register, "
                                "not who allocated the page")
            else:
                against.append(f"{value:08x} has no write in the trace: inherited or written "
                               "outside the traced window")
    else:
        against.append("no register write record for this side: the value's origin is unknown "
                       "(set at load/activation, or left by firmware or a previous driver)")
    flush_records = []
    if console_text:
        flush_records = [int(a, 16) for a in FLUSH_RECORD.findall(console_text)]
        for name, size, base in ALLOCATION.findall(console_text):
            base, size = int(base, 16), int(size)
            for addr in addresses:
                if base <= addr < base + size:
                    against.append(f"page {addr:#x} lies inside this boot's {name} at {base:#x}: "
                                   "the register points at memory the driver uses for "
                                   "something else")
    owned = [a for a in addresses if a in flush_records]
    if owned and out["stable_across_phases"]:
        out["ownership"] = "allocation-recorded"
        out["lifetime"] = ("allocation record matches and the value is stable across the sampled "
                           "phases; a free before the last phase is not excluded by these logs")
    else:
        out["ownership"] = "unproven"
        out["lifetime"] = "unknown"
        if not flush_records:
            against.append("no flush-page allocation record in the logs (the 148a29c standalone "
                           "build has no M10 flush-page allocator, Claude.md 13.2)")
    out["evidence"] = evidence
    out["not_established"] = against
    return out


def gp_get(samples):
    series = {}
    for s in samples:
        for unit, (a, g, b) in s["units"].items():
            if a[0] != "ok" or b[0] != "ok" or g[0] != "ok":
                continue
            if a[1] != b[1] or not a[1] & VALID:
                continue
            series.setdefault(f"unit{unit}/ch{a[1] & 0xfff}", []).append(
                {"phase": s["phase"], "gp_get": g[1]})
    out = {}
    for key, rows in series.items():
        values = [r["gp_get"] for r in rows]
        out[key] = {"samples": [{"phase": r["phase"], "gp_get": hex(r["gp_get"])} for r in rows],
                    "changed": len(set(values)) > 1}
    return out


def side(client_text, config_text=None, writes_text=None, console_text=None, trace_text=None,
         inner_timeout=25.0):
    samples, calls, open_calls = parse_client(client_text)
    rc = CLIENT_RC.search(config_text or "")
    trace = parse_trace(trace_text, inner_timeout) if trace_text is not None else None
    return {
        "phases": [s["phase"] for s in samples if s["complete"]],
        "phase_inside_api": {s["phase"]: s["inside"] for s in samples},
        "unreturned_api": open_calls,
        "samples": sample_status(samples, open_calls, trace, int(rc.group(1)) if rc else None),
        "bus_master": bus_master(samples, config_text),
        "failed_reads": failed_reads(samples),
        "flush": flush_report(samples, writes_text, console_text),
        "pbdma_gp_get": gp_get(samples),
        "trace": trace,
    }


def pair(stock, standalone):
    rows = []
    for phase in PHASES:
        a = phase in stock["phases"]
        b = standalone["samples"]["per_phase"][phase]["status"]
        rows.append({"phase": phase, "stock": a, "standalone": b,
                     "same_api": (stock["phase_inside_api"].get(phase)
                                  == standalone["phase_inside_api"].get(phase))
                     if a and phase in standalone["phase_inside_api"] else None})
    missing = [r["phase"] for r in rows if r["stock"] and r["standalone"] != "complete"]
    mismatched = [r["phase"] for r in rows if r["same_api"] is False]
    sa = standalone["bus_master"]["per_phase"].get("after_context", {})
    fl = standalone["flush"]
    if sa.get("bus_master") is None:
        decision = "incomplete: no standalone PCI_COMMAND at after_context"
    elif not sa["bus_master"]:
        decision = ("standalone bus master clear at after_context (stock set): next, the "
                    "single-variable bus-master trial (Claude.md 13.6)")
    elif fl.get("value") == "zero":
        decision = ("bus master set, flush register zero: next, the single-variable flush-page "
                    "trial (Claude.md 13.6)")
    elif fl.get("value") == "nonzero":
        decision = ("bus master set, flush register nonzero but ownership "
                    f"{fl.get('ownership')}: neither hypothesis excluded until the page's owner "
                    "is established; see flush.not_established")
    else:
        decision = "incomplete: flush register not read as a device value on the standalone side"
    return {"rows": rows, "standalone_missing_phases": missing,
            "api_mismatch_phases": mismatched, "decision": decision}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--stock-client", type=Path, required=True)
    p.add_argument("--stock-writes", type=Path)
    p.add_argument("--standalone-client", type=Path, required=True)
    p.add_argument("--standalone-trace", type=Path)
    p.add_argument("--standalone-config", type=Path)
    p.add_argument("--standalone-console", type=Path)
    p.add_argument("--standalone-json", type=Path)
    p.add_argument("--inner-timeout", type=float, default=25.0)
    a = p.parse_args(argv)
    read = lambda f: f.read_text(errors="replace") if f else None
    stock = side(read(a.stock_client), None, read(a.stock_writes))
    standalone = side(read(a.standalone_client), read(a.standalone_config), None,
                      read(a.standalone_console), read(a.standalone_trace), a.inner_timeout)
    out = {"stock": stock, "standalone": standalone, "paired": pair(stock, standalone)}
    if a.standalone_json:
        g = json.loads(a.standalone_json.read_text())
        out["standalone_guest"] = {k: g.get(k) for k in
                                   ("timed_out", "guest_timeout_seconds", "elapsed_ms", "qemu_rc",
                                    "guest_run_rc", "rmmod_ok", "restored_to_nvidia")}
    json.dump(out, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
