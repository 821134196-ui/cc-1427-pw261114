"""速率查询：直接基于存储中的原始样本，复用统一修正规则即时计算。

查询路径与写入路径调用同一个 :func:`classify_pair`，因此“告警看到的速率”
和“用户查到的速率”不可能出现两套口径。
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import WindowState, pairs_from_samples
from .storage import MetricStore


@dataclass(frozen=True)
class QueryPoint:
    target: str
    start: float
    width: float
    observed: float
    coverage: float
    complete: bool
    rate: float | None
    lower_bound_rate: float
    reasons: dict[str, int]

    def explain(self) -> str:
        if self.complete:
            return (f"{self.target} [{self.start:.0f},{self.start + self.width:.0f}) "
                    f"rate={self.rate:.4f}/s（完整覆盖）")
        return (
            f"{self.target} [{self.start:.0f},{self.start + self.width:.0f}) "
            f"rate=未知（覆盖 {self.coverage:.0f}/{self.width:.0f}s，"
            f"盲区 {self.width - self.coverage:.0f}s），"
            f"lower_bound={self.lower_bound_rate:.4f}/s"
        )


def query_rates(store: MetricStore, target: str, width: float,
                start: float | None = None, end: float | None = None,
                mode: str = "strict") -> list[QueryPoint]:
    """按固定窗口查询速率。

    Args:
        mode: ``strict`` 时不完整窗口 rate 为 None；``lower_bound`` 时返回
            下界速率并显式标注 complete=False。两种模式都不会插值补盲区。
    """
    meta = store.target_meta(target)
    if meta is None:
        raise KeyError(f"未注册 target: {target}")
    expected, gap_factor = meta
    samples = [s for s in store.samples_for(target)
               if (start is None or s.ts >= start) and (end is None or s.ts < end)]
    if len(samples) < 2:
        return []

    pairs = pairs_from_samples(samples, expected, gap_factor)
    windows: dict[int, WindowState] = {}
    for p in pairs:
        lo = int(p.t0 // width)
        hi = int((p.t1 - 1e-9) // width)
        for idx in range(lo, hi + 1):
            win = windows.get(idx)
            if win is None:
                win = WindowState(target, idx * width, width)
                windows[idx] = win
            win.add_pair(p, p.t1)

    points: list[QueryPoint] = []
    for idx in sorted(windows):
        win = windows[idx]
        complete = win.is_complete()
        lower = win.observed / width
        rate = (win.observed / width) if complete else (
            lower if mode == "lower_bound" else None
        )
        points.append(QueryPoint(
            target=target, start=win.start, width=width, observed=win.observed,
            coverage=win.coverage, complete=complete, rate=rate,
            lower_bound_rate=lower, reasons=dict(win.reasons),
        ))
    return points
