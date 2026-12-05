"""Replay two compute-policy getters on the archived M10 fixture, without hardware."""
from struct import pack, pack_into

from check_gm107_fb_info import E, m10_fixture


def check_mode(owner, rule, status):
    case, _, _ = m10_fixture()
    if rule is not None:
        E.wd(case.gpu + 0x1e2c, rule)
    request = b"\xa5" * 4
    rc, reply = case.control(case.client, getattr(case, owner), 0x20800131, params=request)
    assert rc == status
    assert reply == (request if status else pack("<I", rule or 0))


def check_table(indices, seeded, status):
    case, _, _ = m10_fixture()
    if seeded:
        for index in range(41):
            E.wb(case.gpu + 0x6d66 + index, 100 + index)
    request = bytearray([0xa5]) * 332
    pack_into("<I", request, 0, len(indices))
    for i, index in enumerate(indices):
        pack_into("<I", request, 4 + 8 * i, index)
    expected = request.copy()
    if not status:
        for i, index in enumerate(indices):
            pack_into("<I", expected, 8 + 8 * i, 100 + index if seeded else 0)
    rc, reply = case.control(case.client, case.subdevice, 0x20808159, params=bytes(request))
    assert (rc, reply) == (status, bytes(expected))


def check_initialized_table(guard_offset, expected_policy):
    # Run the original producer before the getter. Reading a fresh fixture's
    # zero-initialized memory alone does not establish its configured policy.
    case, _, _ = m10_fixture()
    assert E.d(case.gpu + 0xcee) & 0xffff == 0x13bd
    # Either guard skips the final policy override in the original initializer.
    if guard_offset is not None:
        E.wb(case.gpu + guard_offset, 1)
    assert E.call("_nv030852rm", case.gpu) == 0
    request = bytearray(332)
    pack_into("<I", request, 0, 41)
    expected = request.copy()
    # Selectors left in the original's third state on this fixture.
    third_state = {7, 8, 9, 13, 14, 18, 19, 21, *range(24, 37)}
    for i in range(41):
        pack_into("<I", request, 4 + 8 * i, i)
        pack_into("<II", expected, 4 + 8 * i, i, 2 if i in third_state else expected_policy)
    rc, reply = case.control(case.client, case.subdevice, 0x20808159, params=bytes(request))
    assert (rc, reply) == (0, bytes(expected))


if __name__ == "__main__":
    for rule in (None, 1, 2, 3):
        check_mode("subdevice", rule, 0)
    for owner in ("device", "client"):
        check_mode(owner, None, 0x56)
    check_table(range(41), False, 0)
    check_table([12, 37, 12], True, 0)
    check_table([12, 41, 37], True, 0x1f)
    check_table([], False, 0x1f)
    for guard, expected_policy in ((None, 1), (0x90e, 0), (0x4de2, 0)):
        check_initialized_table(guard, expected_policy)
    print("GM107 original-instruction replay passed (fixture values only).")
