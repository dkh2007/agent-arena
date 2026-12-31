"""首页「AI 学习建议」：用大模型把学习者当前的报告/掌握度/复习队列说成一段人话。

## 定位（先把边界写死）

- **只读、不改分数**：输入是报告与首页数据的白名单投影；输出只是首页上的一段建议卡片。
  不写报告、不写 `submissions`、不碰 `assertions`/`ratio`/`error_patterns`/掌握度/复习排期。
- **输入走白名单**：不把 `expected`、`rubric_*`、`trace` 原文、`test_inputs` 或任何标准答案
  交给模型；只给“哪几项没过、哪个技能薄弱、今天该复习哪几项、最近得分”。
- **失败不影响任何主流程**：建议是加分项。模型不可用/超时/输出不合规时，HTTP 层回
  503/502 + 一句人话，做题、交卷、复习照常。
- **默认关闭**：需要 `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` 三项齐全（环境变量或仓库根
  `.env`）；`ARENA_AI_ADVICE=0` 可强制关闭。没配就不显示入口，避免线上空按钮。

## 复用

传输与重试、截断判定、密钥打码全部走 `llm_client.py`，本模块只管：
拼上下文 → 拼提示词 → 解析并校验模型输出 → 短时缓存（同一份上下文 10 分钟内不重复花钱）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

try:  # 作为包被 import
    from .llm_client import LLMClient, LLMConfig, LLMError
except ImportError:  # 作为独立脚本运行
    from llm_client import LLMClient, LLMConfig, LLMError  # type: ignore[no-redef]

# `deepseek-flash` 会先花 reasoning_tokens 再输出正文；给足预算（上限不是花销）。
ADVICE_MAX_TOKENS = 2048
ADVICE_TEMPERATURE = 0.4
CACHE_TTL_S = 600.0
CACHE_MAX_ITEMS = 256

HEADLINE_MAX = 40
SUMMARY_MAX = 400
STEP_MAX = 120
MAX_STEPS = 4
MAX_CANDIDATES = 8
MAX_RECOMMENDATIONS = 3
REASON_MAX = 60

ADVICE_SYSTEM_PROMPT = """你是 Agent Arena 的学习教练。根据下面 JSON 里的学习者数据（最近一次提交、技能掌握度、今日复习项、最近练习、候选题目），写一段简短的中文学习反馈：**总结他的不足，并从候选题目里挑 1–3 道推荐给他**。

