# 本地指标接收与回补服务

处理累计计数器（counter）指标的本地接收、持久化、速率计算与告警。针对两个现实故障：

- **进程重启后计数器归零**——值会下降，朴素差分会打出假突增；
- **采集器离线后回补**——旧数据可能晚于新数据到达，处理顺序不等于事件时间。

核心约束：**存储、速率查询、告警共享同一套可解释的修正规则，只承认样本里实际观测到的计数，绝不凭空把丢失的增量补满。**

## 修正规则（全服务唯一来源）

所有配对判定都走 `metricsvc/models.py::classify_pair`，存储层、两种聚合策略、查询、告警都不允许另写一套。

| 相邻样本情况 | 类别 | 承认的增量 | 能否计入窗口速率 |
|---|---|---|---|
| 单调增长、间隔正常 | `normal` | `v1 - v0` | 是 |
| 值持平 | `stale` | 0（但提供时间覆盖） | 是 |
| 单调增长、间隔 > 3× 预期 | `gap` | `v1 - v0`（真实但**不可定位**） | 否，记 `unplaced` |
| 值下降（重启归零） | `reset` | 仅新进程实际读数 `v1` | 否，记 `unplaced` |
| 重启且伴随缺口 | `reset_gap` | 仅 `v1` | 否，记 `unplaced` |
| 同一事件时间重复 | `duplicate` | 0 | 否，幂等忽略 |

关键取舍：

- **不补**：重启前旧进程未被读到的增量永久丢失，不用 `v0 + v1` 之类的手法凑满；
- **不猜**：跨缺口的增量虽然真实存在，但无法定位到具体窗口，保留为 `unplaced` 审计值，不塞进恢复窗口造速率；
- **不静默丢**：所有异常配对与超容忍期样本都进 SQLite `side_outputs` 表，带一句话解释；
- **盲区可见**：窗口用 `coverage`（实际覆盖秒数）而非插值掩盖缺口，不完整窗口只给 `lower_bound_rate`，不冒充真实速率。

## 两种聚合策略

共用规则与窗口累积，差别只在发布语义（`metricsvc/engine.py`）：

- **等齐再聚合 `AlignedPipeline`**：watermark 越过窗口上界才发布唯一 `final`，查询/告警只看到终值，简单可依赖；
- **先临时值再修正 `ProvisionalPipeline`**：窗口上界一过就发 `provisional` 下界值，watermark 关闭发 `final`，迟到样本改变历史时发带版本号的 `revised`。告警对应 `pending → fired / revoked` 生命周期，误挂的告警能被明确撤回。

另有 `metricsvc/sim/naive.py` 的**朴素基线**，刻意实现两类经典错误（归零把新读数当增量、缺口增量全倒进恢复窗口、盲区也硬出速率），专门用于对照误报警。

## 目录结构

```
metricsvc/
  models.py       # 数据模型 + 唯一修正规则 classify_pair / 窗口累积
  storage.py      # SQLite：只存原始事实与 side output，不含任何修正逻辑
  engine.py       # 两种发布策略（aligned / provisional）
  alerts.py       # 告警生命周期（只在完整窗口触发计数告警）
  query.py        # 速率查询（strict / lower_bound 两口径，复用同一规则）
  dashboard.py    # 自包含 HTML 仪表盘生成（原生 SVG，无外部依赖）
  run_experiment.py
  sim/
    truth.py      # 真实样本流模拟器 + 独立真值 ground truth
    naive.py      # 朴素错误基线
    experiment.py # 三管线对照实验与对账
examples/
  usage_demo.py   # 接收→回补修正→查询→告警撤回的 API 用法
tests/            # unittest，21 个用例，零第三方依赖
```

## 运行

零第三方依赖，Python 3.11+ 标准库即可。

```bash
# 测试
python3 -m unittest discover -s tests -v

# 文本对照报告
python3 -m metricsvc.run_experiment

# 额外生成 HTML 仪表盘 + JSON 数据
python3 -m metricsvc.run_experiment --html report/
# 打开 report/dashboard.html（支持深浅色、crosshair tooltip、表格视图）

# API 用法演示
python3 -m examples.usage_demo
```

> 处理不可信的外部下载数据时用 `python3 -I`；本仓库自身代码普通模式运行即可。

## 对照实验结果（默认脚本，三目标 1200s）

脚本注入：在线/离线重启、采集器离线、缓冲区永久丢失（制造真实 gap）、乱序回补、真实突增。评估全部对照独立真值，不采信被测系统自报状态。

- **速率**：两条修正策略在完整窗口上 MAE = 0；盲区窗口如实标注、不瞎猜。朴素基线对所有窗口硬出速率，MAE 6–8.4、RMSE 12–14.4。
- **误报警**：修正策略终态 **0 误报 0 漏报**；朴素基线产生误报（把 120s 缺口的增量倒进单个恢复窗口，报 26/s，真值 12/s）并因摊薄产生漏报。
- **可解释性**：provisional 策略的临时挂起在回补揭示重启后被 `revoked` 撤回；所有盲区发 `blind_spot` 通告而不是误报。
- **总量对账**（每个 target 严格闭合）：

```
真实总增量 = 已定位到窗口的增量 + unplaced（真实但不可定位）
           + 重启永久丢失 + 流尾未观测
```

闭合率恒为 1.0000，证明规则既没有凭空造增量，也没有悄悄丢增量。

## 设计要点说明

- **确定性**：乱序样本到达后按事件时间全量重算受影响窗口，而非增量打补丁，处理顺序不影响结果。
- **幂等**：`(target, ts)` 为主键，重复/重述上报 `INSERT OR IGNORE`，历史事实不可被晚到数据篡改。
- **watermark**：`watermark = 最大到达时间 - watermark_lag`；超过 `allowed_lateness` 的样本进 side output，不静默丢弃也不篡改已发布终值。
- **告警保守性**：计数类突增告警只在覆盖率 100% 的窗口触发；下界速率永远不用于触发，只用于展示。
