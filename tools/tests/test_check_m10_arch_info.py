#!/usr/bin/env python3
"""Tests for tools/check_m10_arch_info.py.

Every case runs the checker as a subprocess and asserts what it must accept and
what it must refuse. The assertions are strict on purpose: a checker that does
not run at all must not be able to satisfy a negative case.

* a positive case must exit 0, report `agree` as true and list no problems;
* a negative case must exit exactly 1, report `agree` as false and name the
  problem that caused it;
* anything else - no JSON on stdout, an exit code that is neither 0 nor 1 -
  is a **harness** failure, and the harness failure prints the checker's
  stderr so the cause is visible.

A case that expects the checker to refuse must not pass because the checker
was missing, unrunnable or broken.
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parent
CHECKER = TOOLS / "check_m10_arch_info.py"
REFERENCE = ROOT / "evidence" / "2026-12-03-m10-arch-info-a56e7d8-replay" / \
    "replay-reference.json"
REPORT = ROOT / "reports" / "maxwell-arch-info-0x20801701.md"

GOOD_RAW = "1001000007000000a200000002000000"
GOOD_STOCK = ("UUID matched target; cmd=0x20801701 size=16 rc=0 status=0 "
              "arch=0x110 implementation=0x7 revision=0xa2 subrevision=0x2\n")


def client_record(phase, seq, raw=GOOD_RAW, status=0, cmd="0x20801701", size=16):
    return (f"{phase} seq={seq} cmd={cmd} status={status} size={size} raw={raw} "
            "architecture=0x110 implementation=0x7 revision=0xa2 subrevision=0x2\n")


def client_log(raw=GOOD_RAW, status=0, cmd="0x20801701", size=16, seq=1):
    """A complete control call: the request the client sent and the reply."""
    return (client_record("in", seq, raw=GOOD_RAW, cmd=cmd, size=size) +
            client_record("out", seq, raw=raw, status=status, cmd=cmd, size=size))


def failed_call(seq=2, rc=-1, failure=5, cmd="0x20801701", size=16):
    """A control call whose ioctl did not come back."""
    return (client_record("in", seq, raw="a5" * 16, cmd=cmd, size=size) +
            f"fail seq={seq} cmd={cmd} size={size} rc={rc} errno={failure}\n")


def unmatched_request(seq=2, cmd="0x20801701", size=16):
    """A control call whose completion was never written."""
    return client_record("in", seq, raw="a5" * 16, cmd=cmd, size=size)


def with_subrevision(raw, value):
    """The same reply with a different subrevision byte at offset 12."""
    return raw[:24] + "%02x" % value + raw[26:]


def with_byte(raw, index, value):
    """The same reply with a different byte at `index`."""
    return raw[:2 * index] + "%02x" % value + raw[2 * index + 2:]


def run(tmp, client=None, stock=None, replay=None, missing=()):
    """Run the checker. Returns (returncode, payload or None, stderr).

    A name in `missing` is requested as an option but points at a file that was
    never written, so the case exercises a missing source rather than an
    omitted option.
    """
    args = []
    if client is not None or "client" in missing:
        path = tmp / ("absent-client.log" if "client" in missing else "client.log")
        if "client" not in missing:
            path.write_text(client)
        args += ["--client-log", str(path)]
    if stock is not None or "stock" in missing:
        path = tmp / ("absent-stock.log" if "stock" in missing else "stock.log")
        if "stock" not in missing:
            path.write_text(stock)
        args += ["--stock-log", str(path)]
    if replay is not None or "replay" in missing:
        path = tmp / ("absent-replay.json" if "replay" in missing else "replay.json")
        if "replay" not in missing:
            path.write_text(replay if isinstance(replay, str) else json.dumps(replay))
        args += ["--replay-reference", str(path)]
    result = subprocess.run([sys.executable, str(CHECKER)] + args,
                            capture_output=True, text=True)
    payload = None
    if result.stdout.strip():
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            payload = None
    return result.returncode, payload, result.stderr


def first_replay_row(report_text):
    """The first reply row of section 5 and the request line above it.

    Section 5 records the observation as a block of rows, the first of which is
    the cache-empty request:
        1st request (cache empty)   status=0x0 handler_ran=1
                                    reply    = 10 01 00 00 ...
    """
    lines = report_text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("reply") or "=" not in stripped:
            continue
        payload = stripped.split("=", 1)[1].strip()
        request = lines[index - 1].strip() if index else ""
        return payload, request
    return None, None


def main():
    failures = []
    harness = []

    def record(name, ok, detail=""):
        if ok:
            print("PASS %s" % name)
        else:
            print("FAIL %s %s" % (name, detail))
            failures.append(name)

    def expect(tmp, name, expected_rc, expected_agree, needles=(), **kwargs):
        rc, payload, stderr = run(tmp, **kwargs)
        if payload is None:
            harness.append(name)
            print("HARNESS %s: the checker printed no JSON on stdout "
                  "(exit %s)\n%s" % (name, rc, stderr))
            return None
        if rc not in (0, 1):
            harness.append(name)
            print("HARNESS %s: the checker exited %s, which is neither 0 nor 1\n%s"
                  % (name, rc, stderr))
            return payload
        problems = payload.get("problems") or []
        ok = rc == expected_rc and payload.get("agree") is expected_agree
        detail = "rc=%s (expected %s) agree=%s (expected %s) problems=%s" % (
            rc, expected_rc, payload.get("agree"), expected_agree, problems)
        if ok:
            for needle in needles:
                if not any(needle in problem for problem in problems):
                    ok = False
                    detail = "no problem named %r; problems=%s" % (needle, problems)
                    break
        record(name, ok, detail)
        return payload

    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        reference = json.loads(REFERENCE.read_text())

        # --- the three sources ---------------------------------------------
        payload = expect(tmp, "the three sources agreeing pass", 0, True,
                         client=client_log(), stock=GOOD_STOCK, replay=reference)
        if payload is not None:
            bases = {tuple(comparison["pair"]): comparison["basis"]
                     for comparison in payload["comparisons"]}
            record("the client and the replay are compared byte for byte",
                   bases.get(("client", "replay")) == "the sixteen raw reply bytes",
                   "bases=%s" % bases)
            record("the stock and the replay are compared on the four words",
                   bases.get(("stock", "replay")) == "the four little-endian u32 words",
                   "bases=%s" % bases)
            record("the stock receipt's fourth word is reported as one value",
                   any(item["what"] == "the fourth word's byte decomposition"
                       and item["pair"] == ["stock", "replay"]
                       and item["affects_comparison"] is False
                       for item in payload["not_reported_separately"]),
                   "not_reported_separately=%s" % payload["not_reported_separately"])

        # --- pairs ----------------------------------------------------------
        expect(tmp, "the client and the replay alone can agree", 0, True,
               client=client_log(), replay=reference)
        expect(tmp, "the client and the stock alone can agree", 0, True,
               client=client_log(), stock=GOOD_STOCK)
        expect(tmp, "the stock and the replay alone can agree", 0, True,
               stock=GOOD_STOCK, replay=reference)

        # --- every client reply is compared, not only the first -------------
        expect(tmp, "two matching client replies agree", 0, True,
               client=client_log() + client_log(seq=2), stock=GOOD_STOCK, replay=reference)
        expect(tmp, "a matching first reply does not hide a mismatching second", 1,
               False, needles=("disagree",),
               client=client_log() + client_log(seq=2, raw="a5" * 16), stock=GOOD_STOCK,
               replay=reference)
        expect(tmp, "a mismatching first reply is refused even if a later one matches",
               1, False, needles=("disagree",),
               client=client_log(raw="a5" * 16) + client_log(seq=2), stock=GOOD_STOCK,
               replay=reference)

        # --- every client call is accounted for --------------------------------
        expect(tmp, "a matching reply followed by a failed call is refused", 1, False,
               needles=("failed",),
               client=client_log() + failed_call(), stock=GOOD_STOCK, replay=reference)
        expect(tmp, "a matching reply followed by an unmatched request is refused", 1,
               False, needles=("no completion record",),
               client=client_log() + unmatched_request(), stock=GOOD_STOCK,
               replay=reference)
        expect(tmp, "a failed call on its own is refused", 1, False,
               needles=("failed",),
               client=failed_call(), stock=GOOD_STOCK, replay=reference)
        expect(tmp, "a reply with no request is refused", 1, False,
               needles=("no request record",),
               client=client_record("out", 1), stock=GOOD_STOCK, replay=reference)

        # --- disagreements ---------------------------------------------------
        expect(tmp, "client bytes that differ from the replay are refused", 1, False,
               needles=("disagree",),
               client=client_log(raw="a5" * 16), stock=GOOD_STOCK, replay=reference)
        expect(tmp, "a client tail that is not three zero bytes is refused", 1, False,
               needles=("disagree",),
               client=client_log(raw=GOOD_RAW[:-6] + "010101"), stock=GOOD_STOCK,
               replay=reference)
        expect(tmp, "a client subrevision that differs is refused", 1, False,
               needles=("disagree",),
               client=client_log(raw=with_subrevision(GOOD_RAW, 3)), stock=GOOD_STOCK,
               replay=reference)

        # The fourth word covers bytes 12 to 15, so a difference in the trailing
        # bytes is caught against the stock receipt alone, with no replay in the
        # comparison. The client's word is 0x102; the stock reports 0x2.
        expect(tmp, "a trailing byte that differs is refused against the stock alone",
               1, False, needles=("disagree",),
               client=client_log(raw=with_byte(GOOD_RAW, 13, 0x01)), stock=GOOD_STOCK)

        # --- malformed client records ----------------------------------------
        expect(tmp, "a client record with no raw= is refused", 1, False,
               needles=("has no raw=",),
               client="out seq=1 cmd=0x20801701 status=0 size=16\n", stock=GOOD_STOCK,
               replay=reference)
        expect(tmp, "a malformed client record before a valid one is refused", 1, False,
               needles=("has no raw=",),
               client="out seq=1 cmd=0x20801701 status=0 size=16\n" + client_log(seq=2),
               stock=GOOD_STOCK, replay=reference)
        expect(tmp, "a client record with a non-hex raw= is refused", 1, False,
               needles=("hexadecimal",),
               client=client_record("out", 1, raw="zzzz"), stock=GOOD_STOCK,
               replay=reference)
        expect(tmp, "a client record that is not sixteen bytes is refused", 1, False,
               needles=("bytes",),
               client=client_log(raw=GOOD_RAW[:24]), stock=GOOD_STOCK, replay=reference)
        expect(tmp, "a client record for another command is refused", 1, False,
               needles=("architecture-information control",),
               client=client_log(cmd="0x20800102"), stock=GOOD_STOCK, replay=reference)
        expect(tmp, "a nonzero client RM status is refused", 1, False,
               needles=("RM status",),
               client=client_log(status=0x56), stock=GOOD_STOCK, replay=reference)
        expect(tmp, "an 'in' record alone is not a reply", 1, False,
               needles=("no completion record",),
               client=client_record("in", 1), stock=GOOD_STOCK, replay=reference)
        expect(tmp, "an empty client log is refused", 1, False,
               needles=("no 'out' record",),
               client="", stock=GOOD_STOCK, replay=reference)

        # --- malformed stock records -----------------------------------------
        expect(tmp, "a nonzero stock RM status is refused", 1, False,
               needles=("status",),
               client=client_log(), stock=GOOD_STOCK.replace("status=0", "status=0x56"),
               replay=reference)
        expect(tmp, "a nonzero stock ioctl return is refused", 1, False,
               needles=("ioctl returned",),
               client=client_log(), stock=GOOD_STOCK.replace("rc=0", "rc=1"),
               replay=reference)
        expect(tmp, "a stock control for another command is refused", 1, False,
               needles=("architecture-information control",),
               client=client_log(), stock=GOOD_STOCK.replace("cmd=0x20801701",
                                                              "cmd=0x20800102"),
               replay=reference)
        expect(tmp, "a stock control of the wrong size is refused", 1, False,
               needles=("bytes",),
               client=client_log(), stock=GOOD_STOCK.replace("size=16", "size=12"),
               replay=reference)
        expect(tmp, "a stock line without the UUID marker is refused", 1, False,
               needles=("stock",),
               client=client_log(), stock=GOOD_STOCK.replace("UUID matched target; ", ""),
               replay=reference)
        expect(tmp, "a stock log without the control is refused", 1, False,
               needles=("stock",),
               client=client_log(), stock="nothing here\n", replay=reference)
        expect(tmp, "a stock field that differs is refused", 1, False,
               needles=("disagree",),
               client=client_log(),
               stock=GOOD_STOCK.replace("subrevision=0x2", "subrevision=0x3"),
               replay=reference)

        # --- malformed replay references ---------------------------------------
        broken = dict(reference)
        broken["reply_raw"] = "a5" * 16
        expect(tmp, "a replay reference with other bytes is refused", 1, False,
               needles=("disagree",),
               client=client_log(), stock=GOOD_STOCK, replay=broken)
        broken = dict(reference)
        broken["status"] = "0x56"
        expect(tmp, "a replay reference with a nonzero status is refused", 1, False,
               needles=("status",),
               client=client_log(), stock=GOOD_STOCK, replay=broken)
        broken = dict(reference)
        del broken["source_report"]
        expect(tmp, "a replay reference without its source is refused", 1, False,
               needles=("source_report",),
               client=client_log(), stock=GOOD_STOCK, replay=broken)
        expect(tmp, "a replay reference that is not JSON is refused", 1, False,
               needles=("JSON",),
               client=client_log(), stock=GOOD_STOCK, replay="{not json")

        # --- missing sources ----------------------------------------------------
        expect(tmp, "a missing client log is refused", 1, False,
               needles=("client log",),
               missing=("client",), stock=GOOD_STOCK, replay=reference)
        expect(tmp, "a missing stock measurement is refused", 1, False,
               needles=("stock",),
               client=client_log(), missing=("stock",), replay=reference)
        expect(tmp, "a missing replay reference is refused", 1, False,
               needles=("replay reference",),
               client=client_log(), stock=GOOD_STOCK, missing=("replay",))
        expect(tmp, "only one source is refused", 1, False,
               needles=("at least two sources",), stock=GOOD_STOCK, replay=None)
        expect(tmp, "no source at all is refused", 1, False,
               needles=("at least two sources",))

        # --- the reference matches the report it cites -----------------------------
        report = REPORT.read_text()
        payload, request = first_replay_row(report)
        record("the cited report still records a reply row",
               payload is not None, "report=%s" % REFERENCE)
        if payload is not None:
            record("the archived reference's bytes are the report's first reply row",
                   bytes.fromhex(payload.replace(" ", "")) == bytes.fromhex(
                       reference["reply_raw"]),
                   "report row=%r reference=%r" % (payload, reference["reply_raw"]))
            record("the archived reference's byte row and its hex string agree",
                   bytes.fromhex(reference["reply_spaced"].replace(" ", "")) ==
                   bytes.fromhex(reference["reply_raw"]),
                   "spaced=%r raw=%r" % (reference["reply_spaced"], reference["reply_raw"]))
            record("the archived reference's status is the report's first request",
                   "status=0x0" in request and int(reference["status"], 0) == 0,
                   "request=%r status=%r" % (request, reference["status"]))
        record("the archived reference's decoded fields match its own byte row",
               all(int(value, 0) == decoded
                   for value, decoded in zip(
                       [reference["fields"][name] for name in
                        ("architecture", "implementation", "revision", "subrevision")],
                       [0x110, 7, 0xA2, 2])),
               "fields=%s" % reference["fields"])

    print("\n%d failure(s), %d harness failure(s)" % (len(failures), len(harness)))
    return 1 if failures or harness else 0


if __name__ == "__main__":
    sys.exit(main())
