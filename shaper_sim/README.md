# 两级本地整形器：突发额度借用 vs 固定隔离

链路从 1Gbps 突降到 200Mbps 时，大象流在高速期借到的共享突发额度尚未用完。
本仿真用离散事件模型对比两种本地整形架构在**同一份重放 trace**（on/off 突发 +
混合包长 40/200/700/1500B）下的表现，并在 t=3.0s 把链路恢复到 1Gbps。

## 两种架构

| | fixed 固定隔离 | borrow 两级借用 |
|---|---|---|
| 入口标记 | CIR 绿牌桶 + PIR/EBS 超额桶双色 policer | 只看 CIR 绿牌桶：够→绿，不够→黄 |
| 超标流量 | 两桶都不够 → **发送入口直接丢** | 入口永不丢，黄包入队等待整形 |
| 黄包门控 | 无共享门控，仅受链路串行化约束 | 共享根桶：速率=链路速率−ΣCIR，容量 2MB，可积累空闲突发额度 |
| 排队丢包 | 队列满 → 排队点尾丢 | 队列满 → 排队点尾丢（唯一丢包点） |
| 调度 | 绿先黄后，流间持续 RR | 同左；绿包严格优先（非抢占） |
| 空闲带宽 | 切片内空闲即浪费，不可借用 | 黄流通过根桶自动借用，空闲时填满链路 |

降速时只改根桶补充速率（borrow），桶内已积累的突发额度保留并封顶；
fixed 的每流 policer 参数是静态配置，不随链路速率变化。

## 场景参数

- 链路：1Gbps（0–1s）→ 200Mbps（1–3s）→ 1Gbps（3s 后）
- 大象流 f0：p1 阶段 80ms on / 30ms off、on 期 800Mbps；p2 稳态 150Mbps
  + 两次 150ms 的 600Mbps 瞬时突发（t=1.15s、2.10s）；p3 220Mbps
- 小流：f1@0.30s、f2@1.10s、f3@1.85s，各 25Mbps  offered、40–60KB
- CIR：f0=100Mbps，小流各 10Mbps；每流 CBS=32KB，队列容量 128KB
- fixed 的 PIR：f0=120Mbps，小流各 30Mbps，EBS=32KB

## 复现

```bash
python3 -I tracegen.py     # 生成 traces/trace.csv（固定随机种子，可复现）
python3 -I simulator.py    # 两种方案重放，落盘 out/results.json（紧凑格式）
python3 -I analyze.py      # 生成 CSV / Markdown / 自绘 SVG 的 HTML 报告
python3 -I test_shaper.py  # 13 项整形器语义不变量测试
```

仅依赖 Python 3.11 标准库。

## 输出文件（out/）

- `report.md`：完整指标报告（借用字节、小流时延分位数、丢包位置、包长分解、结论）
- `report.html`：7 张 SVG 时序图（吞吐、根桶余额、队列积压、丢包事件、小流时延）
- `flow_phase_metrics.csv` / `link_utilization.csv` /
  `drop_locations.csv` / `size_bin_metrics.csv`
- `results.json`：窗口聚合 + 全量时延分布 + 丢包事件（供二次分析）

## 关键结论速览（详见 out/report.md）

1. 高速期 borrow 比 fixed 多发出约 51.6MB——空闲带宽被黄包借走填满链路，
   fixed 把同样的字节在发送入口 policer 丢弃。
2. 降速期两次突发把根桶余额从 2.0MB 压到约 0.5MB，突发结束后空闲期重新积蓄；
   borrow 全程入口零丢，丢包只在 128KB 队列耗尽时发生在排队点。
3. 小流绿包严格优先：零丢失，p95 排队时延 ≤ 0.06ms；10ms 级排队代价全部由
   大象流黄包承担。
4. 混合包长下 1500B 大包承担主要丢包（fixed 48.6% vs borrow 10.4%），
   100B 以内小包丢包率两方案均 <2%。
5. t=3.0s 恢复后根桶速率回到 870Mbps 并重新积蓄，队列时延归零。
