#!/usr/bin/env python3
"""两级本地整形器仿真引擎（离散事件）。

两种方案，同一份 trace 重放：

1. fixed（固定隔离）：每流 CIR 绿牌桶 + PIR/EBS 超额牌桶的双色标记，
   两个桶都不够的包在“发送入口”直接染红丢弃（policer）；入队后无共享
   根桶门控，流间 RR 出队，只受链路串行化约束。空闲带宽无法借用。

2. borrow（两级借用）：入口只看每流 CIR 绿牌桶，够则绿、不够则黄，
   入口永不丢；绿包严格优先（流间 RR）、黄包由共享根桶在出队时整形，
   根桶按 (链路速率 - ΣCIR) 补充、可积累空闲突发（借额度）；根桶空了
   就排队，只有每流队列在入口入队时溢出才在“排队点”尾丢。

降速只改根桶补充速率（borrow），桶内已积累的突发额度保留、封顶；
fixed 方案的每流切片是静态配置，降速不改 policer 参数。
"""
import csv
import heapq
import json
import os
from dataclasses import dataclass, field

CIR = {"f0": 100_000_000, "f1": 10_000_000, "f2": 10_000_000, "f3": 10_000_000}
# fixed 方案的每流硬切片上限（policer 超额桶）
PIR = {"f0": 120_000_000, "f1": 30_000_000, "f2": 30_000_000, "f3": 30_000_000}
CBS_BYTES = 32_000          # 每流承诺突发
EBS_BYTES = 32_000          # fixed 方案每流超额突发
QUEUE_CAP_BYTES = 128_000   # 每流队列容量（字节）
ROOT_CAP_BYTES = 2_000_000  # 共享根桶容量 ≈ 高速期 2ms 空闲突发
RATE_HIGH = 1_000_000_000
RATE_LOW = 200_000_000
RATE_DROP_T = 1.0
RECOVER_T = 3.0
MICE = ("f1", "f2", "f3")
SAMPLE_DT = 0.005


@dataclass
class Bucket:
    rate_bps: int
    cap_bytes: int
    tokens: float
    last_update: float

    def refill(self, now):
        if now > self.last_update:
            self.tokens = min(
                self.cap_bytes,
                self.tokens + (now - self.last_update) * self.rate_bps / 8,
            )
            self.last_update = now

    def take(self, n):
        if self.tokens + 1e-12 >= n:
            self.tokens -= n
            return True
        return False


@dataclass
class FlowState:
    green_q: list = field(default_factory=list)   # list[packet dict]
    yellow_q: list = field(default_factory=list)
    q_bytes: int = 0


