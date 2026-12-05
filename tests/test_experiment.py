"""存储幂等性、查询口径与端到端总量对账。"""

import unittest

from metricsvc.models import Sample
from metricsvc.query import query_rates
from metricsvc.sim.experiment import run_experiment
from metricsvc.sim.truth import default_episodes
from metricsvc.storage import MetricStore


class TestStorageAndQuery(unittest.TestCase):

    def test_store_idempotent_and_keeps_first_fact(self):
        store = MetricStore()
        store.register_target("t", 10.0)
        s1 = Sample("t", 5.0, 100.0, ingest_ts=6.0, seq=0)
        self.assertEqual(store.insert_sample(s1), "new")
        # 同一事件时间的重述（不同值、晚到）必须被拒绝，历史事实不可篡改。
        s2 = Sample("t", 5.0, 999.0, ingest_ts=99.0, seq=0)
        self.assertEqual(store.insert_sample(s2), "duplicate")
        self.assertEqual(store.samples_for("t")[0].value, 100.0)

    def test_query_strict_vs_lower_bound_modes(self):
        store = MetricStore()
        store.register_target("t", 10.0)
        # 0-60s 完整覆盖，60-150s 缺口（90s 无样本），150s 恢复。
        script = [(0, 0), (10, 50), (20, 100), (30, 150), (40, 200),
                  (50, 250), (60, 300), (150, 750), (160, 800), (170, 850)]
        for ts, val in script:
            store.insert_sample(Sample(
                "t", float(ts), float(val), ingest_ts=float(ts) + 2.0,
                seq=ts // 10))
        strict = {p.start: p for p in query_rates(store, "t", 60.0, mode="strict")}
        lb = {p.start: p for p in query_rates(store, "t", 60.0, mode="lower_bound")}
        # 盲区窗口：strict 给 None，lower_bound 给下界且明确不完整。
        self.assertIsNone(strict[60.0].rate)
        self.assertFalse(strict[60.0].complete)
        self.assertIsNotNone(lb[60.0].rate)
        self.assertFalse(lb[60.0].complete)
        self.assertEqual(lb[60.0].rate, lb[60.0].lower_bound_rate)
        # 完整窗口两口径一致且等于真值 5/s。
        self.assertAlmostEqual(strict[0.0].rate, 5.0)
        self.assertAlmostEqual(lb[0.0].rate, 5.0)


class TestEndToEndExperiment(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.result = run_experiment(default_episodes())

    def test_reconciliation_closes_the_books(self):
        """观测 + unplaced + 重启永久丢失 = 真实总增量，不能凭空消失/出现。"""
        for name in ("aligned", "provisional", "naive"):
            for report in self.result["reports"][name]:
                rec = report.reconciliation
                self.assertAlmostEqual(rec.accounted_fraction, 1.0, places=9,
                                       msg=f"{name} 对账缺口: {rec}")
                self.assertGreater(rec.permanently_lost, 0.0,
                                   "脚本中存在重启，应有永久丢失增量")
                self.assertGreater(rec.unplaced, 0.0,
                                   "脚本中存在离线缺口，应有 unplaced 增量")

    def test_naive_has_more_false_alerts_than_corrected(self):
        r = self.result
        naive_fp = sum(x.alert_stats.false_positive for x in r["reports"]["naive"])
        aligned_fp = sum(x.alert_stats.false_positive for x in r["reports"]["aligned"])
        prov_fp = sum(x.alert_stats.false_positive
                      for x in r["reports"]["provisional"])
        self.assertGreater(naive_fp, aligned_fp,
                           "朴素基线应产生更多误报，对照实验才有意义")
        self.assertEqual(aligned_fp, 0, "等齐策略在完整窗口上不应有误报")
        self.assertEqual(prov_fp, 0, "临时值策略的终态告警不应有误报")

    def test_true_bursts_are_detected(self):
        for name in ("aligned", "provisional"):
            tp = sum(x.alert_stats.true_positive
                     for x in self.result["reports"][name])
            self.assertGreaterEqual(tp, 2, f"{name} 应能检出真实突增，不应全漏")

    def test_unplaced_pairs_are_audited_not_dropped(self):
        for name in ("aligned", "provisional"):
            kinds = {o.kind for o in self.result["side_outputs"][name]}
            self.assertTrue(any(k.startswith("unplaced_") for k in kinds))


if __name__ == "__main__":
    unittest.main()
