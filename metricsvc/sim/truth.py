"""真实样本流模拟器与独立真值（ground truth）。

模拟器同时扮演三个角色：
  1. 产生计数器“真实世界”：分段恒定速率 + 已知突增事件，计数器是速率的积分；
  2. 制造两类故障：进程重启（计数器归零，重启前增量永久丢失）、
     采集器离线（样本缓存，恢复后批量回补，到达顺序晚于新样本）；
  3. 独立记录真值：每个窗口的真实速率、重启时永久丢失的增量，
     用于离线评估两种策略与朴素基线——评估标准不来自被测系统自身。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from metricsvc.models import Sample


@dataclass(frozen=True)
class Burst:
    start: float
    end: float
    rate: float  # 突增期间的额外速率（叠加在 base_rate 上）


@dataclass
class EpisodeConfig:
    target: str
    duration: float
    interval: float
    base_rate: float
    seed: int
    restarts: list[float] = field(default_factory=list)
    """进程重启时刻（计数器归零）。"""
    offline: list[tuple[float, float]] = field(default_factory=list)
    """采集器离线区间，区间内样本缓存、恢复后批量回补。"""
    lost_ranges: list[tuple[float, float]] = field(default_factory=list)
    """缓存丢失区间（进程被杀/缓冲区溢出）：区间内事件永久缺失，
    恢复后配对必然形成 gap——这才是 unplaced 增量的真实来源。"""
    bursts: list[Burst] = field(default_factory=list)

    def is_offline(self, ts: float) -> bool:
        return any(a <= ts < b for a, b in self.offline)

    def is_lost(self, ts: float) -> bool:
        return any(a <= ts < b for a, b in self.lost_ranges)


class GroundTruth:
    """独立于采集系统的真实世界状态与查询。"""

    def __init__(self, cfg: EpisodeConfig) -> None:
        self.cfg = cfg
        restarts = sorted(cfg.restarts)
        self._restarts = restarts

    def rate_at(self, t: float) -> float:
        rate = self.cfg.base_rate
        for b in self.cfg.bursts:
            if b.start <= t < b.end:
                rate += b.rate
        return rate

    def integrate(self, a: float, b: float) -> float:
        """真实速率在 [a, b) 上的积分（解析计算，无采样误差）。"""
        if b <= a:
            return 0.0
        cuts = {a, b}
        for burst in self.cfg.bursts:
            cuts.add(max(a, min(b, burst.start)))
            cuts.add(max(a, min(b, burst.end)))
        xs = sorted(c for c in cuts if a <= c <= b)
        total = 0.0
        for lo, hi in zip(xs, xs[1:]):
            total += self.rate_at((lo + hi) / 2) * (hi - lo)
        return total

    def process_start(self, t: float) -> float:
        start = 0.0
        for r in self._restarts:
            if r <= t:
                start = r
            else:
                break
        return start

    def counter_value(self, t: float) -> float:
        """t 时刻计数器读数 = 当前进程启动以来真实速率积分。"""
        return self.integrate(self.process_start(t), t)

    def lost_at_restarts(self, samples) -> float:
        """每次重启时随旧进程永久丢失、任何采集器都不可能再读到的增量。

        严格口径：只统计“旧进程最后一个被读到的样本 -> 重启时刻”之间的真实
        增量。进程启动到最后样本之间的增量已被 placed 配对覆盖，不能再算。
        """
        total = 0.0
        by_ts = sorted(s.ts for s in samples)
        for r in self._restarts:
            prior = [t for t in by_ts if t < r]
            last_seen = prior[-1] if prior else self.process_start(r - 1e-9)
            total += self.integrate(last_seen, r)
        return total

    def unobserved_tail(self, samples) -> float:
        """最后一个样本事件时间之后产生、流结束前无人读到的真实增量。

        这部分与重启无关，但同样永远不会进入存储；对账时必须单列，
        否则恒等式会在流尾天然对不上。
        """
        last_ts = max(s.ts for s in samples)
        return self.integrate(last_ts, self.cfg.duration)

    def true_window_rates(self, width: float, start: float = 0.0) -> list[tuple[float, float]]:
        """返回 [(window_start, 真实平均速率), ...]，只含完整落在 duration 内的窗口。"""
        out = []
        w = start
        while w + width <= self.cfg.duration:
            out.append((w, self.integrate(w, w + width) / width))
            w += width
        return out


def generate_samples(cfg: EpisodeConfig) -> tuple[list[Sample], GroundTruth]:
    """按故障脚本生成带真实到达时间（可能乱序）的样本流。

    重启时刻会被强制加入采样点（重启后读数为 0），使三段真实增量严格互斥：
    旧进程“最后观测点->重启”为永久丢失；重启后的新进程读数进 reset 配对；
    普通区间进 placed/unplaced，对账恒等式才能闭合。
    """
    rng = random.Random(cfg.seed)
    truth = GroundTruth(cfg)
    sample_times: list[float] = [t for t in _frange(0.0, cfg.duration, cfg.interval)]
    for r in cfg.restarts:
        if r not in sample_times:
            sample_times.append(float(r))
    sample_times.sort()
    samples: list[Sample] = []
    buffered: list[Sample] = []
    seq = 0
    prev_offline = False
    for ts in sample_times:
        value = truth.counter_value(ts)
        offline_now = cfg.is_offline(ts)
        if offline_now:
            # 采集器离线：本地缓存，恢复后批量回补（回补时间晚于实时样本）。
            # 若落在缓存丢失区间，该事件永久消失，任何回补都带不回来。
            if not cfg.is_lost(ts):
                buffered.append(Sample(cfg.target, ts, value, ingest_ts=-1.0, seq=seq))
        else:
            latency = rng.uniform(1.0, 3.0)
            samples.append(Sample(cfg.target, ts, value, ingest_ts=ts + latency, seq=seq))
            # 离线恢复：把缓存样本以批量、轻微抖动的方式送达，天然乱序。
            if buffered and prev_offline and not offline_now:
                flush_at = ts + rng.uniform(2.0, 4.0)
                for old in buffered:
                    jitter = rng.uniform(0.0, 2.0)
                    samples.append(Sample(
                        old.target, old.ts, old.value,
                        ingest_ts=flush_at + jitter, seq=old.seq,
                    ))
                buffered.clear()
        prev_offline = offline_now
        seq += 1
    # 结束时仍未送出的缓存
    for old in buffered:
        samples.append(Sample(old.target, old.ts, old.value,
                              ingest_ts=cfg.duration + 5.0, seq=old.seq))
    samples.sort(key=lambda s: s.ingest_ts)
    return samples, truth


def _frange(start: float, stop: float, step: float):
    n = 0
    while start + n * step <= stop + 1e-9:
        yield start + n * step
        n += 1


def default_episodes(duration: float = 1200.0, interval: float = 10.0) -> list[EpisodeConfig]:
    """三目标的固定脚本，覆盖在线重启、离线、离线中重启、缓存丢失、真实突增等情形。"""
    return [
        EpisodeConfig(
            target="host-a:net.rx",
            duration=duration, interval=interval, base_rate=50.0, seed=20261206,
            restarts=[305.0, 815.0],  # 一次在线重启，一次落在离线区间内
            offline=[(180.0, 270.0), (780.0, 870.0)],
            # 离线中缓冲区溢出：200-250 的样本永久丢失 -> gap 配对与 unplaced 增量。
            lost_ranges=[(200.0, 250.0), (790.0, 810.0)],
            bursts=[
                Burst(420.0, 480.0, 150.0),   # 真实突增，应被两条策略都报出
                Burst(960.0, 1020.0, 80.0),   # 较温和的真实突增
            ],
        ),
        EpisodeConfig(
            target="host-b:disk.writes",
            duration=duration, interval=interval, base_rate=12.0, seed=777,
            restarts=[600.0],
            offline=[(400.0, 460.0), (1000.0, 1120.0)],  # 第二段离线 120s
            # 第二段离线同时丢失全部缓存：恢复窗口将独自吞下 120s 的真实增量，
            # 朴素管线速率虚高打穿阈值；修正策略标 gap、unplaced 不造速率。
            lost_ranges=[(410.0, 450.0), (1005.0, 1115.0)],
            bursts=[
                Burst(150.0, 210.0, 60.0),    # 部分发生在离线前
                Burst(700.0, 760.0, 200.0),   # 强真实突增
            ],
        ),
        EpisodeConfig(
            # 长时间稳定运行后，在一次离线中重启：恢复时新进程已运行很久、
            # 累计读数很大。朴素管线把整个新进程读数倒进恢复窗口打出假突增；
            # 修正策略识别为 reset_gap，标 unplaced 且只承认实际观测值。
            target="host-c:http.requests",
            duration=duration, interval=interval, base_rate=20.0, seed=4242,
            restarts=[905.0],
            offline=[(240.0, 300.0), (900.0, 960.0)],
            lost_ranges=[(250.0, 290.0)],
            bursts=[
                Burst(500.0, 560.0, 40.0),     # 唯一真实突增（真值 60/s > 阈值 40）
            ],
        ),
    ]
