"""Pure metadata checks; no host binding, QEMU or devices."""
import unittest
from probe import check_inventory


HOST = {'bdf':'0000:44:00.0', 'iommu_group':10, 'bars':{'0':16777216,'1':268435456,'3':33554432}}
GUEST = '0000:01:00.0'
CAPS = 'link_speed_code=3 link_width=8 max_link_speed_code=3 max_link_width=16 flr_cap=0 bar1_rebar_sizes=0x0'
MARKER = 'mode=inventory-only vendor=10de device=13bd subsystem=10de:118f bar0_bytes=16777216 bar1_bytes=268435456 bar3_bytes=33554432'
CHIP = 'boot0=0x117000a1 chipset=0x117 revision=0xa1 model=GM107'


def fixture():
    sizes = [(0x80000000,16777216),(0x90000000,268435456),(0,0),(0xb0000000,33554432),(0,0),(0,0)]
    bars = []
    for i,(base,n) in enumerate(sizes):
        bars.append(['BAR',GUEST,str(i),hex(base),hex(base+n-1 if n else 0),hex(0x200 if n else 0)])
    return [['GPU',GUEST,'0x13bd','0x030000','0000:00:04.0'],*bars,
            ['BOUND',GUEST,'nvidia_rs'],['MARKER',GUEST,MARKER],['CAPS',GUEST,CAPS],
            ['RELEASED',GUEST]]


class VerifyTests(unittest.TestCase):
    def test_actual_inventory_and_explicit_chip(self):
        events = fixture()
        self.assertEqual(check_inventory(events,[HOST],False)[0]['assigned_bytes'], HOST['bars'])
        with self.assertRaises(ValueError):
            check_inventory(events,[HOST],True)
        events.append(['CHIP',GUEST,CHIP])
        self.assertEqual(check_inventory(events,[HOST],True)[0]['chip']['model'], 'GM107')
        with self.assertRaises(ValueError):
            check_inventory(events,[HOST],False)

    def test_capacity_requires_expected_physical_memory_and_consistent_partitions(self):
        events = fixture() + [['CHIP',GUEST,CHIP]]
        payload = 'fbps=2 fbpas=4 disabled=0xfffffff0 active_fbps=2 active_fbpas=4 physical_mib=8192 common_mib=8192 mixed_mib=0'
        def verify(value):
            rows = events + [['VRAM', GUEST, value]]
            return check_inventory(rows, [HOST], True, True)[0]['vram_capacity']
        self.assertEqual(verify(payload)['physical_mib'], 8192)
        for bad in (payload.replace('8192', '16384'), payload.replace('active_fbpas=4','active_fbpas=3'),
                    payload.replace('mixed_mib=0','mixed_mib=1')):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                verify(bad)
        with self.assertRaises(ValueError):
            check_inventory(events,[HOST],True,True)
        with self.assertRaises(ValueError):
            check_inventory(events + [['VRAM',GUEST,payload]],[HOST],True)

    def test_missing_attachment_marker_teardown_or_wrong_mapping(self):
        for kind in ('GPU','BOUND','MARKER','CAPS','RELEASED'):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                check_inventory([r for r in fixture() if r[0]!=kind],[HOST],False)
        events=fixture()
        events[0][-1]='0000:00:05.0'
        with self.assertRaises(ValueError):
            check_inventory(events,[HOST],False)

    def test_mismatched_bar_or_marker_cannot_pass(self):
        events=fixture()
        events[1][4]='0x80501000'
        with self.assertRaises(ValueError):
            check_inventory(events,[HOST],False)
        events=fixture()
        for row in events:
            if row[0]=='MARKER':
                row[2]=row[2].replace('inventory-only','runtime')
        with self.assertRaises(ValueError):
            check_inventory(events,[HOST],False)


if __name__=='__main__':
    unittest.main()
