"""命令行入口：跑对照实验，输出文本报告并导出 HTML 仪表盘数据。

用法：
    python3 -m metricsvc.run_experiment                # 文本报告
    python3 -m metricsvc.run_experiment --html out/    # 额外生成 HTML + JSON
"""

from __future__ import annotations

import argparse
import json
import os

from metricsvc.sim.experiment import run_experiment
from metricsvc.sim.truth import default_episodes


def _report_to_dict(rep) -> dict:
    return {
        "target": rep.name,
        "rate": {
            "complete_windows": rep.rate_stats.n_complete,
            "blind_windows": rep.rate_stats.n_blind,
            "mae": round(rep.rate_stats.mae, 4),
            "rmse": round(rep.rate_stats.rmse, 4),
        },
        "alerts": {
            "true_spike_windows": rep.alert_stats.true_windows,
            "fired": rep.alert_stats.fired,
            "true_positive": rep.alert_stats.true_positive,
            "false_positive": rep.alert_stats.false_positive,
            "false_negative": rep.alert_stats.false_negative,
            "revoked": rep.alert_stats.revoked,
            "blind_spot_notices": rep.alert_stats.blind_spot_notices,
            "false_alert_details": rep.alert_stats.false_alert_details,
            "missed_alert_details": rep.alert_stats.missed_alert_details,
        },
        "reconciliation": {
            "true_total": round(rep.reconciliation.true_total, 2),
            "observed_in_windows": round(rep.reconciliation.observed_in_windows, 2),
            "unplaced": round(rep.reconciliation.unplaced, 2),
            "permanently_lost_at_restarts": round(rep.reconciliation.permanently_lost, 2),
            "tail_unobserved": round(rep.reconciliation.tail_unobserved, 2),
            "accounted_fraction": round(rep.reconciliation.accounted_fraction, 6),
        },
        "publications": rep.publications,
        "revisions": rep.revisions,
    }


def text_report(result: dict) -> str:
    lines: list[str] = []
    lines.append("=" * 78)
    lines.append("本地指标接收与回补服务 · 三管线对照实验")
    lines.append("=" * 78)
    for name, label in (("aligned", "等齐再聚合"),
                        ("provisional", "先临时值再修正"),
                        ("naive", "朴素基线（错误处理对照）")):
        lines.append("")
        lines.append(f"### {name} — {label}")
        for rep in result["reports"][name]:
            a, r, rec = rep.alert_stats, rep.rate_stats, rep.reconciliation
            lines.append(f"  [{rep.name}]")
            lines.append(f"    速率: 完整窗口={r.n_complete} 盲区窗口={r.n_blind} "
                         f"MAE={r.mae:.3f} RMSE={r.rmse:.3f}")
            lines.append(f"    告警: 真实突增窗={a.true_windows} 触发={a.fired} "
                         f"TP={a.true_positive} FP(误报)={a.false_positive} "
                         f"FN(漏报)={a.false_negative}")
            if a.false_alert_details:
                lines.append("    误报明细:")
                lines.extend(f"      - {d}" for d in a.false_alert_details)
            if a.missed_alert_details:
                lines.append("    漏报明细:")
                lines.extend(f"      - {d}" for d in a.missed_alert_details)
            lines.append(
                f"    对账: 真实总量={rec.true_total:.0f} | 已定位={rec.observed_in_windows:.0f} "
                f"unplaced={rec.unplaced:.0f} 重启丢失={rec.permanently_lost:.0f} "
                f"流尾未观测={rec.tail_unobserved:.0f} | 闭合率={rec.accounted_fraction:.4f}")
    lines.append("")
    lines.append("### 告警生命周期事件计数")
    for name, counts in result["event_counts"].items():
        lines.append(f"  {name}: {counts}")
    lines.append("")
    lines.append("### Side output 审计（未静默丢弃的异常样本/配对）")
    for name, items in result["side_outputs"].items():
        from collections import Counter
        c = Counter(i.kind for i in items)
        lines.append(f"  {name}: {dict(c)}")
    return "\n".join(lines)


def export_data(result: dict) -> dict:
    """导出仪表盘所需的完整结构化数据。"""
    data = {
        "width": result["width"],
        "thresholds": result["thresholds"],
        "reports": {name: [_report_to_dict(r) for r in reps]
                    for name, reps in result["reports"].items()},
        "event_counts": result["event_counts"],
        "side_outputs": {
            name: [vars(i) for i in items]
            for name, items in result["side_outputs"].items()
        },
        "series": _build_window_series(result),
        "alert_events": {
            name: {t: [vars(e) for e in evs]
                   for t, evs in by_target.items()}
            for name, by_target in result["alert_events"].items()
        },
    }
    return data


def _build_window_series(result: dict) -> dict:
    """每个 target 每个窗口：真值速率 + 三管线发布值/状态/覆盖率。"""
    out: dict = {}
    for target, truth in result["truths"].items():
        width = result["width"]
        true_rates = dict(truth.true_window_rates(width))
        row = {"true": [{"start": s, "rate": r} for s, r in sorted(true_rates.items())]}
        for name in ("aligned", "provisional", "naive"):
            pipe = result["pipelines"].get((name, target))
            pubs = pipe.publications if pipe else []
            if name == "naive":
                row[name] = [
                    {"start": p.start, "rate": p.rate, "coverage": width,
                     "complete": True, "status": "final", "revision": 0}
                    for p in pubs
                ]
            else:
                # 只取每个窗口的最后一次发布（含 provisional/final/revised）。
                latest: dict = {}
                for p in pubs:
                    latest[p.start] = p
                row[name] = [
                    {"start": p.start,
                     "rate": p.rate if p.rate is not None else None,
                     "lower_bound": round(p.lower_bound_rate, 4),
                     "coverage": round(p.coverage, 2),
                     "complete": p.complete, "status": p.status,
                     "revision": p.revision}
                    for p in sorted(latest.values(), key=lambda x: x.start)
                ]
        out[target] = row
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--html", metavar="DIR", help="生成 HTML 仪表盘与 JSON 数据的目录")
    args = ap.parse_args()

    result = run_experiment(default_episodes())
    print(text_report(result))

    if args.html:
        os.makedirs(args.html, exist_ok=True)
        data = export_data(result)
        json_path = os.path.join(args.html, "experiment_data.json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        html_path = os.path.join(args.html, "dashboard.html")
        from metricsvc.dashboard import render_dashboard
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(render_dashboard(data))
        print(f"\n已导出: {json_path}\n已导出: {html_path}")


if __name__ == "__main__":
    main()
