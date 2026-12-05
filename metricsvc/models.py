"""核心数据模型与可解释的配对修正规则。

本模块是全服务唯一的修正规则来源。存储层、速率查询、告警、两种聚合
策略都只调用 :func:`classify_pair`，不得各自实现 reset/gap 判断。

设计原则：
  * 只承认样本中实际观测到的计数，不凭空补齐进程重启期间丢失的增量；
  * 每一次增量都附带 ``reason`` 解释它是怎么来的、能不能计入速率；
  * 无法定位到具体时间窗口的真实增量（跨缺口、跨重启）标记为
    ``unplaced``，保留审计记录但不参与窗口速率。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable


class Reason(str, Enum):
    """相邻两个样本之间增量的解释类别。

    取值同时作为面向用户的解释码（字符串，可直接出现在报告/API 中）。
    """

    NORMAL = "normal"
    """单调增长且采样间隔正常，增量可直接计入速率。"""

    GAP = "gap"
    """单调增长，但中间存在采集缺口（离线），增量真实却无法定位时间，
    记为 unplaced，不塞进任何窗口。"""

    RESET = "reset"
    """值下降：进程重启、计数器归零。只承认新进程上实际观测到的部分，
    重启前丢失的增量不猜测。"""

    RESET_GAP = "reset_gap"
    """重启与采集缺口同时发生（离线期间重启），观测到的新值同样不可定位，
    记为 unplaced。"""

    DUPLICATE = "duplicate"
    """同一事件时间重复上报，增量为 0，幂等丢弃。"""

    STALE = "stale"
    """值持平（常见于计数器空闲），增量为 0，间隔正常。"""


# 可以计入窗口速率的配对类别；其余类别一律 unplaced。
PLACED_REASONS = frozenset({Reason.NORMAL, Reason.STALE})


@dataclass(frozen=True)
class Sample:
    """一条累计计数上报。

    Attributes:
        target: 目标标识（如 ``host-7:net.rx_bytes``）。
        ts: 事件时间，秒（计数器被读取的时刻）。
        value: 计数器在 ``ts`` 时刻的累计值，单调非减，重启后归零。
        ingest_ts: 到达本服务的时间，秒，可能晚于 ``ts``（回补）。
        seq: 采集器侧单调序号，用于审计与重复识别。
    """

    target: str
    ts: float
    value: float
    ingest_ts: float
    seq: int

    def as_tuple(self) -> tuple[str, float, float, float, int]:
        return (self.target, self.ts, self.value, self.ingest_ts, self.seq)


@dataclass(frozen=True)
class Pair:
    """按事件时间排序后，相邻两个样本之间的一段增量及其解释。"""

    target: str
    t0: float
    t1: float
    v0: float
    v1: float
    delta: float
    """承认的增量。对 reset/reset_gap 只取新进程实际观测值 ``v1``，
    绝不会把旧值加回来凑满。"""

    reason: Reason
    expected_interval: float
    """该 target 的预期采样间隔，用于判定缺口。"""

    gap_factor: float
    """间隔超过 ``expected_interval`` 多少倍算缺口。"""

    @property
    def elapsed(self) -> float:
        return self.t1 - self.t0

    @property
    def placed(self) -> bool:
        """该段增量能否按时间定位、计入窗口速率。"""
        return self.reason in PLACED_REASONS

    @property
    def is_gap(self) -> bool:
        return self.reason in (Reason.GAP, Reason.RESET_GAP)

    @property
    def is_reset(self) -> bool:
        return self.reason in (Reason.RESET, Reason.RESET_GAP)

    def explain(self) -> str:
        """人类可读的一句话解释，供 API、报告、告警上下文共用。"""
        head = f"[{self.reason.value}] {self.target} {self.t0:.0f}->{self.t1:.0f}s"
        if self.reason is Reason.NORMAL:
            return f"{head}: 正常增量 {self.delta:g}（{self.elapsed:.0f}s）"
        if self.reason is Reason.STALE:
            return f"{head}: 计数持平，零增量（{self.elapsed:.0f}s）"
        if self.reason is Reason.GAP:
            return (
                f"{head}: 采集缺口 {self.elapsed:.0f}s，增量 {self.delta:g} 真实但"
                f"无法定位到具体窗口，记 unplaced，不补造速率"
            )
        if self.reason is Reason.RESET:
            return (
                f"{head}: 计数器 {self.v0:g}->{self.v1:g} 归零重启，只承认新进程"
                f"观测值 {self.delta:g}，重启前丢失部分不猜测"
            )
        if self.reason is Reason.RESET_GAP:
            return (
                f"{head}: 离线期间重启（{self.v0:g}->{self.v1:g}，缺口 {self.elapsed:.0f}s），"
                f"新进程观测 {self.delta:g} 不可定位，记 unplaced"
            )
        return f"{head}: 重复上报，幂等忽略"


def classify_pair(
    target: str,
    t0: float,
    t1: float,
    v0: float,
    v1: float,
    expected_interval: float,
    gap_factor: float = 3.0,
) -> Pair:
    """对相邻样本应用统一修正规则，返回带解释的配对。

    Args:
        expected_interval: 预期采样间隔（秒）。
        gap_factor: 实际间隔超过预期间隔的倍数阈值，超过即判定采集缺口。

    规则（与存储/查询/告警共享，禁止在别处另写一套）：

    1. ``t1 <= t0``：同一事件时间的重复上报 -> ``duplicate``。
    2. ``v1 < v0``：计数器归零/重启 -> ``reset``；若同时伴随缺口则
       ``reset_gap``。承认的增量只取新进程实际值 ``v1``（假设归零起点为 0），
       旧进程在重启前的增量已永久丢失，不补。
    3. ``v1 == v0``：计数持平 -> ``stale``，零增量。
    4. 单调增长但间隔超过 ``gap_factor * expected_interval`` -> ``gap``，
       增量保留为 unplaced 审计值，不分配给窗口。
    5. 其余 -> ``normal``，增量按时间区间与窗口求交计入速率。
    """
    if t1 <= t0:
        return Pair(target, t0, t1, v0, v1, 0.0, Reason.DUPLICATE,
                    expected_interval, gap_factor)

    gap_limit = expected_interval * gap_factor
    has_gap = (t1 - t0) > gap_limit

    if v1 < v0:
        reason = Reason.RESET_GAP if has_gap else Reason.RESET
        # 只取新进程上实际读到的计数；不做 v0 + v1 之类的“补满”。
        return Pair(target, t0, t1, v0, v1, float(v1), reason,
                    expected_interval, gap_factor)

    delta = float(v1 - v0)
    if v1 == v0:
        return Pair(target, t0, t1, v0, v1, 0.0, Reason.STALE,
                    expected_interval, gap_factor)
    if has_gap:
        return Pair(target, t0, t1, v0, v1, delta, Reason.GAP,
                    expected_interval, gap_factor)
    return Pair(target, t0, t1, v0, v1, delta, Reason.NORMAL,
                expected_interval, gap_factor)


def pairs_from_samples(
    samples: Iterable[Sample],
    expected_interval: float,
    gap_factor: float = 3.0,
) -> list[Pair]:
    """对同一 target、已按事件时间排序的样本流应用统一规则。"""
    ordered = sorted(samples, key=lambda s: (s.ts, s.seq))
    out: list[Pair] = []
    prev: Sample | None = None
    for cur in ordered:
        if prev is not None:
            out.append(
                classify_pair(
                    cur.target,
                    prev.ts,
                    cur.ts,
                    prev.value,
                    cur.value,
                    expected_interval,
                    gap_factor,
                )
            )
        prev = cur
    return out


@dataclass
class WindowState:
    """单个 target 单个聚合窗口的累积状态。

    覆盖时长 ``coverage`` 只累加 placed 配对与窗口的时间交集；窗口的真实
    时长与覆盖时长之差，恰好对应缺口/重启造成的“观测盲区”，可直接向用户
    解释，而不是用插值掩盖。
    """

    target: str
    start: float
    width: float
    observed: float = 0.0
    coverage: float = 0.0
    revisions: int = 0
    reasons: dict[str, int] = field(default_factory=dict)
    last_update_ingest: float = -math.inf

    @property
    def end(self) -> float:
        return self.start + self.width

    def add_pair(self, pair: Pair, now_ingest: float) -> None:
        if not pair.placed:
            # gap/reset/reset_gap/duplicate：不进入窗口分子与覆盖时长。
            return
        overlap = min(self.end, pair.t1) - max(self.start, pair.t0)
        if overlap <= 0:
            return
        self.observed += pair.delta * (overlap / pair.elapsed)
        self.coverage += overlap
        self.reasons[pair.reason.value] = self.reasons.get(pair.reason.value, 0) + 1
        self.last_update_ingest = max(self.last_update_ingest, now_ingest)

    def is_complete(self, tolerance: float = 1e-6) -> bool:
        """覆盖时长达到窗口全长才算完整，否则只能给 lower-bound。"""
        return self.coverage >= self.width - tolerance
