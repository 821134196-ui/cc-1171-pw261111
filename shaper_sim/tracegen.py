#!/usr/bin/env python3
"""生成重放流量 trace：突发 on/off + 混合包长。

输出 CSV: time,flow,pkt_id,size_bytes,phase
同一份 trace 会被两种整形方案（固定隔离 / 两级借用）原样重放。
"""
import csv
import os
import random

RATE_HIGH = 1_000_000_000
RATE_LOW = 200_000_000
T_DROP = 1.0
T_RECOVER = 3.0
TRACE_END = 3.9

# 大象流 f0：各阶段期望发包速率 (bps)
ELEPHANT = {
    "p1": 800_000_000,   # 高速期 on 期速率
    "p2": 150_000_000,   # 降速期稳态：+三小流 ~190Mbps，略低于 200Mbps 链路
    "p3": 220_000_000,   # 恢复后
}
# p2 内的瞬时突发（起点 s, 时长 s, 速率 bps）：制造短暂超载，
# 用来消耗高速期攒下的共享突发额度并冲击队列
P2_BURSTS = [(1.15, 0.15, 600_000_000), (2.10, 0.15, 600_000_000)]
# 混合包长分布 (字节, 权重)
SIZE_MIX = ((1500, 70), (700, 15), (200, 10), (40, 5))

MICE = [
    # flow, start, total_bytes, offered_bps, size range
    ("f1", 0.30, 40_000, 25_000_000, (128, 256)),
    ("f2", 1.10, 60_000, 25_000_000, (64, 512)),
    ("f3", 1.85, 60_000, 25_000_000, (64, 512)),
]


def phase_of(t):
    if t < T_DROP:
        return "p1"
    if t < T_RECOVER:
        return "p2"
    return "p3"


def pick_size(rng):
    sizes, weights = zip(*SIZE_MIX)
    return rng.choices(sizes, weights=weights, k=1)[0]


def p2_rate(t):
    for start, dur, rate in P2_BURSTS:
        if start <= t < start + dur:
            return rate
    return ELEPHANT["p2"]


def gen_elephant(rng):
    """on/off 突发：p1 内 80ms on / 30ms off；p2 稳态+瞬时突发；p3 持续发送。"""
    pkts = []
    t = 0.02
    pid = 0
    on_until = 0.0
    off_until = 0.0
    while t < TRACE_END:
        ph = phase_of(t)
        if ph == "p1":
            if t >= off_until and t >= on_until:
                on_until = t + 0.08
                off_until = on_until + 0.03
            if t >= on_until:  # off 静默期，跳到下一个 on
                t = off_until
                continue
        size = pick_size(rng)
        rate = p2_rate(t) if ph == "p2" else ELEPHANT[ph]
        gap = (size * 8 / rate) * rng.uniform(0.7, 1.3)
        pkts.append((t, "f0", pid, size, ph))
        pid += 1
        t += gap
    return pkts


def gen_mouse(rng, name, start, total_bytes, rate, size_range):
    pkts = []
    t = start
    pid = 0
    sent = 0
    while sent < total_bytes and t < TRACE_END:
        size = rng.randint(*size_range)
        gap = (size * 8 / rate) * rng.uniform(0.8, 1.2)
        pkts.append((t, name, pid, size, phase_of(t)))
        pid += 1
        sent += size
        t += gap
    return pkts


def main(out_path):
    rng = random.Random(20261201)
    all_pkts = gen_elephant(rng)
    for args in MICE:
        all_pkts.extend(gen_mouse(rng, *args))
    all_pkts.sort(key=lambda p: (p[0], p[1], p[2]))

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time", "flow", "pkt_id", "size_bytes", "phase"])
        w.writerows(all_pkts)

    # trace 摘要
    by_flow = {}
    for t, flow, pid, size, ph in all_pkts:
        d = by_flow.setdefault(flow, {"pkts": 0, "bytes": 0, "ph": {}})
        d["pkts"] += 1
        d["bytes"] += size
        d["ph"][ph] = d["ph"].get(ph, 0) + size
    print(f"trace -> {out_path}  共 {len(all_pkts)} 包")
    for flow in sorted(by_flow):
        d = by_flow[flow]
        phb = ", ".join(f"{k}={v}B" for k, v in sorted(d["ph"].items()))
        print(f"  {flow}: {d['pkts']} 包, {d['bytes']} 字节 ({phb})")


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    main(os.path.join(here, "traces", "trace.csv"))
