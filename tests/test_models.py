"""锁定统一修正规则 classify_pair 的行为——全服务正确性的基石。"""

import math
import unittest

from metricsvc.models import (
    Reason,
    WindowState,
    classify_pair,
    pairs_from_samples,
    Sample,
)


class TestClassifyPair(unittest.TestCase):

    def test_normal_pair_is_placed(self):
        p = classify_pair("t", 0.0, 10.0, 100.0, 150.0, expected_interval=10.0)
        self.assertIs(p.reason, Reason.NORMAL)
        self.assertEqual(p.delta, 50.0)
        self.assertTrue(p.placed)

    def test_stale_pair_zero_delta_but_covers_time(self):
        p = classify_pair("t", 0.0, 10.0, 100.0, 100.0, 10.0)
        self.assertIs(p.reason, Reason.STALE)
        self.assertEqual(p.delta, 0.0)
        self.assertTrue(p.placed)  # 持平也是有效观测，应提供覆盖时长

    def test_duplicate_same_event_time(self):
        p = classify_pair("t", 10.0, 10.0, 100.0, 100.0, 10.0)
        self.assertIs(p.reason, Reason.DUPLICATE)
        self.assertEqual(p.delta, 0.0)
        self.assertFalse(p.placed)

    def test_reset_only_acknowledges_observed_new_process_value(self):
        # 旧进程读到 900，重启归零后读到 120。
        p = classify_pair("t", 300.0, 310.0, 900.0, 120.0, 10.0)
        self.assertIs(p.reason, Reason.RESET)
        # 关键：delta 只等于新进程实际观测值，绝不是 900+120=1020（凭空补满）。
        self.assertEqual(p.delta, 120.0)
        self.assertFalse(p.placed)
        self.assertIn("不猜测", p.explain())

    def test_reset_with_gap_is_reset_gap_and_unplaced(self):
        p = classify_pair("t", 300.0, 400.0, 900.0, 50.0, 10.0, gap_factor=3.0)
        self.assertIs(p.reason, Reason.RESET_GAP)
        self.assertEqual(p.delta, 50.0)
        self.assertFalse(p.placed)
        self.assertTrue(p.is_gap and p.is_reset)

    def test_gap_keeps_true_delta_but_unplaced(self):
        # 单调增长但离线 90s：增量 900 真实存在，却不能定位到窗口。
        p = classify_pair("t", 180.0, 270.0, 200.0, 1100.0, 10.0, gap_factor=3.0)
        self.assertIs(p.reason, Reason.GAP)
        self.assertEqual(p.delta, 900.0)
        self.assertFalse(p.placed)
        self.assertIn("unplaced", p.explain())

    def test_gap_boundary_just_under_limit_is_normal(self):
        p = classify_pair("t", 0.0, 30.0, 0.0, 300.0, 10.0, gap_factor=3.0)
        self.assertIs(p.reason, Reason.NORMAL)  # 30s 恰好等于 3 倍间隔，未超过

    def test_pairs_from_samples_sorts_by_event_time_not_arrival(self):
        # 乱序到达（回补）：事件时间排序必须与到达顺序无关，结果确定。
        samples = [
            Sample("t", 20.0, 200.0, ingest_ts=25.0, seq=2),
            Sample("t", 0.0, 0.0, ingest_ts=2.0, seq=0),
            Sample("t", 10.0, 100.0, ingest_ts=999.0, seq=1),  # 严重迟到
        ]
        pairs = pairs_from_samples(samples, 10.0)
        self.assertEqual([p.t1 for p in pairs], [10.0, 20.0])
        self.assertTrue(all(p.reason is Reason.NORMAL for p in pairs))


class TestWindowState(unittest.TestCase):

    def test_split_pair_across_boundary_by_overlap(self):
        # 配对 [10,30) 跨 20s 窗口边界，增量按时间交集均分；盲区窗口不完整。
        pair = classify_pair("t", 10.0, 30.0, 0.0, 100.0, 10.0)
        w0 = WindowState("t", 0.0, 20.0)
        w1 = WindowState("t", 20.0, 20.0)
        w0.add_pair(pair, now_ingest=31.0)
        w1.add_pair(pair, now_ingest=31.0)
        self.assertTrue(math.isclose(w0.observed, 50.0))
        self.assertTrue(math.isclose(w1.observed, 50.0))
        self.assertTrue(math.isclose(w0.coverage, 10.0))
        self.assertTrue(math.isclose(w1.coverage, 10.0))
        self.assertFalse(w0.is_complete() or w1.is_complete())

    def test_rejects_unplaced_pair(self):
        gap = classify_pair("t", 0.0, 90.0, 0.0, 900.0, 10.0)
        win = WindowState("t", 0.0, 60.0)
        win.add_pair(gap, now_ingest=95.0)
        self.assertEqual(win.observed, 0.0)
        self.assertEqual(win.coverage, 0.0)
        self.assertFalse(win.is_complete())


if __name__ == "__main__":
    unittest.main()