class Simulator:
    def __init__(self, mode, arrivals):
        assert mode in ("fixed", "borrow")
        self.mode = mode
        self.arrivals = arrivals
        self.flows = sorted(CIR)
        self.fs = {f: FlowState() for f in self.flows}
        now0 = 0.0
        self.green_b = {
            f: Bucket(CIR[f], CBS_BYTES, CBS_BYTES, now0) for f in self.flows
        }
        if mode == "fixed":
            self.excess_b = {
                f: Bucket(PIR[f], EBS_BYTES, EBS_BYTES, now0) for f in self.flows
            }
            self.root = None
        else:
            self.root = Bucket(RATE_HIGH - sum(CIR.values()),
                               ROOT_CAP_BYTES, ROOT_CAP_BYTES, now0)
        self.link_rate = RATE_HIGH
        self.wire_free_t = 0.0
        self.now = 0.0
        self.events = []  # (time, seq, kind, payload)
        self.seq = 0
        self.wake_scheduled = False
        self.rr_idx = 0
        # 统计
        self.drops = []          # (time, flow, size, location(entry|queue), phase)
        self.sent = []           # (time, flow, size, color, phase, queue_delay)
        self.offered = {f: 0 for f in self.flows}
        self.samples = []        # 时间线采样

    # ---------- 事件基础设施 ----------
    def push(self, t, kind, payload=None):
        heapq.heappush(self.events, (t, self.seq, kind, payload))
        self.seq += 1

    def phase(self, t=None):
        t = self.now if t is None else t
        if t < RATE_DROP_T:
            return "p1"
        if t < RECOVER_T:
            return "p2"
        return "p3"

    # ---------- 入口 ----------
    def handle_arrival(self, p):
        flow, size = p["flow"], p["size"]
        self.offered[flow] += size
        gb = self.green_b[flow]
        gb.refill(self.now)
        if self.mode == "fixed":
            eb = self.excess_b[flow]
            eb.refill(self.now)
            if gb.take(size):
                color = "green"
            elif eb.take(size):
                color = "yellow"
            else:
                # policer：两个桶都不够 → 发送入口直接丢
                self.drops.append((self.now, flow, size, "entry", self.phase()))
                return
        else:
            if gb.take(size):
                color = "green"
            else:
                color = "yellow"  # 入口不丢，交给根桶整形
        p["color"] = color
        fs = self.fs[flow]
        if fs.q_bytes + size > QUEUE_CAP_BYTES:
            # 入队即尾丢 → 丢包发生在排队点
            self.drops.append((self.now, flow, size, "queue", self.phase()))
            return
        p["enq_t"] = self.now
        (fs.green_q if color == "green" else fs.yellow_q).append(p)
        fs.q_bytes += size

    # ---------- 出队调度 ----------
    def pick_green(self):
        for flow in self._rr_order():
            q = self.fs[flow].green_q
            if q:
                return flow, q[0]
        return None, None

    def pick_yellow(self):
        if self.mode == "borrow":
            self.root.refill(self.now)
        for flow in self._rr_order():
            q = self.fs[flow].yellow_q
            if not q:
                continue
            if self.mode == "fixed" or self.root.tokens + 1e-12 >= q[0]["size"]:
                return flow, q[0]
        return None, None

    def _rr_order(self):
        start = self.rr_idx
        self.rr_idx = (self.rr_idx + 1) % len(self.flows)
        return self.flows[start:] + self.flows[:start]

    def earliest_unblock(self):
        """黄包等待根桶时，下一次可能放行的时间。"""
        head = min(
            (q[0]["size"] for f in self.flows if (q := self.fs[f].yellow_q)),
            default=None,
        )
        if head is None:
            return None
        need = head - self.root.tokens
        if need <= 0:
            return self.now
        return self.now + need * 8 / self.root.rate_bps

    def pump(self):
        """链路空闲时尽可能发送；绿包严格优先于黄包，流间持续 RR。"""
        while self.now >= self.wire_free_t - 1e-15:
            flow, pkt = self.pick_green()
            color = "green"
            if pkt is None:
                flow, pkt = self.pick_yellow()
                color = "yellow"
            if pkt is None:
                ub = self.earliest_unblock() if self.mode == "borrow" else None
                if ub is not None and ub > self.now and not self.wake_scheduled:
                    self.wake_scheduled = True
                    self.push(ub, "wake")
                return
            if color == "yellow" and self.mode == "borrow":
                self.root.take(pkt["size"])
            q = self.fs[flow].green_q if color == "green" else self.fs[flow].yellow_q
            q.pop(0)
            fs = self.fs[flow]
            fs.q_bytes -= pkt["size"]
            delay = self.now - pkt["enq_t"]
            self.sent.append((self.now, flow, pkt["size"], color,
                              self.phase(), delay))
            self.wire_free_t = self.now + pkt["size"] * 8 / self.link_rate
            self.push(self.wire_free_t, "txdone")

    # ---------- 主循环 ----------
    def run(self, trace_end):
        for t, flow, pid, size, ph in self.arrivals:
            self.push(t, "arrival",
                      {"flow": flow, "pid": pid, "size": size, "phase": ph})
        self.push(RATE_DROP_T, "rate", RATE_LOW)
        self.push(RECOVER_T, "rate", RATE_HIGH)
        next_sample = SAMPLE_DT

        while self.events:
            t, _, kind, payload = heapq.heappop(self.events)
            if t > trace_end and kind != "rate":
                break
            self.now = t
            if kind == "arrival":
                self.handle_arrival(payload)
            elif kind == "rate":
                self.link_rate = payload
                if self.mode == "borrow":
                    self.root.refill(t)
                    self.root.rate_bps = max(0, payload - sum(CIR.values()))
            elif kind == "wake":
                self.wake_scheduled = False
            # txdone: 仅用于释放链路，pump 统一驱动
            self.pump()
            while next_sample <= min(t, trace_end):
                self.sample(next_sample)
                next_sample += SAMPLE_DT

        # 排空残留队列：把时间推进到链路空闲并持续 pump，直到无包可发
        while True:
            queued = sum(fs.q_bytes for fs in self.fs.values())
            if queued == 0:
                break
            self.now = max(self.now, self.wire_free_t)
            before = queued
            self.pump()
            if self.wake_scheduled:  # borrow 根桶等待补充
                # 直接消费唤醒事件推进时间
                t2, _, kind, _ = heapq.heappop(self.events)
                self.now = t2
                if kind == "wake":
                    self.wake_scheduled = False
            if sum(fs.q_bytes for fs in self.fs.values()) == before and \
                    self.now >= self.wire_free_t and not self.wake_scheduled:
                break
        self.sample(self.now)
        return self.collect()

    def sample(self, t):
        qbytes = sum(fs.q_bytes for fs in self.fs.values())
        root_tok = self.root.tokens if self.root else 0.0
        self.samples.append((t, self.link_rate, qbytes, root_tok))

    def collect(self):
        return {
            "mode": self.mode,
            "drops": self.drops,
            "sent": self.sent,
            "offered": self.offered,
            "samples": self.samples,
            "params": {
                "CIR": CIR, "PIR": PIR, "CBS": CBS_BYTES, "EBS": EBS_BYTES,
                "queue_cap": QUEUE_CAP_BYTES, "root_cap": ROOT_CAP_BYTES,
                "rate_high": RATE_HIGH, "rate_low": RATE_LOW,
            },
        }


