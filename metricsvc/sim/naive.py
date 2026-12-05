"""朴素基线：刻意实现生产中常见的两类错误，用于对照误报警。

错误 1（归零处理）：相邻值下降时直接把新读数 v1 当作本区间增量
   （等价于“假装计数器从 v0 连续涨到 v0+v1”的错误变体，至少没有凭空
   加回旧值——但 v1 本身可能就是很大的累计值，足以打出假突增）。
错误 2（缺口处理）：不识别采集缺口，把跨离线区间的整段增量全部记到
   恢复后的那个窗口，盲区窗口反而速率为 0，恢复窗口速率虚高。
错误 3（盲区告警）：无论覆盖是否完整都按观测计数/窗口长度出速率并告警。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from metricsvc.models import Sample
from metricsvc.storage import MetricStore

# 与修正策略一致的 watermark 滞后，保证三条管线在同一时间尺度上关闭窗口。
WATERMARK_LAG = 30.0


@dataclass
class NaiveWindow:
    target: str
    start: float
    width: float
    observed: float = 0.0
    reasons: dict = field(default_factory=dict)

    @property
    def rate(self) -> float:
        return self.observed / self.width


@dataclass
class NaiveResult:
    target: str
    start: float
    width: float
    observed: float
    rate: float
    reasons: dict[str, int] = field(default_factory=dict)


class NaivePipeline:
    """与修正策略相同的输入接口，但内部不使用 classify_pair。"""

    label = "naive"

    def __init__(self, store: MetricStore, width: float) -> None:
        self.store = store
        self.width = width
        self._windows: dict[tuple[str, int], NaiveWindow] = {}
        self.publications: list[NaiveResult] = []
        self._published: set[tuple[str, int]] = set()

    def _window(self, target: str, idx: int) -> NaiveWindow:
        key = (target, idx)
        win = self._windows.get(key)
        if win is None:
            win = NaiveWindow(target, idx * self.width, self.width)
            self._windows[key] = win
        return win

    def ingest(self, sample: Sample) -> list[NaiveResult]:
        if self.store.insert_sample(sample) == "duplicate":
            return []
        samples = self.store.samples_for(sample.target)
        # 朴素实现：每次全量重算（与修正策略同样确定性），但规则是错的。
        self._windows.clear()
        self._published.clear()
        self.publications.clear()
        prev: Sample | None = None
        for cur in samples:
            if prev is not None and cur.ts > prev.ts:
                if cur.value >= prev.value:
                    delta = cur.value - prev.value          # 不识别缺口
                    tag = "normal"
                else:
                    delta = cur.value                        # 错误 1：归零当增量
                    tag = "reset_bug"
                idx = int(cur.ts // self.width)
                win = self._window(cur.target, idx)
                win.observed += delta                       # 错误 2：全倒进单窗口
                win.reasons[tag] = win.reasons.get(tag, 0) + 1
            prev = cur

        max_ingest = max(s.ingest_ts for s in samples)
        closed_idx = int((max_ingest - WATERMARK_LAG - self.width) // self.width)
        out: list[NaiveResult] = []
        for (target, idx), win in sorted(self._windows.items()):
            if idx <= closed_idx and (target, idx) not in self._published:
                result = NaiveResult(target, win.start, self.width,
                                     win.observed, win.rate, dict(win.reasons))
                self.publications.append(result)
                self._published.add((target, idx))
                out.append(result)
        return out