硬性规则：
1. 只使用 JSON 里出现的事实（题目名、技能名、百分比、通过/未通过项、复习项、候选题目）。没有的数据不要编，也不要提“系统没有提供”之类的话。
2. 不要给标准答案，不要替学习者做题，不要编造分数、题目或技能名称。
3. 直接、具体、像老师跟学生说话；不要空话套话，不要提“模型/AI/提示词”。
4. 结构固定为 JSON：{"headline": "一句话小标题", "summary": "2–3 句总结", "steps": ["下一步建议 1", "下一步建议 2"], "recommendations": [{"task_id": "候选里的 task_id", "reason": "为什么现在练这道"}]}。
5. headline 不超过 28 个字；summary 不超过 200 个字：**先说最该补的 1–2 个不足**（对应数据里的未通过项、技能缺口、掌握度偏低的技能），再说整体判断。
6. steps 给 2–3 条，每条不超过 40 个字，要能直接行动（例如“重做 fix-006，写出每次调用的参数再交卷”）。
7. recommendations 从 candidate_tasks 里挑 1–3 道：task_id 必须原样照抄候选里的 task_id，不许改写、不许自造；优先挑对应你指出不足的题；reason 是一句不超过 40 个字的人话，说明“为什么现在练这道、能补哪个不足”。候选为空就给空数组。
8. 如果几乎没有数据（没交过卷、没有复习项），就建议从候选里选一道入门题先做一遍，并说明做完能拿到什么反馈。
9. 只输出这一个 JSON 对象，不要 markdown 代码块，不要额外解释。"""


class AdviceError(RuntimeError):
    """模型输出不合规（不是接口坏）。HTTP 层据此回 502，不降级成假建议。"""


class AdviceUnavailable(RuntimeError):
    """未配置模型。HTTP 层回 503，前端入口正常情况下不显示。"""


@dataclass(frozen=True)
class Recommendation:
    """AI 从真实候选池里挑出来的一道题。task_id 必须在候选池内，标题/技能都取自候选池而非模型。"""

    task_id: str
    title: str
    reason: str
    skill: str = ""
    status: str = ""
    difficulty: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "reason": self.reason,
            "skill": self.skill,
            "status": self.status,
            "difficulty": self.difficulty,
        }


@dataclass(frozen=True)
class Advice:
    headline: str
    summary: str
    steps: tuple[str, ...]
    model: str = ""
    generated_at: str = ""
    recommendations: tuple[Recommendation, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "headline": self.headline,
            "summary": self.summary,
            "steps": list(self.steps),
            "recommendations": [r.to_dict() for r in self.recommendations],
            "model": self.model,
            "generated_at": self.generated_at,
        }


# ---------------------------------------------------------------------------
# 配置与可用性
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _switch_off() -> bool:
    value = os.environ.get("ARENA_AI_ADVICE", "").strip().lower()
    return value in {"0", "false", "off", "no"}


def config_or_none() -> LLMConfig | None:
    """配齐三项才返回配置；少项、开关关闭或值不合法都按「未启用」处理。"""
    if _switch_off():
        return None
    try:
        return LLMConfig.from_env()
    except LLMError:
        return None


def availability() -> dict[str, Any]:
    """给首页数据带一个轻量可用性标记；不暴露密钥。"""
    cfg = config_or_none()
    return {"enabled": cfg is not None, "model": cfg.model if cfg is not None else None}


def is_configured() -> bool:
    return config_or_none() is not None


def load_client() -> LLMClient:
    cfg = config_or_none()
    if cfg is None:
        raise AdviceUnavailable("AI 学习建议未配置（需要 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL）")
    return LLMClient(cfg)


# ---------------------------------------------------------------------------
# 上下文（白名单）
# ---------------------------------------------------------------------------


def _pct(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(round(float(value) * 100))


def build_context(
    *,
    dashboard: Mapping[str, Any],
    report: Mapping[str, Any] | None = None,
    latest_task_title: str = "",
    now: str | None = None,
    candidates: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """把首页数据 + 最近一份报告压成白名单上下文。

    只挑明确列出的字段，绝不把整个 report/dashboard 原样塞进去——报告里有 evidence、
    display_labels、trace 摘要等一堆东西，整份传等于把「哪些能给模型」的边界交给字段
    演化去决定。
    """
    review = dashboard.get("review") or {}
    review_today = []
    for item in (review.get("today") or [])[:5]:
        if not isinstance(item, Mapping):
            continue
        review_today.append({
            "title": item.get("task_title") or item.get("skill") or "复习项",
            "skill": item.get("skill") or "",
            "kind": item.get("kind_label") or "",
            "overdue": item.get("overdue_text") or "",
        })

    history = [h for h in (dashboard.get("history") or []) if isinstance(h, Mapping)]
    recent = [
        {"title": h.get("title") or h.get("task_id") or "题目",
         "score_percent": _pct(h.get("score_ratio"))}
        for h in reversed(history[-5:])
    ]

    skills = []
    for s in (dashboard.get("skill_states") or [])[:8]:
        if not isinstance(s, Mapping):
            continue
        skills.append({"name": s.get("name") or s.get("skill_id") or "技能",
                       "mastery_percent": _pct(s.get("p_raw"))})

    ctx: dict[str, Any] = {
        "as_of": now or _now_iso(),
        "current_task": (dashboard.get("current_task") or {}).get("title"),
        "skills": skills,
        "review_today": review_today,
        "recent_submissions": recent,
        "latest_submission": None,
        "candidate_tasks": [dict(c) for c in (candidates or ()) if isinstance(c, Mapping)],
    }

    latest = dashboard.get("latest_submission")
    if isinstance(latest, Mapping) and report is not None:
        assertions = [a for a in (report.get("assertions") or []) if isinstance(a, Mapping)]
        counts = {"passed": 0, "failed": 0, "blocked": 0, "unscored": 0}
        failed_titles: list[str] = []
        pattern_ids: list[str] = []
        for a in assertions:
            state = a.get("state")
            if state == "pass":
                counts["passed"] += 1
            elif state == "fail":
                counts["failed"] += 1
                failed_titles.append(str(a.get("title") or a.get("id") or "未命名断言"))
                for pid in (a.get("error_patterns") or []):
                    if isinstance(pid, str) and pid not in pattern_ids:
                        pattern_ids.append(pid)
            elif state == "blocked":
                counts["blocked"] += 1
            elif state == "unscored":
                counts["unscored"] += 1

        labels = report.get("display_labels") or {}
        skill_labels = labels.get("skills") or {}
        pattern_labels = labels.get("patterns") or {}
        gaps = []
        for g in (report.get("skill_gaps") or [])[:4]:
            if isinstance(g, Mapping) and g.get("skill_id"):
                sid = str(g["skill_id"])
                gaps.append(skill_labels.get(sid, sid))

        verification = report.get("verification") or {}
        ctx["latest_submission"] = {
            "task_title": latest_task_title or latest.get("task_id") or "最近一次提交",
            "score_percent": _pct(latest.get("score_ratio")),
            "verification_label": verification.get("label"),
            "counts": counts,
            "failed_assertions": failed_titles[:6],
            "patterns": [pattern_labels.get(pid, pid) for pid in pattern_ids][:4],
            "skill_gaps": gaps,
        }
    return ctx


# ---------------------------------------------------------------------------
# 候选题目（模型只能从这里面挑）
# ---------------------------------------------------------------------------

_STATUS_LABELS = {"open": "手上有未交卷", "tried": "做过未过", "new": "没做过"}


def _report_attributable(report: Mapping[str, Any]) -> bool:
    """与前端「专项练习」同一条口径：参考/作废/不计掌握度的报告不作能力归因。"""
    score = report.get("score") if isinstance(report.get("score"), Mapping) else {}
    verification = report.get("verification") if isinstance(report.get("verification"), Mapping) else {}
    attribution = (report.get("report_attribution")
                   if isinstance(report.get("report_attribution"), Mapping) else {})
    return not (score.get("voided") or score.get("disqualified")
                or verification.get("level") == "reference"
                or verification.get("enters_mastery") is False
                or attribution.get("counts_toward_mastery") is False)


def build_candidates(
    *,
    catalog: Mapping[str, Any] | None,
    report: Mapping[str, Any] | None = None,
    dashboard: Mapping[str, Any] | None = None,
    next_task_id: str | None = None,
) -> list[dict[str, Any]]:
    """从真实题库里收敛出最多 8 道候选题目：模型只能从中挑，推荐不出不存在的题。

    优先级：最近一份可归因报告点名的薄弱技能 > 今天到期复习 > 同族下一档 >
    掌握度偏低的技能 > 还没做过的题。已通过的题不进候选；同一技能最多 4 道，
    保证候选跨技能。只输出公开展示字段（不含题面/答案/断言）。
    """
    if not isinstance(catalog, Mapping):
        return []
    sections = [sec for sec in (catalog.get("sections") or []) if isinstance(sec, Mapping)]
    dash = dashboard if isinstance(dashboard, Mapping) else {}
    current_task = dash.get("current_task")
    current_id = str(current_task.get("task_id")) if isinstance(current_task, Mapping) and current_task.get("task_id") else ""
    review = dash.get("review") if isinstance(dash.get("review"), Mapping) else {}
    review_ids = {str(item["task_id"]) for item in (review.get("today") or [])
                  if isinstance(item, Mapping) and item.get("task_id")}
    mastery: dict[str, int | None] = {}
    for s in (dash.get("skill_states") or []):
        if isinstance(s, Mapping) and s.get("skill_id"):
            mastery[str(s["skill_id"])] = _pct(s.get("p_raw"))
    gap_ids: set[str] = set()
    if isinstance(report, Mapping) and _report_attributable(report):
        for g in (report.get("skill_gaps") or [])[:3]:
            if isinstance(g, Mapping) and g.get("skill_id"):
                gap_ids.add(str(g["skill_id"]))

    rows: list[tuple[int, int, str, dict[str, Any], str]] = []
    for section in sections:
        skill_id = str(section.get("skill_id") or "")
        skill_name = str(section.get("skill") or skill_id or "技能")
        for task in (section.get("tasks") or []):
            if not isinstance(task, Mapping):
                continue
            task_id = str(task.get("task_id") or "")
            if not task_id or task.get("passed") or task.get("state") == "passed":
                continue
            if current_id and task_id == current_id:
                continue  # 正在做/刚交的这一道，首页「今天」卡已经在提示，不占候选位
            state = str(task.get("state") or "new")
            raw_diff = task.get("difficulty")
            diff = raw_diff if isinstance(raw_diff, int) else 9
            priority = 0
            why = ""
            if skill_id in gap_ids:
                priority = 100 + (3 if state == "tried" else 0)
                why = f"补短板：对应你最近未通过的技能「{skill_name}」"
            if task_id in review_ids and priority < 95:
                priority = 95
                why = "今天到期复习，重做上次出错的那一页"
            if next_task_id and task_id == str(next_task_id) and priority < 90:
                priority = 90
                why = "同族下一档，接着上一题往上走"
            low = mastery.get(skill_id)
            if priority == 0 and low is not None and low < 70:
                priority = 70
                why = f"掌握度偏低的技能「{skill_name}」（{low}%）"
            if priority == 0 and state == "new":
                priority = 50 - diff
                why = "还没做过的新题，可以先从这一档试起"
            if priority == 0:
                priority = 40
                why = "做过但还没满分，可以再练一遍"
            row = {
                "task_id": task_id,
                "title": str(task.get("title") or task_id),
                "skill": skill_name,
                "family_label": str(task.get("family_label") or ""),
                "difficulty": diff if diff != 9 else None,
                "status": _STATUS_LABELS.get(state, "没做过"),
                "score_percent": _pct(task.get("ratio")),
                "why": why,
            }
            rows.append((priority, diff, task_id, row, skill_id))

    rows.sort(key=lambda item: (-item[0], item[1], item[2]))
    picked: list[dict[str, Any]] = []
    per_skill: dict[str, int] = {}
    for _, _, _, row, skill_id in rows:
        if per_skill.get(skill_id, 0) >= 4:
            continue
        per_skill[skill_id] = per_skill.get(skill_id, 0) + 1
        picked.append(row)
        if len(picked) >= MAX_CANDIDATES:
            break
    return picked


# ---------------------------------------------------------------------------
# 提示词、调用与解析
# ---------------------------------------------------------------------------


def build_messages(context: Mapping[str, Any]) -> list[dict[str, str]]:
    user = "以下是要参考的学习者数据（JSON）：\n" + json.dumps(context, ensure_ascii=False, indent=2)
    return [{"role": "system", "content": ADVICE_SYSTEM_PROMPT}, {"role": "user", "content": user}]


def _strip_fence(text: str) -> str:
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, flags=re.S)
    return m.group(1).strip() if m else text


def _clean_text(value: Any, field: str, *, max_len: int) -> str:
    if not isinstance(value, str):
        raise AdviceError(f"{field} 必须是字符串")
    text = re.sub(r"\s+", " ", value).strip()
    if not text:
        raise AdviceError(f"{field} 不能为空")
    if len(text) > max_len:
        raise AdviceError(f"{field} 超过 {max_len} 字（实际 {len(text)}）")
    return text


def parse_advice(payload: str | Mapping[str, Any], *, model: str = "",
                 generated_at: str = "",
                 candidates: Sequence[Mapping[str, Any]] | None = None) -> Advice:
    if isinstance(payload, str):
        text = _strip_fence(payload.strip())
        try:
            data = json.loads(text)
        except Exception as exc:  # noqa: BLE001 —— 任何解析失败都是 AdviceError
            raise AdviceError("模型返回的不是合法 JSON") from exc
    elif isinstance(payload, Mapping):
        data = payload
    else:
        raise AdviceError("模型返回类型不支持")
    if not isinstance(data, Mapping):
        raise AdviceError("模型返回的 JSON 必须是对象")
    headline = _clean_text(data.get("headline"), "headline", max_len=HEADLINE_MAX)
    summary = _clean_text(data.get("summary"), "summary", max_len=SUMMARY_MAX)
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= MAX_STEPS):
        raise AdviceError(f"steps 必须是 1–{MAX_STEPS} 条的数组")
    steps = tuple(_clean_text(s, f"steps[{i}]", max_len=STEP_MAX) for i, s in enumerate(raw_steps))

    # 推荐题目：task_id 必须落在候选池里；模型编的/不在池里的直接丢掉（不报错，
    # 因为整张建议卡不需要因为一条越界推荐而作废）；标题与技能取自候选池而非模型。
    by_id = {str(c["task_id"]): c for c in (candidates or ())
             if isinstance(c, Mapping) and c.get("task_id")}
    raw_recs = data.get("recommendations")
    if raw_recs is None:
        raw_recs = []
    if not isinstance(raw_recs, list):
        raise AdviceError("recommendations 必须是数组")
    recs: list[Recommendation] = []
    seen: set[str] = set()
    for item in raw_recs:
        if not isinstance(item, Mapping):
            continue
        tid = item.get("task_id")
        if not isinstance(tid, str) or tid.strip() not in by_id:
            continue
        tid = tid.strip()
        if tid in seen:
            continue
        reason = item.get("reason")
        if not isinstance(reason, str):
            continue
        reason = re.sub(r"\s+", " ", reason).strip()
        if not reason:
            continue
        cand = by_id[tid]
        seen.add(tid)
        cand_diff = cand.get("difficulty")
        recs.append(Recommendation(
            task_id=tid,
            title=str(cand.get("title") or tid),
            reason=reason[:REASON_MAX],
            skill=str(cand.get("skill") or ""),
            status=str(cand.get("status") or ""),
            difficulty=cand_diff if isinstance(cand_diff, int) else None,
        ))
        if len(recs) >= MAX_RECOMMENDATIONS:
            break
    return Advice(headline=headline, summary=summary, steps=steps, model=model,
                  generated_at=generated_at or _now_iso(), recommendations=tuple(recs))


def advise(context: Mapping[str, Any], *, client: Any, now: str | None = None) -> Advice:
    """调一次模型并解析。任何 LLMError / AdviceError 都原样上抛，由调用方决定怎么提示。"""
    messages = build_messages(context)
    completion = client.complete(
        messages,
        max_tokens=ADVICE_MAX_TOKENS,
        temperature=ADVICE_TEMPERATURE,
        response_format_json=True,
    )
    if getattr(completion, "truncated", False):
        raise AdviceError("模型输出被截断（finish_reason=length）")
    model = getattr(completion, "model", "") or getattr(getattr(client, "config", None), "model", "") or ""
    return parse_advice(completion.text, model=model, generated_at=now or _now_iso(),
                        candidates=context.get("candidate_tasks") or ())


# ---------------------------------------------------------------------------
# 短时缓存（同一份上下文不重复花钱）
# ---------------------------------------------------------------------------


def cache_key(context: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(context, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


class AdviceCache:
    """进程内短时缓存：TTL 默认 10 分钟，满了淘汰最旧一条（够用，不引依赖）。"""

    def __init__(self, *, ttl_s: float = CACHE_TTL_S, max_items: int = CACHE_MAX_ITEMS,
                 clock=time.monotonic) -> None:
        self.ttl_s = ttl_s
        self.max_items = max_items
        self._clock = clock
        self._lock = threading.Lock()
        self._data: dict[str, tuple[float, Advice]] = {}

    def get(self, key: str) -> Advice | None:
        with self._lock:
            row = self._data.get(key)
            if row is None:
                return None
            stamp, advice = row
            if self._clock() - stamp > self.ttl_s:
                self._data.pop(key, None)
                return None
            return advice

    def put(self, key: str, advice: Advice) -> None:
        with self._lock:
            if key not in self._data and len(self._data) >= self.max_items:
                oldest = min(self._data, key=lambda k: self._data[k][0])
                self._data.pop(oldest, None)
            self._data[key] = (self._clock(), advice)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
