#!/usr/bin/env python3
"""整形器核心语义测试（合成小场景，确定性断言）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from simulator import (Simulator, CIR, CBS_BYTES, QUEUE_CAP_BYTES,
                       RATE_HIGH, RATE_LOW, RATE_DROP_T, RECOVER_T)

FAILS = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name} {detail}")
    if not cond:
        FAILS.append(name)


def make_arrivals(spec):
    """spec: [(t, flow, pid, size, phase)]"""
    return spec


def run(mode, spec, end=0.5):
    return Simulator(mode, make_arrivals(spec)).run(end)


# 1. borrow 模式入口永不丢（队列未满时）
spec = [(0.01 + i * 0.0001, "f0", i, 1500, "p1") for i in range(50)]
r = run("borrow", spec)
check("borrow 入口零丢包",
      all(loc != "entry" for _, _, _, loc, _ in r["drops"]))
check("borrow 小负载下无丢包", len(r["drops"]) == 0)

# 2. fixed 模式超出 PIR 的包在入口丢
spec = [(0.01 + i * 0.00001, "f0", i, 1500, "p1") for i in range(2000)]
r = run("fixed", spec, end=0.1)
entry_drops = [d for d in r["drops"] if d[3] == "entry"]
check("fixed 存在入口 policer 丢包", len(entry_drops) > 0,
      f"({len(entry_drops)} 个)")

# 3. 绿牌桶保障小流最低速率：小流全部标绿
spec = []
t = 0.02
for i in range(100):  # 100 个 200B，间隔 0.1ms ≈ 16Mbps，略高于 10Mbps CIR
    spec.append((t, "f1", i, 200, "p1"))
    t += 0.0001
r = run("borrow", spec, end=0.1)
green = sum(s for _, f, s, c, ph, d in r["sent"] if f == "f1" and c == "green")
check("小流初始 CBS 覆盖突发、全部绿包",
      green == 20000, f"(green={green})")

# 4. 降速瞬间根桶保留已积累额度
spec = [(0.5, "f0", 0, 1500, "p2")]
sim = Simulator("borrow", spec)
sim.run(0.6)
# t=1.0 才降速；构造长跑到降速点
spec2 = [(i * 0.05, "f0", i, 100, "p1" if i * 0.05 < RATE_DROP_T else "p2")
         for i in range(1, 25)]
sim = Simulator("borrow", spec2)
res = sim.run(1.2)
at_drop = min(res["samples"], key=lambda s: abs(s[0] - RATE_DROP_T))
check("降速时根桶保留接近上限的突发额度",
      at_drop[3] > 0.9 * sim.root.cap_bytes,
      f"(tokens={at_drop[3]:.0f}/{sim.root.cap_bytes})")
check("降速后根桶速率=链路速率-ΣCIR",
      sim.root.rate_bps == RATE_LOW - sum(CIR.values()))

# 5. 队列容量耗尽时 borrow 在排队点尾丢（不是入口）
big = QUEUE_CAP_BYTES + 20000
n = big // 1500 + 2
# 同一时刻灌入超过队列容量的包，链路来不及发
spec = [(0.01, "f0", i, 1500, "p2") for i in range(n)]
r = run("borrow", spec, end=0.02)
qdrops = [d for d in r["drops"] if d[3] == "queue"]
check("超载时丢包发生在排队点", len(qdrops) > 0, f"({len(qdrops)} 个)")
check("超载时入口仍零丢",
      all(d[3] != "entry" for d in r["drops"]))

# 6. RR 公平：两条流同速率绿包，长期发送量接近
spec = []
for i in range(400):
    spec.append((0.01 + i * 0.0002, "f1", i, 1000, "p1"))
    spec.append((0.01 + i * 0.0002, "f2", i, 1000, "p1"))
r = run("borrow", spec, end=0.2)
b1 = sum(s for _, f, s, c, ph, d in r["sent"] if f == "f1")
b2 = sum(s for _, f, s, c, ph, d in r["sent"] if f == "f2")
check("RR 下两流发送量偏差<5%",
      abs(b1 - b2) < 0.05 * max(b1, b2), f"(f1={b1}, f2={b2})")

# 7. 绿包严格优先：f0 黄包积压时，后到的小流绿包先发出
# 先让 f0 在 0.5ms 内灌入 120KB（耗尽 32KB 绿牌后变黄、在队列等待），
# t=2ms 链路仍在发送时小流绿包到达，应插到所有黄包之前
spec = [(0.0001 + i * 0.000005, "f0", i, 1500, "p1")
        for i in range(80)]
for i in range(5):
    spec.append((0.002 + i * 0.0001, "f1", i, 200, "p1"))
r = run("borrow", spec, end=0.05)
order = [(t, f, c) for t, f, s, c, ph, d in r["sent"]]
yellow_idx = [i for i, (t, f, c) in enumerate(order) if c == "yellow"]
mouse = [(i, t) for i, (t, f, c) in enumerate(order) if f == "f1"]
check("存在黄包供验证优先关系", len(yellow_idx) > 0 and len(mouse) == 5)
# 严格优先（非抢占）：首个小流绿包之后，所有剩余黄包必须排在最后一个绿包之后
first_mouse_i, first_mouse_t = mouse[0]
yellow_after = [i for i in yellow_idx
                if order[i][0] >= first_mouse_t - 1e-12]
check("小流到达后绿包先于所有待发黄包（严格优先、非抢占）",
      len(yellow_after) == 0 or min(yellow_after) > max(i for i, _ in mouse),
      f"(首个绿包 idx={first_mouse_i}, 其后首个黄包 idx="
      f"{min(yellow_after) if yellow_after else '-'})")
# 且小流绿包全部发出、零丢零黄
check("小流绿包全部发出",
      sum(1 for t, f, c in order if f == "f1" and c == "green") == 5)

# 8. 恢复后根桶速率回到高速值
spec = [(i * 0.1, "f0", i, 100, "p3") for i in range(1, 5)]
sim = Simulator("borrow", spec)
sim.run(3.4)
check("链路恢复后根桶速率回升",
      sim.root.rate_bps == RATE_HIGH - sum(CIR.values()))

print()
if FAILS:
    print(f"{len(FAILS)} 项失败: {FAILS}")
    sys.exit(1)
print("全部测试通过")
