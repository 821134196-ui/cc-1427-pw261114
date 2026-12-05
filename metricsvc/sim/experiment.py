"""对照实验：同一份真实样本流 -> 三条管线 -> 对真值评估。

管线：
  * aligned     等齐再聚合（watermark 关闭，只发终值）
  * provisional 先临时值再修正（provisional -> final/revised，告警可撤回）
  * naive       朴素基线（归零/缺口的经典错误处理）

评估维度全部对照独立真值 :class:`GroundTruth`，不使用被测系统自报的状态：
  1. 速率：完整窗口 RMSE/MAE、被标盲区的窗口数（未瞎猜的窗口数）；
  2. 告警：精确率/召回率、误报/漏报明细、临时告警撤回数、告警延迟；
  3. 对账：观测增量 + unplaced 增量 + 重启永久丢失 = 真实总增量。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from metricsvc.alerts import AlertManager, SpikeRule
from metricsvc.engine import AlignedPipeline, ProvisionalPipeline, WindowResult
from metricsvc.models import Reason, Sample, pairs_from_samples
from metricsvc.sim.naive import NaivePipeline, NaiveResult
from metricsvc.sim.truth import EpisodeConfig, GroundTruth, generate_samples
from metricsvc.storage import MetricStore

WATERMARK_LAG = 30.0
ALLOWED_LATENESS = 120.0


@dataclass
class RateStats:
    n_complete: int = 0
    n_blind: int = 0
    abs_errors: list[float] = field(default_factory=list)
    squared_errors: list[float] = field(default_factory=list)

    @property
    def mae(self) -> float:
        return sum(self.abs_errors) / len(self.abs_errors) if self.abs_errors else 0.0

    @property
    def rmse(self) -> float:
        return math.sqrt(sum(self.squared_errors) / len(self.squared_errors)) \
            if self.squared_errors else 0.0


@dataclass
class AlertStats:
    true_windows: int = 0
    fired: int = 0
    true_positive: int = 0
    false_positive: int = 0
    false_negative: int = 0
    pending: int = 0
    revoked: int = 0
    blind_spot_notices: int = 0
    false_alert_details: list[str] = field(default_factory=list)
    missed_alert_details: list[str] = field(default_factory=list)
    detection_lag: list[float] = field(default_factory=list)


@dataclass
class Reconciliation:
    true_total: float
    observed_in_windows: float
    unplaced: float
    permanently_lost: float
    tail_unobserved: float
    accounted_fraction: float


@dataclass
class PipelineReport:
    name: str
    rate_stats: RateStats
    alert_stats: AlertStats
    reconciliation: Reconciliation
    publications: int
    revisions: int


def _is_true_spike(truth: GroundTruth, start: float, width: float,
                   threshold: float) -> bool:
    """真值口径：窗口内真实平均速率超阈值才算应当告警。"""
    return truth.integrate(start, start + width) / width > threshold


def _evaluate_corrected(
    name: str,
    publications: list[WindowResult],
    truth: GroundTruth,
    width: float,
    threshold: float,
    reconciliation: Reconciliation,
    max_window_start: float,
) -> PipelineReport:
    rate = RateStats()
    true_rates = {s: r for s, r in truth.true_window_rates(width)
                  if s <= max_window_start}
    finals: dict[float, WindowResult] = {}
    revisions = 0
    for pub in publications:
        if pub.target != truth.cfg.target or pub.start > max_window_start:
            continue
        if pub.status == "provisional":
            continue
        if pub.status == "revised":
            revisions += 1
        finals[pub.start] = pub

    for start, true_rate in true_rates.items():
        pub = finals.get(start)
        if pub is None:
            rate.n_blind += 1
            continue
        if pub.complete and pub.rate is not None:
            err = pub.rate - true_rate
            rate.abs_errors.append(abs(err))
            rate.squared_errors.append(err * err)
            rate.n_complete += 1
        else:
            rate.n_blind += 1  # 如实标注盲区，没有瞎猜一个速率

    alerts = AlertStats()
    true_spike_starts = {s for s, r in true_rates.items() if r > threshold}
    alerts.true_windows = len(true_spike_starts)
    fired_starts = {s for s, p in finals.items()
                    if p.complete and p.rate is not None and p.rate > threshold}
    alerts.fired = len(fired_starts)
    alerts.true_positive = len(fired_starts & true_spike_starts)
    alerts.false_positive = len(fired_starts - true_spike_starts)
    alerts.false_negative = len(true_spike_starts - fired_starts)
    for s in sorted(fired_starts - true_spike_starts):
        alerts.false_alert_details.append(
            f"{truth.cfg.target} 窗口起始 {s:.0f}s：报 {finals[s].rate:.2f}/s，"
            f"真值 {true_rates[s]:.2f}/s")
    for s in sorted(true_spike_starts - fired_starts):
        alerts.missed_alert_details.append(
            f"{truth.cfg.target} 窗口起始 {s:.0f}s：真值 {true_rates[s]:.2f}/s 未报")
    return PipelineReport(truth.cfg.target, rate, alerts, reconciliation,
                          len(publications), revisions)


def _evaluate_naive(
    publications: list[NaiveResult],
    truth: GroundTruth,
    width: float,
    threshold: float,
    reconciliation: Reconciliation,
    max_window_start: float,
) -> PipelineReport:
    rate = RateStats()
    true_rates = {s: r for s, r in truth.true_window_rates(width)
                  if s <= max_window_start}
    by_start = {p.start: p for p in publications
                if p.target == truth.cfg.target and p.start <= max_window_start}
    for start, true_rate in true_rates.items():
        pub = by_start.get(start)
        if pub is None:
            rate.n_blind += 1
            continue
        # 朴素管线对任何窗口都硬出速率（错误 3），全部参与误差统计。
        err = pub.rate - true_rate
        rate.abs_errors.append(abs(err))
        rate.squared_errors.append(err * err)
        rate.n_complete += 1

    alerts = AlertStats()
    true_spike_starts = {s for s, r in true_rates.items() if r > threshold}
    alerts.true_windows = len(true_spike_starts)
    fired_starts = {s for s, p in by_start.items() if p.rate > threshold}
    alerts.fired = len(fired_starts)
    alerts.true_positive = len(fired_starts & true_spike_starts)
    alerts.false_positive = len(fired_starts - true_spike_starts)
    alerts.false_negative = len(true_spike_starts - fired_starts)
    for s in sorted(fired_starts - true_spike_starts):
        reason = ",".join(sorted(by_start[s].reasons)) or "无"
        alerts.false_alert_details.append(
            f"{truth.cfg.target} 窗口起始 {s:.0f}s：报 {by_start[s].rate:.2f}/s，"
            f"真值 {true_rates[s]:.2f}/s（来源 {reason}）")
    for s in sorted(true_spike_starts - fired_starts):
        alerts.missed_alert_details.append(
            f"{truth.cfg.target} 窗口起始 {s:.0f}s：真值 {true_rates[s]:.2f}/s 未报")
    return PipelineReport(truth.cfg.target, rate, alerts, reconciliation,
                          len(publications), 0)


def _reconcile(store: MetricStore, cfg: EpisodeConfig, truth: GroundTruth,
               width: float) -> Reconciliation:
    """总量对账：证明修正规则没有凭空造增量，也没有悄悄丢增量。

    严格恒等式（每一份真实增量恰好落到一个互斥桶里）：
        真实总增量
          = placed 配对增量（已定位到窗口）
          + unplaced 配对增量（gap/reset/reset_gap 中实际观测到的部分）
          + 重启永久丢失（旧进程在“最后观测点 -> 重启”之间无人读到的部分）

    reset 与 lost 不重叠：reset 配对的 delta 是新进程重启*之后*读到的计数，
    lost 只统计重启*之前*未被读到的旧进程增量。
    """
    samples = store.samples_for(cfg.target)
    expected, gap_factor = store.target_meta(cfg.target)
    pairs = pairs_from_samples(samples, expected, gap_factor)
    observed = sum(p.delta for p in pairs if p.placed)
    unplaced = sum(p.delta for p in pairs
                   if p.reason in (Reason.GAP, Reason.RESET, Reason.RESET_GAP))
    lost = truth.lost_at_restarts(samples)
    tail = truth.unobserved_tail(samples)
    true_total = truth.integrate(0.0, cfg.duration)
    accounted = observed + unplaced + lost + tail
    return Reconciliation(
        true_total=true_total, observed_in_windows=observed, unplaced=unplaced,
        permanently_lost=lost, tail_unobserved=tail,
        accounted_fraction=accounted / true_total if true_total else 1.0,
    )


def run_experiment(
    episodes: list[EpisodeConfig],
    width: float = 60.0,
    threshold_multiplier: float = 2.0,
) -> dict:
    """跑完整对照实验，返回结构化结果（供报告与单测共用）。"""
    stores = {name: MetricStore() for name in ("aligned", "provisional", "naive")}
    rules: dict[str, SpikeRule] = {}
    pipelines = {}
    alert_mgrs: dict[str, AlertManager] = {}
    truths: dict[str, GroundTruth] = {}
    thresholds: dict[str, float] = {}

    for cfg in episodes:
        threshold = cfg.base_rate * threshold_multiplier
        thresholds[cfg.target] = threshold
        rules[cfg.target] = SpikeRule(f"spike:{cfg.target}", threshold)
        for name, store in stores.items():
            store.register_target(cfg.target, cfg.interval)
        pipelines[("aligned", cfg.target)] = AlignedPipeline(
            stores["aligned"], width, WATERMARK_LAG, ALLOWED_LATENESS)
        pipelines[("provisional", cfg.target)] = ProvisionalPipeline(
            stores["provisional"], width, WATERMARK_LAG, ALLOWED_LATENESS)
        pipelines[("naive", cfg.target)] = NaivePipeline(stores["naive"], width)
        alert_mgrs[("aligned", cfg.target)] = AlertManager([rules[cfg.target]])
        alert_mgrs[("provisional", cfg.target)] = AlertManager([rules[cfg.target]])
        truths[cfg.target] = GroundTruth(cfg)

    all_samples: list[tuple[str, Sample]] = []
    for cfg in episodes:
        samples, _ = generate_samples(cfg)
        all_samples.extend((cfg.target, s) for s in samples)
    all_samples.sort(key=lambda x: x[1].ingest_ts)

    for target, sample in all_samples:
        a_out = pipelines[("aligned", target)].ingest(sample)
        p_out = pipelines[("provisional", target)].ingest(
            Sample(target, sample.ts, sample.value, sample.ingest_ts, sample.seq))
        pipelines[("naive", target)].ingest(
            Sample(target, sample.ts, sample.value, sample.ingest_ts, sample.seq))
        for r in a_out:
            alert_mgrs[("aligned", target)].handle(r, sample.ingest_ts)
        for r in p_out:
            alert_mgrs[("provisional", target)].handle(r, sample.ingest_ts)

    reports: dict[str, list[PipelineReport]] = {"aligned": [], "provisional": [], "naive": []}
    provisional_event_stats = {"pending": 0, "revoked": 0, "blind_spot": 0}
    aligned_event_stats = {"blind_spot": 0}
    for cfg in episodes:
        truth = truths[cfg.target]
        threshold = thresholds[cfg.target]
        # 流结束时实际能被 watermark 关闭的最后一个窗口起点，尾部窗口不参与评估。
        max_window_start = (
            math.floor((cfg.duration - WATERMARK_LAG) / width) - 1
        ) * width
        rec_corr = _reconcile(stores["aligned"], cfg, truth, width)
        reports["aligned"].append(_evaluate_corrected(
            "aligned",
            pipelines[("aligned", cfg.target)].publications,
            truth, width, threshold, rec_corr, max_window_start))
        reports["provisional"].append(_evaluate_corrected(
            "provisional",
            pipelines[("provisional", cfg.target)].publications,
            truth, width, threshold, rec_corr, max_window_start))
        rec_naive = _reconcile(stores["naive"], cfg, truth, width)
        reports["naive"].append(_evaluate_naive(
            pipelines[("naive", cfg.target)].publications,
            truth, width, threshold, rec_naive, max_window_start))

        for ev in alert_mgrs[("provisional", cfg.target)].events:
            if ev.phase in provisional_event_stats:
                provisional_event_stats[ev.phase] += 1
        for ev in alert_mgrs[("aligned", cfg.target)].events:
            if ev.phase == "blind_spot":
                aligned_event_stats["blind_spot"] += 1

    side_outputs = {name: stores[name].side_outputs() for name in stores}
    alert_events = {
        name: {cfg.target: alert_mgrs[(name, cfg.target)].events for cfg in episodes}
        for name in ("aligned", "provisional")
    }

    return {
        "width": width,
        "thresholds": thresholds,
        "reports": reports,
        "alert_events": alert_events,
        "event_counts": {
            "aligned": aligned_event_stats,
            "provisional": provisional_event_stats,
        },
        "side_outputs": side_outputs,
        "stores": stores,
        "pipelines": pipelines,
        "truths": truths,
    }
