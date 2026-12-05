"""窗口聚合与两种发布策略。

两种策略共用 :func:`metricsvc.models.classify_pair` 与 :class:`WindowState`，
区别仅在“什么时候把窗口结果交给查询/告警”：

* :class:`AlignedPipeline`（等齐再聚合）：watermark 越过窗口上界才发布唯一
  终值；迟到且超出容忍期的样本进 side output，不篡改已发布结果。
* :class:`ProvisionalPipeline`（先临时值再修正）：窗口上界一过就发布
  lower-bound 临时值（明确标注不完整），watermark 关闭时再发确认或修正，
  告警据此支持先挂起、后确认/撤回，版本号可追溯。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .models import Pair, Reason, Sample, WindowState, pairs_from_samples
from .storage import MetricStore, SideOutput


@dataclass(frozen=True)
class WindowResult:
    """对外发布的窗口速率结果（两种策略结构完全一致）。"""

    target: str
    start: float
    width: float
    observed: float
    coverage: float
    complete: bool
    rate: float | None
    """完整窗口：观测计数/窗口长度。不完整：``None``（strict）。"""

    lower_bound_rate: float
    """无论完整与否都可给的下界速率 = 观测计数/窗口长度。
    不完整时它是真实速率的下界，绝不冒充真实值。"""

    status: str
    """``provisional`` | ``final`` | ``revised`` | ``revoked``。"""

    revision: int
    watermark: float
    reasons: dict[str, int] = field(default_factory=dict)

    def explain(self) -> str:
        blind = self.width - self.coverage
        if self.complete:
            tail = f"覆盖 {self.coverage:.0f}s/{self.width:.0f}s，速率={self.rate:.4f}/s"
        else:
            tail = (
                f"仅覆盖 {self.coverage:.0f}s/{self.width:.0f}s（盲区 {blind:.0f}s），"
                f"真实速率未知，下界={self.lower_bound_rate:.4f}/s"
            )
        return f"[{self.status} rev={self.revision}] {self.target} " \
               f"窗口[{self.start:.0f},{self.start + self.width:.0f}) {tail}"


def window_starts(ts: float, width: float) -> int:
    return math.floor(ts / width)


class _BasePipeline:
    def __init__(self, store: MetricStore, width: float,
                 watermark_lag: float, allowed_lateness: float) -> None:
        self.store = store
        self.width = width
        self.watermark_lag = watermark_lag
        self.allowed_lateness = allowed_lateness
        self.watermark = -math.inf
        self._samples: dict[str, list[Sample]] = {}
        self._windows: dict[tuple[str, int], WindowState] = {}
        self.publications: list[WindowResult] = []
        """全部发布记录（含修正），供实验对照与审计。"""

    # ---- 内部工具 -------------------------------------------------------

    def _meta(self, target: str) -> tuple[float, float]:
        meta = self.store.target_meta(target)
        if meta is None:
            raise KeyError(f"未注册 target: {target}")
        return meta

    def _window(self, target: str, idx: int) -> WindowState:
        key = (target, idx)
        win = self._windows.get(key)
        if win is None:
            win = WindowState(target, idx * self.width, self.width)
            self._windows[key] = win
        return win

    def _rebuild_target(self, target: str, samples: list[Sample],
                        max_ingest: float) -> tuple[list[Pair], list[WindowState]]:
        """乱序样本到达后，重算该 target 的配对与受影响窗口。

        重算而不是增量打补丁，保证“迟到数据修正历史”时规则只走一遍，
        不会因处理顺序不同产生不同结果（确定性）。
        """
        expected, gap_factor = self._meta(target)
        pairs = pairs_from_samples(samples, expected, gap_factor)
        touched: set[int] = set()
        for p in pairs:
            lo = window_starts(p.t0, self.width)
            hi = window_starts(p.t1 - 1e-9, self.width)
            for idx in range(lo, hi + 1):
                win = self._window(target, idx)
                # 清空后由本次全量配对重建，避免重复累加。
                win.observed = 0.0
                win.coverage = 0.0
                win.reasons = {}
                touched.add(idx)
        for p in pairs:
            lo = window_starts(p.t0, self.width)
            hi = window_starts(p.t1 - 1e-9, self.width)
            for idx in range(lo, hi + 1):
                self._window(target, idx).add_pair(p, max_ingest)
        return pairs, [self._window(target, i) for i in sorted(touched)]

    def _make_result(self, win: WindowState, status: str, revision: int) -> WindowResult:
        complete = win.is_complete()
        lower = win.observed / self.width
        return WindowResult(
            target=win.target,
            start=win.start,
            width=self.width,
            observed=win.observed,
            coverage=win.coverage,
            complete=complete,
            rate=(win.observed / self.width) if complete else None,
            lower_bound_rate=lower,
            status=status,
            revision=revision,
            watermark=self.watermark,
            reasons=dict(win.reasons),
        )

    def _side_output(self, sample: Sample, kind: str, detail: str) -> None:
        self.store.record_side_output(
            SideOutput(sample.target, sample.ts, sample.ingest_ts, kind, detail)
        )

    # ---- 由子类实现 -----------------------------------------------------

    def ingest(self, sample: Sample) -> list[WindowResult]:  # pragma: no cover
        raise NotImplementedError


class AlignedPipeline(_BasePipeline):
    """策略一：等齐再聚合。窗口关闭前对外不可见，只发布终值。"""

    def ingest(self, sample: Sample) -> list[WindowResult]:
        if self.store.insert_sample(sample) == "duplicate":
            self._side_output(sample, "duplicate", "同一事件时间重复上报，幂等忽略")
            return []

        samples = self.store.samples_for(sample.target)
        self._samples[sample.target] = samples
        max_ingest = max(s.ingest_ts for s in samples)

        # watermark = 最大到达时间 - 容忍乱序延迟。
        self.watermark = max(self.watermark, max_ingest - self.watermark_lag)

        pairs, touched = self._rebuild_target(sample.target, samples, max_ingest)
        self._audit_pairs(sample.target, pairs)

        out: list[WindowResult] = []
        closed_idx = math.floor((self.watermark - self.width) / self.width)
        for win in touched:
            idx = window_starts(win.start, self.width)
            if idx <= closed_idx and not getattr(win, "_published", False):
                result = self._make_result(win, "final", 0)
                win._published = True  # type: ignore[attr-defined]
                self.publications.append(result)
                out.append(result)

        # 超过最大容忍期才到达的样本：窗口早已发布，无法再修正 -> side output。
        lateness = sample.ingest_ts - sample.ts
        if lateness > self.allowed_lateness and sample.ingest_ts > self.watermark:
            self._side_output(
                sample, "too_late",
                f"迟到 {lateness:.0f}s 超过容忍期 {self.allowed_lateness:.0f}s，"
                f"窗口终值已发布，样本仅留存不参与聚合",
            )
        return out

    def _audit_pairs(self, target: str, pairs: list[Pair]) -> None:
        existing = {(s.target, s.ts, s.kind) for s in self.store.side_outputs(target)}
        for p in pairs:
            if p.reason in (Reason.GAP, Reason.RESET, Reason.RESET_GAP):
                key = (target, p.t1, "unplaced_" + p.reason.value)
                if key not in existing:
                    self.store.record_side_output(SideOutput(
                        target, p.t1, p.t1, "unplaced_" + p.reason.value,
                        p.explain(),
                    ))


class ProvisionalPipeline(_BasePipeline):
    """策略二：先出临时值，watermark 关闭时确认或修正，支持撤回。"""

    def __init__(self, store: MetricStore, width: float,
                 watermark_lag: float, allowed_lateness: float) -> None:
        super().__init__(store, width, watermark_lag, allowed_lateness)
        self._revisions: dict[tuple[str, int], int] = {}
        self._closed: set[tuple[str, int]] = set()
        self._last_signature: dict[tuple[str, int], tuple] = {}

    def ingest(self, sample: Sample) -> list[WindowResult]:
        if self.store.insert_sample(sample) == "duplicate":
            self._side_output(sample, "duplicate", "同一事件时间重复上报，幂等忽略")
            return []

        samples = self.store.samples_for(sample.target)
        self._samples[sample.target] = samples
        max_ingest = max(s.ingest_ts for s in samples)
        self.watermark = max(self.watermark, max_ingest - self.watermark_lag)

        pairs, touched = self._rebuild_target(sample.target, samples, max_ingest)
        self._audit_pairs(sample.target, pairs)

        out: list[WindowResult] = []
        closed_idx = math.floor((self.watermark - self.width) / self.width)
        for win in touched:
            key = (win.target, window_starts(win.start, self.width))
            signature = (round(win.observed, 9), round(win.coverage, 9), win.is_complete())
            if key in self._closed:
                # 已关闭窗口被迟到样本改变：发 revised；容忍期外另记 side output。
                if signature != self._last_signature.get(key):
                    if sample.ingest_ts - sample.ts > self.allowed_lateness:
                        self._side_output(
                            sample, "too_late",
                            f"迟到 {sample.ingest_ts - sample.ts:.0f}s 超容忍期，"
                            f"修正仅作审计，下游应自行决定是否采用",
                        )
                    rev = self._revisions.get(key, 0) + 1
                    self._revisions[key] = rev
                    result = self._make_result(win, "revised", rev)
                    self._last_signature[key] = signature
                    self.publications.append(result)
                    out.append(result)
                continue

            if key[1] <= closed_idx:
                # 首次 watermark 关闭永远记 final（即使此前发过 provisional）；
                # 关闭之后再被迟到样本改变，才走 revised。
                result = self._make_result(win, "final", self._revisions.get(key, 0))
                self._closed.add(key)
                self._last_signature[key] = signature
                self.publications.append(result)
                out.append(result)
            else:
                # 窗口上界已过但 watermark 未到：发布/刷新 provisional。
                if win.start + self.width <= max_ingest and signature != self._last_signature.get(key):
                    rev = self._revisions.get(key, 0) + 1
                    self._revisions[key] = rev
                    result = self._make_result(win, "provisional", rev)
                    self._last_signature[key] = signature
                    self.publications.append(result)
                    out.append(result)
        return out

    def _audit_pairs(self, target: str, pairs: list[Pair]) -> None:
        existing = {(s.target, s.ts, s.kind) for s in self.store.side_outputs(target)}
        for p in pairs:
            if p.reason in (Reason.GAP, Reason.RESET, Reason.RESET_GAP):
                key = (target, p.t1, "unplaced_" + p.reason.value)
                if key not in existing:
                    self.store.record_side_output(SideOutput(
                        target, p.t1, p.t1, "unplaced_" + p.reason.value,
                        p.explain(),
                    ))
