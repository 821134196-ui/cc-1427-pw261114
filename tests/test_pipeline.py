"""两条聚合策略的发布语义、乱序修正与 side output 行为。"""

import unittest

from metricsvc.alerts import AlertManager, SpikeRule
from metricsvc.engine import AlignedPipeline, ProvisionalPipeline
from metricsvc.models import Sample
from metricsvc.storage import MetricStore


def _store(target="t", interval=10.0):
    s = MetricStore()
    s.register_target(target, interval)
    return s


class TestAlignedPipeline(unittest.TestCase):

    def test_publishes_only_final_after_watermark(self):
        store = _store()
        pipe = AlignedPipeline(store, width=60.0, watermark_lag=30.0,
                               allowed_lateness=120.0)
        published = []
        for ts in range(0, 251, 10):
            published += pipe.ingest(Sample(
                "t", float(ts), 5.0 * ts, ingest_ts=ts + 5.0, seq=ts // 10))
        self.assertTrue(all(r.status == "final" for r in published))
        self.assertIn(0.0, {r.start for r in published})
        r0 = next(r for r in published if r.start == 0.0)
        self.assertTrue(r0.complete)
        self.assertAlmostEqual(r0.rate, 5.0)
        self.assertNotEqual(r0.status, "provisional")

    def test_idempotent_duplicate_to_side_output(self):
        store = _store()
        pipe = AlignedPipeline(store, 60.0, 30.0, 120.0)
        s = Sample("t", 0.0, 0.0, ingest_ts=5.0, seq=0)
        self.assertEqual(pipe.ingest(s), [])
        self.assertEqual(
            pipe.ingest(Sample("t", 0.0, 999.0, ingest_ts=99.0, seq=0)), [])
        # 重复上报不得覆盖原值。
        self.assertEqual(store.samples_for("t")[0].value, 0.0)
        self.assertIn("duplicate", [o.kind for o in store.side_outputs()])

    def test_blind_window_never_produces_spike_rate(self):
        # 离线缺口后：unplaced 增量不得让窗口出现虚高速率。
        store = _store()
        pipe = AlignedPipeline(store, width=60.0, watermark_lag=30.0,
                               allowed_lateness=500.0)
        # 0-30s 正常（速率 5/s），30->120s 缺口，120s 恢复时计数器 +900。
        script = [(0, 0), (10, 50), (20, 100), (30, 150),
                  (120, 1050), (130, 1100), (140, 1150), (150, 1200),
                  (160, 1250), (170, 1300), (180, 1350), (190, 1400),
                  (200, 1450), (210, 1500), (220, 1550), (230, 1600),
                  (240, 1650), (250, 1700)]
        results = []
        for ts, val in script:
            results += pipe.ingest(Sample(
                "t", float(ts), float(val), ingest_ts=float(ts + 5),
                seq=ts // 10))
        by_start = {r.start: r for r in results}
        # 窗口 [60,120) 完全处于盲区内：rate 必须为 None，而不是 900/60=15/s。
        blind = by_start.get(60.0)
        self.assertIsNotNone(blind)
        self.assertIsNone(blind.rate)
        self.assertFalse(blind.complete)
        # 正常窗口速率仍然准确。
        self.assertAlmostEqual(by_start[120.0].rate, 5.0)
        # 缺口增量作为审计记录保留。
        self.assertTrue(any(o.kind == "unplaced_gap" for o in store.side_outputs()))


class TestProvisionalPipeline(unittest.TestCase):

    def test_emits_then_confirms(self):
        store = _store()
        pipe = ProvisionalPipeline(store, width=60.0, watermark_lag=30.0,
                                   allowed_lateness=120.0)
        statuses = []
        for ts in range(0, 251, 10):
            for r in pipe.ingest(Sample(
                    "t", float(ts), 5.0 * ts, ingest_ts=ts + 5.0,
                    seq=ts // 10)):
                statuses.append((r.start, r.status))
        prov = [s for s in statuses if s[1] == "provisional"]
        finals = [s for s in statuses if s[1] == "final"]
        self.assertTrue(prov, "窗口上界过后应先出现临时值")
        self.assertTrue(finals, "watermark 关闭后应出现终值确认")
        # 同一窗口的状态序列中，provisional 必须早于 final。
        first_window = prov[0][0]
        order = [status for start, status in statuses if start == first_window]
        self.assertLess(order.index("provisional"), order.index("final"))

    def test_late_sample_revises_and_alert_can_revoke(self):
        store = _store()
        pipe = ProvisionalPipeline(store, width=60.0, watermark_lag=30.0,
                                   allowed_lateness=500.0)
        alerts = AlertManager([SpikeRule("spike", rate_threshold=8.0)])

        def feed(ts, value, ingest):
            for r in pipe.ingest(Sample(
                    "t", float(ts), float(value), ingest_ts=float(ingest),
                    seq=int(ts // 10))):
                alerts.handle(r, float(ingest))

        # 实时流缺失 t=30：现有配对 [20,40) 让窗口 0 看似完整、速率 10/s。
        realtime = [(0, 0), (10, 100), (20, 200), (40, 400),
                    (50, 500), (60, 600), (70, 700)]
        for ts, val in realtime:
            feed(ts, val, ts + 5)
        self.assertIn("pending", [e.phase for e in alerts.events],
                      "完整且超阈值的临时窗口应挂起告警")

        # 回补缺失点：它揭示窗口内发生过重启——旧计数 200 归零，新进程只读到 30。
        feed(30, 30, ingest=400)

        final_phases = {(e.window_start, e.phase) for e in alerts.events}
        self.assertIn((0.0, "revoked"), final_phases,
                      "回补使窗口出现盲区，必须撤回挂起告警")
        w0 = [p for p in pipe.publications if p.start == 0.0][-1]
        self.assertFalse(w0.complete)
        self.assertIsNone(w0.rate)


if __name__ == "__main__":
    unittest.main()
