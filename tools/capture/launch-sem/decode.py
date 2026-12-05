"""Print semaphore submit methods from the synthetic client's owned pushbuffers."""
import sys
from collections import defaultdict
bound = defaultdict(dict)
for line in open(sys.argv[1]):
    if not line.startswith("PB "):
        continue
    _, ch, idx, base, *raw = line.split()
    words = [int(x, 16) for x in raw]
    group = bound[ch]
    pos = 0
    while pos < len(words):
        before = pos
        h = words[pos]
        pos += 1
        if not h:
            continue
        op, count, sub, meth = h >> 29, (h >> 16) & 0x1fff, (h >> 13) & 7, (h & 0x1fff)*4
        if op == 4:
            args = [count]
        elif op in (1,3,5) and pos+count<=len(words):
            args=words[pos:pos+count]
            pos+=count
        else:
            break
        for j, val in enumerate(args):
            m=meth+(4*j if op==1 else 4 if op==5 and j else 0)
            if m==0: group[sub]=hex(val)
            if m in (0x10,0x14,0x18,0x1c,0x1b00,0x1b04,0x1b08,0x1b0c,0x240,0x244,0x248,0x300):
                print(ch,idx,hex(int(base,16)+4*before),sub,group.get(sub,'?'),hex(m),hex(val))
