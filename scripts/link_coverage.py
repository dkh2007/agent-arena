"""量「断言 → 具体调用」的关联覆盖率（报告证据链的可信度指标）。

为什么要有：报告里说「这次失败是因为第 2 步调错了」，前提是这条断言真的能指到
那一次调用。指不到就只能写「没有可确认的调用关联」——诚实，但对学生和评委都没用。
本脚本用生产同一条路径（build_report → evidence_map.from_report）统计覆盖率，
既是改前基线，也是改后验收判据。

口径：
- 样本 = fixtures/raw-*.json（标准提交形状：空提交 / 假重试 / 缺文件 / 缺轨迹 / 满分）。
- 「有关联」= 该断言的 call_indices 非空（evidence_map 只认证据里显式写出的编号，不猜）。
- 另单列「未通过的断言里有多少能关联」——这才是学生要看的"为什么错"。

用法：
    PYTHONPATH=src python scripts/link_coverage.py
    PYTHONPATH=src python scripts/link_coverage.py --min 0.8   # 覆盖率低于门槛则退出 1
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from arena import diagnosis_report as dr  # noqa: E402
from arena import evidence_map  # noqa: E402

TASK = ROOT / "tasks" / "dbg-001-order-report.yaml"
FIXTURES = sorted((ROOT / "fixtures").glob("raw-*.json"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min", type=float, default=None,
                    help="最低覆盖率（0~1）；低于则退出 1，用于 CI/PR 验收")
    args = ap.parse_args(argv)

    task = dr.load_task(TASK)
    rows = []
    by_id: dict[str, list[int]] = {}

    for path in FIXTURES:
        raw = json.loads(path.read_text(encoding="utf-8"))
        report = dr.build_report(task, raw)
        m = evidence_map.from_report(report)

        for a in m["assertions"]:
            hit = 1 if a["call_indices"] else 0
            by_id.setdefault(a["id"], [0, 0])
            by_id[a["id"]][0] += 1
            by_id[a["id"]][1] += hit

        issues = [a for a in m["assertions"] if a["state"] != "pass"]
        rows.append((
            path.name,
            len(m["assertions"]),
            sum(1 for a in m["assertions"] if a["call_indices"]),
            len(issues),
            sum(1 for a in issues if a["call_indices"]),
        ))

    print(f"{'fixture':24} {'断言':>4} {'有关联':>6} {'未通过':>6} {'未通过有关联':>12}")
    for name, total, linked, issues, issue_linked in rows:
        print(f"{name:24} {total:>4} {linked:>6} {issues:>6} {issue_linked:>12}")

    total = sum(r[1] for r in rows)
    linked = sum(r[2] for r in rows)
    issues = sum(r[3] for r in rows)
    issue_linked = sum(r[4] for r in rows)
    coverage = linked / total if total else 0.0

    print()
    print(f"合计：断言 {total} 条，能关联到具体调用 {linked} 条（覆盖率 {coverage:.0%}）")
    print(f"      未通过 {issues} 条，其中能关联 {issue_linked} 条")
    print()
    print("按断言：出现次数 / 有关联次数")
    for aid, (n, hit) in sorted(by_id.items()):
        print(f"  {aid:26} {n:>3} / {hit}")

    if args.min is not None and coverage < args.min:
        print(f"\nFAIL：覆盖率 {coverage:.0%} < 门槛 {args.min:.0%}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
