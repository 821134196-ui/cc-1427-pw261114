"""服务 API 用法演示：接收样本（含重启/乱序回补）-> 速率查询 -> 告警。

运行：python3 -m examples.usage_demo
"""

from metricsvc.alerts import AlertManager, SpikeRule
from metricsvc.engine import AlignedPipeline, ProvisionalPipeline
from metricsvc.models import Sample
from metricsvc.query import query_rates
from metricsvc.storage import MetricStore

WIDTH = 60.0
INTERVAL = 10.0


def main() -> None:
    # --- 1. 存储与两条策略管线 ---
    store_a = MetricStore(":memory:")
    store_p = MetricStore(":memory:")
    for s in (store_a, store_p):
        s.register_target("svc:qps", INTERVAL)
    aligned = AlignedPipeline(store_a, WIDTH, watermark_lag=30.0, allowed_lateness=300.0)
    provisional = ProvisionalPipeline(store_p, WIDTH, watermark_lag=30.0,
                                      allowed_lateness=300.0)
    alerts = AlertManager([SpikeRule("qps-spike", rate_threshold=8.0)])

    # --- 2. 实时流：t=30 采集器离线缺失。现有配对让窗口 0 看似完整、速率 10/s
    #        （超过阈值 8/s），provisional 策略据此挂起一个待确认告警。 ---
    print("== 实时样本（t=30 缺失；窗口 0 临时看似 10/s 超阈值）==")
    realtime = [(0, 0), (10, 100), (20, 200), (40, 400), (50, 500),
                (60, 600), (70, 700)]
    for ts, val in realtime:
        sample = Sample("svc:qps", float(ts), float(val),
                        ingest_ts=ts + 5.0, seq=ts // 10)
        for r in provisional.ingest(sample):
            for ev in alerts.handle(r, sample.ingest_ts):
                print(f"  告警事件: {ev.phase:9s} {ev.detail}")
        aligned.ingest(sample)
    # 继续喂数让窗口 0 走完 watermark 关闭流程。
    for ts in range(80, 200, 10):
        sample = Sample("svc:qps", float(ts), float(10 * ts),
                        ingest_ts=ts + 5.0, seq=ts // 10)
        for r in provisional.ingest(sample):
            for ev in alerts.handle(r, sample.ingest_ts):
                print(f"  告警事件: {ev.phase:9s} {ev.detail}")
        aligned.ingest(sample)

    # --- 3. 迟到回补：缺失的 t=30 样本在 t=400 才到达，它揭示窗口内发生过
    #        进程重启（旧计数 200 归零，新进程只读到 30）。窗口 0 立即从
    #        “完整 10/s”修正为“含观测盲区、速率未知”，挂起告警被撤回。 ---
    print("\n== 迟到回补（t=30 揭示窗口内重启，触发修正与告警撤回）==")
    backfill = Sample("svc:qps", 30.0, 30.0, ingest_ts=400.0, seq=99)
    for r in provisional.ingest(backfill):
        print(f"  发布修正: {r.explain()}")
        for ev in alerts.handle(r, 400.0):
            print(f"  告警事件: {ev.phase:9s} {ev.detail}")
    aligned.ingest(backfill)

    # --- 4. 速率查询：strict 与 lower_bound 两种口径，规则与告警完全一致 ---
    print("\n== 速率查询（直接复用 classify_pair，与告警同一口径）==")
    for point in query_rates(store_a, "svc:qps", WIDTH, mode="strict"):
        print(" ", point.explain())

    print("\n== 审计 side output（异常从未被静默丢弃）==")
    for item in store_p.side_outputs():
        print(f"  [{item.kind}] {item.detail}")


if __name__ == "__main__":
    main()
