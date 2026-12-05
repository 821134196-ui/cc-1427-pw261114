"""告警规则：与速率查询共享同一份修正后的窗口结果。

关键约束：
  * 计数类告警（速率突增）只在**完整窗口**上触发；不完整窗口只有 lower-bound，
    拿下界去比阈值正是“缺口后误报”的根源。
  * 不完整窗口改为发布 ``blind_spot`` 解释性通告，说明盲区时长与原因。
  * 临时值策略下，provisional 结果只产生 ``pending`` 事件；窗口关闭后
    ``final`` 确认（fired），若修正使速率回落则 ``revoked``——撤回链路本身
    就是“先临时值再修正”策略可解释性的一部分。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .engine import WindowResult


@dataclass(frozen=True)
class SpikeRule:
    name: str
    rate_threshold: float
    min_coverage_fraction: float = 1.0
    """覆盖率低于该比例的窗口不允许触发突增告警，默认 1.0（只信完整窗口）。"""


@dataclass(frozen=True)
class AlertEvent:
    rule: str
    target: str
    window_start: float
    phase: str  # pending | fired | revoked | blind_spot
    rate: float | None
    lower_bound_rate: float
    threshold: float | None
    coverage: float
    width: float
    revision: int
    detail: str

    def key(self) -> tuple[str, str, float]:
        return (self.rule, self.target, self.window_start)


class AlertManager:
    """有状态的告警生命周期管理，按发布结果序列推进。"""

    def __init__(self, rules: list[SpikeRule]) -> None:
        self.rules = rules
        self.events: list[AlertEvent] = []
        self._phase: dict[tuple[str, str, float], str] = {}

    def handle(self, result: WindowResult, now: float) -> list[AlertEvent]:
        events: list[AlertEvent] = []
        coverage_fraction = result.coverage / result.width if result.width else 0.0
        for rule in self.rules:
            key = (rule.name, result.target, result.start)
            prev_phase = self._phase.get(key)
            blind = coverage_fraction < rule.min_coverage_fraction

            if blind and result.status != "revoked":
                # 盲区通告是解释性信息；若此前已挂起/触发，突增已无法被证实，
                # 必须同时撤回，不能让一个 pending 告警静默悬挂。
                event = AlertEvent(
                    rule=rule.name, target=result.target, window_start=result.start,
                    phase="blind_spot", rate=result.rate,
                    lower_bound_rate=result.lower_bound_rate,
                    threshold=rule.rate_threshold, coverage=result.coverage,
                    width=result.width, revision=result.revision,
                    detail=(
                        f"窗口覆盖率 {coverage_fraction:.0%}，存在 "
                        f"{result.width - result.coverage:.0f}s 观测盲区"
                        f"（{','.join(sorted(result.reasons)) or '无配对'}），"
                        f"不依据下界 {result.lower_bound_rate:.4f}/s 触发突增告警"
                    ),
                )
                events.append(event)
                if prev_phase in ("pending", "fired"):
                    events.append(self._make(
                        rule, result, "revoked",
                        f"窗口出现观测盲区，无法证实突增，撤回此前 {prev_phase} 告警",
                    ))
                self._phase[key] = "blind_spot"
                continue

            over = result.rate is not None and result.rate > rule.rate_threshold

            if result.status == "provisional":
                if over:
                    events.append(self._make(rule, result, "pending",
                                             "临时值超阈值，挂起等待窗口关闭确认"))
                    self._phase[key] = "pending"
            elif result.status in ("final", "revised"):
                prev = self._phase.get(key)
                if over:
                    phase = "fired"
                    detail = f"终值速率 {result.rate:.4f}/s 超阈值 {rule.rate_threshold}/s"
                    if prev == "pending":
                        detail = "临时挂起经终值确认：" + detail
                    events.append(self._make(rule, result, phase, detail))
                    self._phase[key] = "fired"
                elif prev in ("pending", "fired"):
                    events.append(self._make(
                        rule, result, "revoked",
                        f"修正后速率 {result.rate:.4f}/s 未超阈值，撤回此前 {prev} 告警",
                    ))
                    self._phase[key] = "revoked"
        self.events.extend(events)
        return events

    @staticmethod
    def _make(rule: SpikeRule, r: WindowResult, phase: str, detail: str) -> AlertEvent:
        return AlertEvent(
            rule=rule.name, target=r.target, window_start=r.start, phase=phase,
            rate=r.rate, lower_bound_rate=r.lower_bound_rate,
            threshold=rule.rate_threshold, coverage=r.coverage, width=r.width,
            revision=r.revision, detail=detail,
        )

    def fired_keys(self) -> set[tuple[str, str, float]]:
        """截至当前最终仍处于 fired（未撤回）的告警键。"""
        return {k for k, phase in self._phase.items() if phase == "fired"}
