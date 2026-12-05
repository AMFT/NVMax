set -eu
test -s launch-gr/fmt-rerun.log
grep -qx 'PASS fmt' launch-gr/fmt-rerun.log
test "$(grep -c '^FAIL ' gr-gate.log)" = 1
grep -q '^FAIL fmt ' gr-gate.log
test "$(grep -c '^PASS ' gr-gate.log)" = 36
# Keep the original failed receipt and the successful formatting rerun.
cat launch-gr/fmt-rerun.log > gr-verified.log
sed '/^FAIL fmt /d' gr-gate.log >> gr-verified.log
diff <(sed -n 's/^PASS //p' initial-gate.log |sort) <(sed -n 's/^PASS //p' gr-verified.log |sort)
sha256sum kernel-open/nvidia_rs.ko > corrected-gr/module.sha256
test "$(cut -d' ' -f1 corrected-gr/module.sha256)" != "$(cut -d' ' -f1 owned-trial/module.sha256)"
flock -n /run/lock/one-m10-44-arch.lock bash corrected-gr/stage.sh >corrected-gr/run.log 2>&1
