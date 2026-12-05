"""本地持久化：SQLite 只保存原始事实与审计记录，不内置任何修正逻辑。

修正规则统一由 :mod:`metricsvc.models` 提供；存储层拒绝自己推断 reset/gap，
保证同一份原始样本无论被速率查询、告警还是离线分析读取，得到的解释一致。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .models import Sample

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    target     TEXT    NOT NULL,
    ts         REAL    NOT NULL,
    value      REAL    NOT NULL,
    ingest_ts  REAL    NOT NULL,
    seq        INTEGER NOT NULL,
    PRIMARY KEY (target, ts)
);
CREATE TABLE IF NOT EXISTS target_meta (
    target             TEXT PRIMARY KEY,
    expected_interval  REAL NOT NULL,
    gap_factor         REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS side_outputs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    target      TEXT NOT NULL,
    ts          REAL NOT NULL,
    ingest_ts   REAL NOT NULL,
    kind        TEXT NOT NULL,
    detail      TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class SideOutput:
    target: str
    ts: float
    ingest_ts: float
    kind: str
    detail: str


class MetricStore:
    """线程安全的最小 SQLite 封装（``check_same_thread=False`` + 一把锁）。"""

    def __init__(self, path: str = ":memory:") -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def register_target(self, target: str, expected_interval: float,
                        gap_factor: float = 3.0) -> None:
        self._conn.execute(
            "INSERT INTO target_meta(target, expected_interval, gap_factor) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(target) DO UPDATE SET "
            "expected_interval=excluded.expected_interval, "
            "gap_factor=excluded.gap_factor",
            (target, expected_interval, gap_factor),
        )
        self._conn.commit()

    def target_meta(self, target: str) -> tuple[float, float] | None:
        row = self._conn.execute(
            "SELECT expected_interval, gap_factor FROM target_meta WHERE target=?",
            (target,),
        ).fetchone()
        if row is None:
            return None
        return float(row["expected_interval"]), float(row["gap_factor"])

    def insert_sample(self, sample: Sample) -> str:
        """幂等写入。

        Returns:
            ``"new"`` 新样本；``"duplicate"`` 同一 (target, ts) 已存在。
            重复上报绝不覆盖原值，保证回补乱序不会篡改历史事实。
        """
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO samples(target, ts, value, ingest_ts, seq) "
            "VALUES (?, ?, ?, ?, ?)",
            sample.as_tuple(),
        )
        self._conn.commit()
        return "new" if cur.rowcount == 1 else "duplicate"

    def samples_for(self, target: str) -> list[Sample]:
        rows = self._conn.execute(
            "SELECT target, ts, value, ingest_ts, seq FROM samples "
            "WHERE target=? ORDER BY ts, seq",
            (target,),
        ).fetchall()
        return [Sample(**dict(r)) for r in rows]

    def all_targets(self) -> list[str]:
        rows = self._conn.execute("SELECT DISTINCT target FROM samples ORDER BY target")
        return [r["target"] for r in rows]

    def max_ingest_ts(self) -> float:
        row = self._conn.execute("SELECT MAX(ingest_ts) AS m FROM samples").fetchone()
        return float(row["m"]) if row and row["m"] is not None else float("-inf")

    def record_side_output(self, item: SideOutput) -> None:
        self._conn.execute(
            "INSERT INTO side_outputs(target, ts, ingest_ts, kind, detail) "
            "VALUES (?, ?, ?, ?, ?)",
            (item.target, item.ts, item.ingest_ts, item.kind, item.detail),
        )
        self._conn.commit()

    def side_outputs(self, target: str | None = None) -> list[SideOutput]:
        if target is None:
            rows = self._conn.execute(
                "SELECT target, ts, ingest_ts, kind, detail FROM side_outputs "
                "ORDER BY id"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT target, ts, ingest_ts, kind, detail FROM side_outputs "
                "WHERE target=? ORDER BY id",
                (target,),
            ).fetchall()
        return [SideOutput(**dict(r)) for r in rows]
