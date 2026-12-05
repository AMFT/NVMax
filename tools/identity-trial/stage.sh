set -eu
cd /tmp/m10-gr-mmu.xRoB6Adi
test ! -e identity-trial/guest-release-started
sha256sum -c identity-trial/module.sha256
echo '28ca748c4e4ebdc94912b181a38edb25ca8467c05196921f734a081c9d82e904  stock-flush-sample.so' | sha256sum -c -
old=ff510f8ca0197604e6e0fc1c01e5801b2b6386a39eae504a41a8eb43b2623131
new=adf00287f4c6a505ca285031a655daf5fa36857ed0efb4902905562ce9949bc2
file=firmware/nvidia-rs/580.178.04/gm107-board.bin
check(){ echo "$1  $2" | sha256sum -c -; }
check "$old" "$file"
check "$new" gm107-board-post-test.image
test "$(grep -c '^PASS ' identity-gate.log)" = 37
! grep -q '^FAIL ' identity-gate.log
diff <(sed -n 's/^PASS //p' initial-gate.log | sort) <(sed -n 's/^PASS //p' identity-gate.log | sort)
sed "s/$old/$new/" identity-trial/base-runner.sh > identity-trial/qualified.sh
test "$(grep -c "$new" identity-trial/qualified.sh)" = 1
backup=$(mktemp "$file.previous.XXXXXX")
cp -p -- "$file" "$backup"
trap 'mv -- "$backup" "$file"; check "$old" "$file"' EXIT
install -m 0644 gm107-board-post-test.image "$file.new"
mv -- "$file.new" "$file"
touch identity-trial/guest-release-started
RECOVERY_UNTIL=$(date -d '+1 hour' +%s) VALIDATION_LOG=identity-gate.log bash identity-trial/qualified.sh
