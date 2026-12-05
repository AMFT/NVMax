#!/usr/bin/env python3
"""Compare the GM107 architecture information across the answers that exist.

Three answers can be compared, and they are not interchangeable:

* **the client** - the raw 16 bytes the real CUDA client received from the
  standalone driver's `0x20801701` reply, as recorded by the arch-info
  observer in the guest (`mm-arch-info-client.log`). The log may hold more
  than one reply; every one of them is compared;
* **the replay** - the documented offline replay of the original 580.178.04
  handler on the Tesla M10 (GM107) fixture, taken from the archived
  reference file. This is a documented replay, not a fresh measurement;
* **the stock** - the read-only comparator the operator ran on the already-bound
  physical M10 (`stock-measurement.log`). It is a measurement of the stock
  driver on the same chip.

The comparison does not pretend the three carry the same information:

* the replay reference carries all sixteen reply bytes, so it is compared
  with the client **byte for byte**;
* the stock receipt prints the same block as the **four little-endian u32
  words** it read - the words at offsets 0, 4, 8 and 12 - so it is compared
  on those four words. The fourth word covers bytes 12 to 15, so a
  comparison against the stock receipt reaches every byte of the block; what
  the receipt does not carry is that word's byte decomposition, which is a
  difference in reporting format and not a gap in the comparison.

A source that is missing, malformed or in disagreement makes the whole
comparison **false**. A single matching reply among several does not make it
true.

Exit code: 0 when every requested source parsed and every comparison agreed,
1 when a source was missing or malformed or two answers disagree. A usage
error exits 2.
"""
import argparse
import json
import re
import sys
from pathlib import Path

ARCH_INFO_COMMAND = 0x20801701
REPLY_BYTES = 16
FIELD_NAMES = ("architecture", "implementation", "revision", "subrevision")

# The fields each phase of the observer's log carries. A request and a reply
# carry the block; a failure carries the ioctl's return value and errno.
REQUIRED_FIELDS = {
    "in": ("seq", "cmd", "status", "size", "raw"),
    "out": ("seq", "cmd", "status", "size", "raw"),
    "fail": ("seq", "cmd", "size", "rc", "errno"),
}


def decode_reply(raw_hex):
    """The decoded bytes, the four fields and the three trailing bytes.

    The four fields are read the way the stock comparator reads them: the
    first three are u32 words at offsets 0, 4 and 8, and the fourth is the u32
    word at offset 12. That word equals the subrevision byte only while the
    three trailing bytes are zero, so the byte at offset 12 is reported
    separately as "subrevision_byte".

    Returns (bytes, fields, error). The fields carry the trailing bytes under
    the key "tail"; a source that reports only the four fields has no "tail".
    """
    try:
        raw = bytes.fromhex(raw_hex)
    except ValueError:
        return None, None, "the raw reply is not hexadecimal"
    if len(raw) != REPLY_BYTES:
        return None, None, "the raw reply is %d bytes, not %d" % (len(raw), REPLY_BYTES)
    fields = {
        "architecture": int.from_bytes(raw[0:4], "little"),
        "implementation": int.from_bytes(raw[4:8], "little"),
        "revision": int.from_bytes(raw[8:12], "little"),
        "subrevision": int.from_bytes(raw[12:16], "little"),
        "subrevision_byte": raw[12],
        "tail": list(raw[13:16]),
    }
    return raw, fields, None


