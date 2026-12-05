import unittest

from run_vfio_guest import gm107_runtime_teardown


class RuntimeTeardownTest(unittest.TestCase):
    def test_requires_matching_chip_status_and_module_removal(self):
        device = "0000:01:00.0"
        def note(code, value, bdf=device):
            return f"[1.000] nvidia_rs {bdf}: bringup note {code} {value:08x}\n"

        active = note("4c470001", 0x18) + note("4c470002", 3)
        ready = note("4d430013", 0)
        removed = "NV_RS_VFIO_RMMOD_OK\n"
        self.assertIsNone(gm107_runtime_teardown(ready + removed))
        self.assertTrue(gm107_runtime_teardown(active + ready + removed))
        self.assertFalse(gm107_runtime_teardown(active + ready))
        self.assertFalse(gm107_runtime_teardown(active + removed + ready))
        self.assertFalse(gm107_runtime_teardown(active + ready + note("4c470002", 3) + removed))
        self.assertFalse(gm107_runtime_teardown(active + note("4d430013", 1) + removed))
        self.assertFalse(gm107_runtime_teardown(active + note("4d430013", 0, "0000:02:00.0") + removed))


if __name__ == "__main__":
    unittest.main()