def _compact(result, trace_end):
    """落盘前裁剪：逐包发送记录压成 20ms 窗口聚合（每流每颜色每阶段），
    小流保留逐包时延，丢包事件全保留。analyze 侧可重建等价统计视图。"""
    from collections import defaultdict
    agg = defaultdict(int)          # (window, flow, color, phase) -> bytes
    delay = defaultdict(list)       # (flow, phase) -> delays（全部流）
    size_sent = defaultdict(int)    # size_bin -> 发出字节
    size_drop = defaultdict(int)    # size_bin -> 丢弃字节
    size_delay = defaultdict(list)  # size_bin -> 时延
    def _bin(s):
        for lo_, hi_, name in ((0, 100, "40-100B"), (101, 300, "101-300B"),
                               (301, 1000, "301-1000B"), (1001, 10**9,
                                                         "1001-1500B")):
            if lo_ <= s <= hi_:
                return name
        return "?"
    for t, f, s, c, ph, d in result["sent"]:
        w = min(int(t / 0.02), int(trace_end / 0.02) - 1)
        agg[(w, f, c, ph)] += s
        delay[(f, ph)].append(round(d, 9))
        b = _bin(s)
        size_sent[b] += s
        size_delay[b].append(round(d, 9))
    for t, f, s, loc, ph in result["drops"]:
        size_drop[_bin(s)] += s
    return {
        "mode": result["mode"],
        "params": result["params"],
        "offered": result["offered"],
        "samples": [[round(t, 6), lr, round(q, 2), round(tok, 2)]
                    for t, lr, q, tok in result["samples"]],
        "drops": [[round(t, 6), f, s, loc, ph]
                  for t, f, s, loc, ph in result["drops"]],
        "sent_agg": [[w, f, c, ph, b] for (w, f, c, ph), b in sorted(agg.items())],
        "delays": {f"{f}|{ph}": ds for (f, ph), ds in delay.items()},
        "size_sent": dict(size_sent),
        "size_drop": dict(size_drop),
        "size_delay": dict(size_delay),
        "win_dt": 0.02,
    }


def load_trace(path):
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            rows.append((float(r["time"]), r["flow"], int(r["pkt_id"]),
                         int(r["size_bytes"]), r["phase"]))
    return rows


def run_both(trace_path, out_dir, trace_end=4.2):
    arrivals = load_trace(trace_path)
    os.makedirs(out_dir, exist_ok=True)
    results = {}
    compact = {}
    for mode in ("fixed", "borrow"):
        sim = Simulator(mode, arrivals)
        results[mode] = sim.run(trace_end)
        compact[mode] = _compact(results[mode], trace_end)
    with open(os.path.join(out_dir, "results.json"), "w") as f:
        json.dump(compact, f)
    return results


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    run_both(os.path.join(here, "traces", "trace.csv"),
             os.path.join(here, "out"))
    print("simulation done -> out/results.json")