def parse_client_log(path):
    """The observer's records: the requests the client made and what came back.

    The observer writes one request line and one completion line per control
    call, both carrying the same sequence number. A completion is either a
    reply (`out`) or a failure (`fail`). Every call must be complete: a
    request with no completion is a call whose outcome is unknown, and a
    failure is a call with no answer. Both are reported, and neither is
    counted as a reply.

    A record that is malformed is reported, not skipped: a malformed record
    followed by a valid one must not pass unnoticed. Every well-formed reply
    is compared, so a later disagreement cannot hide behind the first.
    """
    if not path.exists():
        return None, ["no client log at %s" % path]
    calls = {}
    problems = []
    replies = []
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        fields = line.split()
        if not fields or fields[0] not in ("in", "out", "fail"):
            continue
        phase = fields[0]
        record = {"phase": phase, "seq": None, "raw": None, "cmd": None, "status": None,
                  "size": None, "rc": None, "errno": None, "line": number}
        for field in fields:
            for key in ("seq", "raw", "cmd", "status", "size", "rc", "errno",
                        "architecture", "implementation", "revision", "subrevision"):
                if field.startswith(key + "="):
                    record[key] = field[len(key) + 1:]
                    break
        # Each phase carries its own fields: a request and a reply carry the
        # block, a failure carries the ioctl's return value and errno instead.
        for key in REQUIRED_FIELDS[phase]:
            if record[key] is None:
                problems.append("client record %d has no %s=" % (number, key))
                continue
            if key == "raw":
                continue
            try:
                record[key] = int(record[key], 0)
            except ValueError:
                problems.append("client record %d has a %s that is not a number"
                                % (number, key))
                record[key] = None
        if record["seq"] is None:
            continue
        call = calls.setdefault(record["seq"], {"request": None, "completion": None})
        if phase == "in":
            if call["request"] is not None:
                problems.append("client call %s has more than one request record"
                                % record["seq"])
            call["request"] = record
        else:
            if call["completion"] is not None:
                problems.append("client call %s has more than one completion record"
                                % record["seq"])
            call["completion"] = record

    for sequence in sorted(calls):
        call = calls[sequence]
        request = call["request"]
        completion = call["completion"]
        if request is None:
            problems.append("client call %s has no request record" % sequence)
        if completion is None:
            problems.append("client call %s has no completion record" % sequence)
            continue
        if completion["phase"] == "fail":
            problems.append("client call %s failed: the ioctl returned %s (errno %s)"
                            % (sequence, completion["rc"], completion["errno"]))
            continue
        if completion["raw"] is None:
            problems.append("client call %s has no raw=" % sequence)
            continue
        raw, decoded, error = decode_reply(completion["raw"])
        if error:
            problems.append("client call %s: %s" % (sequence, error))
            continue
        if completion["cmd"] is not None and completion["cmd"] != ARCH_INFO_COMMAND:
            problems.append("client call %s is not the architecture-information "
                            "control: cmd=%#x" % (sequence, completion["cmd"]))
            continue
        if completion["status"] is not None and completion["status"] != 0:
            problems.append("client call %s carries a nonzero RM status: %#x"
                            % (sequence, completion["status"]))
            continue
        if completion["size"] is not None and completion["size"] != REPLY_BYTES:
            problems.append("client call %s is not %d bytes: %s"
                            % (sequence, REPLY_BYTES, completion["size"]))
            continue
        replies.append({
            "seq": sequence,
            "raw": completion["raw"],
            "fields": decoded,
            "cmd": completion["cmd"],
            "rm_status": completion["status"],
            "size": completion["size"],
            "line": completion["line"],
        })
    if not replies and not problems:
        problems.append("the client log records no 'out' record")
    return replies, problems


def parse_stock_log(path):
    """The stock comparator's line: the four fields it read on the chip.

    The line is accepted only when it is the architecture-information control,
    sixteen bytes long, and both the ioctl's return value (`rc`) and the RM
    status are zero. A line that does not say so is not an answer.

    The comparator prints `rc` from the ioctl's return, and it prints the four
    fields as the four u32 words of the reply block. The fourth word covers
    bytes 12 to 15; it equals the subrevision byte only while the three
    trailing bytes are zero, and the receipt does not print that word's byte
    decomposition.
    """
    if not path.exists():
        return None, ["no stock measurement at %s" % path]
    for line in path.read_text().splitlines():
        if "UUID matched target;" not in line:
            continue
        match = re.search(
            r"cmd=(\S+)\s+size=(\d+)\s+rc=(-?\d+)\s+status=(\S+)"
            r"\s+arch=(\S+)\s+implementation=(\S+)"
            r"\s+revision=(\S+)\s+subrevision=(\S+)",
            line,
        )
        if not match:
            continue
        try:
            values = [int(match.group(index), 0) for index in range(1, 9)]
        except ValueError:
            return None, ["the stock line has a field that is not a number"]
        record = {
            "cmd": values[0],
            "size": values[1],
            "rc": values[2],
            "status": values[3],
            "fields": {
                "architecture": values[4],
                "implementation": values[5],
                "revision": values[6],
                "subrevision": values[7],
            },
        }
        problems = []
        if record["cmd"] != ARCH_INFO_COMMAND:
            problems.append("the stock line is not the architecture-information control: "
                            "cmd=%#x" % record["cmd"])
        if record["size"] != REPLY_BYTES:
            problems.append("the stock control is not %d bytes: %d"
                            % (REPLY_BYTES, record["size"]))
        if record["rc"] != 0:
            problems.append("the stock ioctl returned %d" % record["rc"])
        if record["status"] != 0:
            problems.append("the stock control carried a nonzero RM status: %#x"
                            % record["status"])
        if problems:
            return None, problems
        return record, []
    return None, ["the stock measurement has no 0x20801701 line"]


def parse_replay_reference(path):
    """The archived reference: the documented replay's sixteen reply bytes."""
    if not path.exists():
        return None, ["no replay reference at %s" % path]
    try:
        document = json.loads(path.read_text())
    except ValueError as error:
        return None, ["the replay reference is not valid JSON: %s" % error]
    if not isinstance(document, dict):
        return None, ["the replay reference is not a JSON object"]
    for key in ("reply_raw", "source_report", "source_section"):
        if not document.get(key):
            return None, ["the replay reference has no %s" % key]
    raw, decoded, error = decode_reply(document["reply_raw"])
    if error:
        return None, ["the replay reference: %s" % error]
    status = document.get("status")
    if status is None:
        return None, ["the replay reference has no status"]
    if isinstance(status, str):
        try:
            status = int(status, 0)
        except ValueError:
            return None, ["the replay reference has a status that is not a number"]
    if status != 0:
        return None, ["the replay reference reports a nonzero status: %s" % status]
    return {
        "raw": document["reply_raw"],
        "fields": decoded,
        "source_report": document["source_report"],
        "source_section": document["source_section"],
        "evidence_class": document.get("evidence_class"),
        "original_driver_sha256": document.get("original_driver_sha256"),
    }, []


