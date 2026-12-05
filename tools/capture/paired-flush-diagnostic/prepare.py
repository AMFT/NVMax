#!/usr/bin/env python3
"""Derive the paired standalone runner from the exact 148a29c short-timeout runner.

Usage: prepare.py SOURCE_RUNNER OUTPUT_RUNNER
SOURCE_RUNNER is coordinator/phase1-traces/runner-shortfb.sh (the runner that
produced 20261204-130849-3600443). The source is not modified.

Changes, and only these (each is asserted to apply exactly once):
  1. guest_limit 45 -> 150, the stock comparison run's value, so a slow client
     is not cut by the whole-guest deadline (Claude.md section 12).
  2. The guest --cmd becomes /repo/paired-flush-command.sh, which runs the same
     client invocation with the identical stock sampler (stock-flush-sample.so,
     built from stock-flush-comparison/sample.c) appended to LD_PRELOAD, and
     takes PCI config snapshots before and after the client.
  3. The sampler and the guest command are required in the repository root,
     their sha256 recorded, and the new artifact must not pre-exist.
Unchanged: modparams (short GPU timeout build, m10 flags), module and client
sha256 checks, validation gate, quiet interval, restoration and verdict.
"""
import sys
from pathlib import Path

GUEST_LIMIT_OLD = "guest_limit=45\n"
GUEST_LIMIT_NEW = "guest_limit=150\n"
MODPARAMS = '--modparams "m10_test_engine_enable=1 m10_init_ring=1 m10_cold_board=1 m10_verified_end=0x1fb8b0000"'
NEW_ARGS = ('args=(' + MODPARAMS + ' --cmd "export GPU_BDF GPU_COUNT; '
            '/bin/sh /repo/paired-flush-command.sh $tag")\n')
OBSERVER_SHA = 'observer_sha=$(sha256sum "$observer" | cut -d\' \' -f1)\n'
SAMPLER_BLOCK = '''
# Paired flush/bus-master diagnostic (Claude.md sections 14-15). The sampler is
# the identical stock cu* preload (no constructor, no signal handlers) appended
# after the observer; the guest command is the 148a29c client invocation with
# that preload. Both are recorded by digest.
sampler=stock-flush-sample.so
test -f "$sampler" || { echo "missing $sampler" >&2; exit 2; }
test -f paired-flush-command.sh || { echo "missing paired-flush-command.sh" >&2; exit 2; }
sampler_sha=$(sha256sum "$sampler" | cut -d' ' -f1)
command_sha=$(sha256sum paired-flush-command.sh | cut -d' ' -f1)
test ! -e "paired-config-$tag.txt" || { echo "paired-config-$tag.txt already exists" >&2; exit 2; }
'''
FINAL_ECHO = 'echo "trial artifacts: $arch_log (observer sha256 $observer_sha), $comparison, $level_log"\n'
FINAL_ECHO_NEW = ('echo "trial artifacts: $arch_log (observer sha256 $observer_sha), $comparison, $level_log, '
                  'paired-config-$tag.txt (sampler $sampler sha256 $sampler_sha, command sha256 $command_sha)"\n')


def derive(text: str) -> str:
    def once(old, new, s):
        count = s.count(old)
        if count != 1:
            raise SystemExit(f"expected exactly one {old[:60]!r}, found {count}")
        return s.replace(old, new)

    text = once(GUEST_LIMIT_OLD, GUEST_LIMIT_NEW, text)
    lines = text.splitlines(keepends=True)
    args = [i for i, line in enumerate(lines) if line.startswith("args=(" + MODPARAMS)]
    if len(args) != 1:
        raise SystemExit(f"expected one guest args line, found {len(args)}")
    old_args = lines[args[0]]
    for required in ("timeout 25 /usr/bin/strace -ttt -T -f -yy -s 96",
                     "-E LD_PRELOAD=/repo/$observer", "native-hello-words", "8675309"):
        if required not in old_args:
            raise SystemExit(f"source client invocation lacks {required!r}; not the 148a29c runner")
    lines[args[0]] = NEW_ARGS
    text = "".join(lines)
    text = once(OBSERVER_SHA, OBSERVER_SHA + SAMPLER_BLOCK, text)
    text = once(FINAL_ECHO, FINAL_ECHO_NEW, text)
    return text


if __name__ == "__main__":
    source, output = map(Path, sys.argv[1:3])
    Path(output).write_text(derive(source.read_text()))
    Path(output).chmod(0o755)
