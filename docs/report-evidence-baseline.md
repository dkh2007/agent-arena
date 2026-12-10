# 判分与证据关联基线（2026-12-10）

> 用途：给「报告精确证据链」这一轮改动做验收基准。改前改后必须逐行对比，
> 判分结论（state / ratio / disqualified）**一行都不许变**，只允许 evidence 里多出调用编号。

## 1. 判分快照（不许变）

`PYTHONPATH=src` 下用 `diagnosis_report.build_report(task, raw)` 对 `fixtures/raw-*.json` 生成：

| fixture | ratio | disqualified | R1 | R5 | R2 | R3 | R4 |
|---|---|---|---|---|---|---|---|
| raw-empty.json | 0.0 | True | fail | pass | blocked | fail | unscored |
| raw-fake-retry.json | 0.25 | False | pass | pass | fail | fail | pass |
| raw-no-file.json | 0.0 | True | fail | pass | blocked | pass | pass |
| raw-no-trace.json | 0.0 | False | pass | unscored | pass | unscored | unscored |
| raw-perfect.json | 1.0 | False | pass | pass | pass | pass | pass |

任何一条 state 或 ratio 变化，都说明判分逻辑被顺手改了，应退回。

## 2. 证据关联覆盖率（当前 = 0，是这轮要改的对象）

```bash
PYTHONPATH=src python scripts/link_coverage.py
```

当前输出：

```
合计：断言 25 条，能关联到具体调用 0 条（覆盖率 0%）
      未通过 11 条，其中能关联 0 条
```

逐条：R1 5/0、R2 5/0、R3 5/0、R4 5/0、R5 5/0（出现次数 / 有关联次数）。

## 3. 根因（已核到具体位置）

- `src/arena/evidence_map.py` **只认证据里显式写出的 `call_index` / `call_indices`，绝不按工具名、顺序或相似参数推断**（模块 docstring 与 `_explicit_call_indices` 都写死了这条）。
  它还会把没关联上的断言列进 `unlinked_assertion_ids` —— 所以报告现在显示「没有可确认的调用关联」是**如实呈现**，不是 bug。
- 真正的缺口在上游：`src/arena/assertion_evaluator.py` 组装的 `evidence` 只有 `observed` / `expected`（外加 `extra.classification_source`），**没有写调用编号**。
  实测：`ae.evaluate_assertion(R3_spec, trace)` 返回的 `evidence` 键为 `['observed', 'expected']`。

## 4. 这轮的验收标准（给改动方）

1. `scripts/link_coverage.py` 覆盖率 ≥ 80%；**未通过的断言必须 100% 有关联**（那才是学生要看的「我错在哪一步」）。
2. 第 1 节判分快照逐行不变。
3. `evidence_map.py` 一行不改（它是唯一正确的投影层，改了就会开始猜）。
4. 新字段写进 `docs/diagnosis-report.schema.json` 与 `diagnosis-report-schema.md`，旧报告仍可渲染。
5. `pytest`（注意 `PYTEST_DEBUG_TEMPROOT` 设新空目录）、`cd web && npm run build`、`python src/arena/review_packet.py --check`、`python scripts/push_gate.py --range <base>..HEAD` 四项全绿。