def compare_pair(left_name, left, right_name, right):
    """Compare two sources on the strongest basis both of them carry.

    Every answer of one source is compared with every answer of the other,
    so a later disagreeing reply cannot hide behind an earlier matching one.
    """
    differences = []
    if left["has_bytes"] and right["has_bytes"]:
        basis = "the sixteen raw reply bytes"
        for one in left["answers"]:
            for other in right["answers"]:
                if one["bytes"] != other["bytes"]:
                    differences.append("the sixteen reply bytes")
    else:
        basis = "the four little-endian u32 words"
        for one in left["answers"]:
            for other in right["answers"]:
                for name in FIELD_NAMES:
                    if one["fields"][name] != other["fields"][name]:
                        differences.append(name)
    not_compared = []
    if not (left["has_bytes"] and right["has_bytes"]):
        for name, source in ((left_name, left), (right_name, right)):
            if not source["has_bytes"]:
                not_compared.append({
                    "what": "the fourth word's byte decomposition",
                    "because": "the %s receipt prints the word at offset 12 as one "
                               "value, not the subrevision byte and the three trailing "
                               "bytes separately" % name,
                    "affects_comparison": False,
                    "pair": [left_name, right_name],
                })
                break
    return {
        "pair": [left_name, right_name],
        "basis": basis,
        "agree": not differences,
        "differences": sorted(set(differences)),
    }, not_compared


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-log", type=Path,
                        help="the arch-info observer's log from the guest")
    parser.add_argument("--stock-log", type=Path,
                        help="the stock comparator's measurement on the chip")
    parser.add_argument("--replay-reference", type=Path,
                        help="the archived reference for the documented replay")
    parser.add_argument("--output", type=Path, help="write the comparison as JSON")
    args = parser.parse_args()

    result = {
        "command": "0x%08x" % ARCH_INFO_COMMAND,
        "reply_bytes": REPLY_BYTES,
        "sources_requested": [],
        "sources_parsed": [],
        "client": None,
        "stock": None,
        "replay": None,
        "comparisons": [],
        "not_reported_separately": [],
        "agree": False,
        "problems": [],
    }

    sources = {}

    if args.client_log:
        result["sources_requested"].append("client")
        records, problems = parse_client_log(args.client_log)
        result["problems"].extend(problems)
        if records:
            result["sources_parsed"].append("client")
            result["client"] = records
            sources["client"] = {
                "has_bytes": True,
                "answers": [{"bytes": bytes.fromhex(record["raw"]),
                             "fields": record["fields"]}
                            for record in records],
            }
    if args.stock_log:
        result["sources_requested"].append("stock")
        stock, problems = parse_stock_log(args.stock_log)
        result["problems"].extend(problems)
        if stock is not None:
            result["sources_parsed"].append("stock")
            result["stock"] = stock
            sources["stock"] = {
                "has_bytes": False,
                "answers": [{"bytes": None, "fields": stock["fields"]}],
            }
    if args.replay_reference:
        result["sources_requested"].append("replay")
        replay, problems = parse_replay_reference(args.replay_reference)
        result["problems"].extend(problems)
        if replay is not None:
            result["sources_parsed"].append("replay")
            result["replay"] = replay
            sources["replay"] = {
                "has_bytes": True,
                "answers": [{"bytes": bytes.fromhex(replay["raw"]),
                             "fields": replay["fields"]}],
            }

    names = list(sources)
    for index, left_name in enumerate(names):
        for right_name in names[index + 1:]:
            comparison, not_compared = compare_pair(
                left_name, sources[left_name], right_name, sources[right_name])
            result["comparisons"].append(comparison)
            result["not_reported_separately"].extend(not_compared)

    if len(result["sources_requested"]) < 2:
        result["problems"].append(
            "at least two sources are needed to compare; %d were given"
            % len(result["sources_requested"]))
    elif len(result["sources_parsed"]) < len(result["sources_requested"]):
        result["problems"].append(
            "only %d of %d requested sources parsed"
            % (len(result["sources_parsed"]), len(result["sources_requested"])))

    for comparison in result["comparisons"]:
        if not comparison["agree"]:
            result["problems"].append(
                "the %s and the %s answers disagree on %s"
                % (comparison["pair"][0], comparison["pair"][1],
                   ", ".join(comparison["differences"]) or comparison["basis"]))

    result["agree"] = bool(
        len(result["sources_requested"]) >= 2
        and len(result["sources_parsed"]) == len(result["sources_requested"])
        and result["comparisons"]
        and not result["problems"]
        and all(comparison["agree"] for comparison in result["comparisons"]))

    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n")

    print(json.dumps(result, indent=2))
    if result["problems"]:
        for problem in result["problems"]:
            print("PROBLEM: %s" % problem, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
