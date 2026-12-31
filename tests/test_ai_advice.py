"""首页「AI 学习建议」（ai_advice）的约束测试。**全程不联网、不花钱**。

锁四条边界：
  ① 上下文只走白名单：报告里的 expected / rubric / trace / test_inputs 不许进模型输入；
  ② 输出不合规一律 AdviceError（不降级成假建议）；
  ③ 缓存只对同一份上下文生效，过期/不同上下文必须重新调用；
  ④ HTTP 层：未配置 503、登录门禁仍在、成功返回结构化建议、重复请求走缓存。
"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from arena import ai_advice  # noqa: E402
from arena import auth  # noqa: E402
from arena import store  # noqa: E402
from arena import submission_api as api  # noqa: E402

GOOD = {"headline": "把回拉复核补上", "summary": "最近一次 fix-006 得分 80%，漏了写结论前的回拉复核。",
        "steps": ["重做 fix-006，先调 check_export_status 再写报告", "今天先完成 2 条到期复习"]}


class FakeCompletion:
    def __init__(self, text: str, *, model: str = "fake-model", truncated: bool = False):
        self.text = text
        self.model = model
        self.truncated = truncated
        self.finish_reason = "length" if truncated else "stop"


class FakeClient:
    def __init__(self, text: str | None = None, *, truncated: bool = False):
        self.config = SimpleNamespace(model="fake-model")
        self.calls: list[dict] = []
        self._text = json.dumps(GOOD, ensure_ascii=False) if text is None else text
        self._truncated = truncated

    def complete(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        return FakeCompletion(self._text, truncated=self._truncated)


def _dashboard():
    return {
        "learner": {"user_id": "u-1"},
        "latest_submission": {"submission_id": "sub-1", "task_id": "fix-006", "score_ratio": 0.8},
        "current_task": {"task_id": "fix-006", "title": "导出复核"},
        "history": [
            {"submission_id": "sub-1", "task_id": "fix-006", "title": "导出复核",
             "created_at": "2026-12-19T10:00:00Z", "score_ratio": 0.8},
        ],
        "skill_states": [{"skill_id": "multi_step_planning", "name": "多步任务分解", "p_raw": 0.62,
                          "updated_at": "2026-12-19T10:00:00Z"}],
        "review": {"today": [{"review_id": "r1", "task_id": "fix-006", "task_title": "导出复核",
                              "skill": "多步任务分解", "kind_label": "重做上次出错的那一页",
                              "overdue_text": "今天到期"}]},
        "recent_sessions": [{"token": "t1", "task_id": "fix-006", "submitted": True}],
        "ai_advice": {"enabled": True, "model": "fake-model"},
    }


def _report():
    return {
        "submission": {"submission_id": "sub-1", "task_id": "fix-006"},
        "score": {"ratio": 0.8, "weighted_sum": 4, "total_weight": 5},
        "verification": {"label": "已核验（平台账本）"},
        "assertions": [
            {"id": "R1", "title": "产物字段齐全", "state": "pass", "error_patterns": []},
            {"id": "R6", "title": "写结论前先回拉复核", "state": "fail",
             "error_patterns": ["skipped_confirm"], "evidence": {"expected": "SECRET-EXPECTED-VALUE"}},
        ],
        "skill_gaps": [{"skill_id": "multi_step_planning", "failed_assertions": ["R6"]}],
        "display_labels": {"skills": {"multi_step_planning": "多步任务分解"},
                           "patterns": {"skipped_confirm": "漏做回拉复核"}},
        # 白名单里绝不该出现的字段
        "rubric_credit_append": [{"assertion": "R6", "expected": "SECRET-EXPECTED-VALUE"}],
        "trace": {"calls": [{"secret": "RAW-TRACE-SECRET"}]},
    }


# ── 上下文白名单 ─────────────────────────────────────────────────────────────


def test_build_context_is_whitelisted_and_compact():
    ctx = ai_advice.build_context(dashboard=_dashboard(), report=_report(),
                                  latest_task_title="导出复核", now="2026-12-30T00:00:00Z")
    blob = json.dumps(ctx, ensure_ascii=False)
    for forbidden in ("SECRET-EXPECTED-VALUE", "RAW-TRACE-SECRET", "rubric_credit_append", "test_inputs"):
        assert forbidden not in blob
    latest = ctx["latest_submission"]
    assert latest["task_title"] == "导出复核"
    assert latest["score_percent"] == 80
    assert latest["counts"] == {"passed": 1, "failed": 1, "blocked": 0, "unscored": 0}
    assert latest["failed_assertions"] == ["写结论前先回拉复核"]
    assert latest["patterns"] == ["漏做回拉复核"]
    assert latest["skill_gaps"] == ["多步任务分解"]
    assert ctx["skills"][0]["mastery_percent"] == 62
    assert ctx["review_today"][0]["title"] == "导出复核"


def test_build_context_handles_no_submission():
    dash = _dashboard()
    dash["latest_submission"] = None
    dash["review"] = None
    dash["history"] = []
    ctx = ai_advice.build_context(dashboard=dash, report=None)
    assert ctx["latest_submission"] is None
    assert ctx["review_today"] == []
    assert ctx["recent_submissions"] == []


# ── 输出解析 ────────────────────────────────────────────────────────────────


def test_parse_advice_accepts_json_and_fenced_json():
    a = ai_advice.parse_advice(json.dumps(GOOD, ensure_ascii=False), model="m", generated_at="t")
    assert a.headline == GOOD["headline"] and a.steps == tuple(GOOD["steps"])
    fenced = "```json\n" + json.dumps(GOOD, ensure_ascii=False) + "\n```"
    assert ai_advice.parse_advice(fenced).summary == GOOD["summary"]


def test_parse_advice_rejects_bad_shapes():
    with pytest_raises(ai_advice.AdviceError):
        ai_advice.parse_advice("not json")
    with pytest_raises(ai_advice.AdviceError):
        ai_advice.parse_advice({"headline": "x", "summary": "y", "steps": []})
    with pytest_raises(ai_advice.AdviceError):
        ai_advice.parse_advice({"headline": "", "summary": "y", "steps": ["a"]})
    with pytest_raises(ai_advice.AdviceError):
        ai_advice.parse_advice({"headline": "x" * 41, "summary": "y", "steps": ["a"]})
    with pytest_raises(ai_advice.AdviceError):
        ai_advice.parse_advice({"headline": "x", "summary": "y", "steps": ["a"] * 5})


def pytest_raises(exc):  # 局部小工具：避免为 4 行引入 pytest 的 with 语句样板
    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, kind, value, tb):
            if kind is None:
                raise AssertionError(f"应当抛出 {exc.__name__}")
            return issubclass(kind, exc)

    return _Ctx()


# ── 模型调用 ────────────────────────────────────────────────────────────────


def test_advise_calls_model_with_json_mode_and_parses():
    client = FakeClient()
    ctx = ai_advice.build_context(dashboard=_dashboard(), report=_report(), latest_task_title="导出复核")
    a = ai_advice.advise(ctx, client=client, now="2026-12-30T00:00:00Z")
    assert a.headline == GOOD["headline"] and a.model == "fake-model"
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["response_format_json"] is True
    assert call["messages"][0]["role"] == "system"
    assert "不要给标准答案" in call["messages"][0]["content"]
    assert "SECRET-EXPECTED-VALUE" not in call["messages"][1]["content"]


def test_advise_rejects_truncated_and_bad_json():
    ctx = ai_advice.build_context(dashboard=_dashboard(), report=_report())
    with pytest_raises(ai_advice.AdviceError):
        ai_advice.advise(ctx, client=FakeClient(truncated=True))
    with pytest_raises(ai_advice.AdviceError):
        ai_advice.advise(ctx, client=FakeClient("我觉得你应该多练练"))


def test_advice_cache_ttl_and_eviction():
    now = [100.0]
    cache = ai_advice.AdviceCache(ttl_s=10, max_items=2, clock=lambda: now[0])
    a1 = ai_advice.parse_advice(GOOD)
    cache.put("k1", a1)
    assert cache.get("k1") is a1
    now[0] += 11
    assert cache.get("k1") is None
    cache.put("k2", a1)
    cache.put("k3", a1)
    cache.put("k4", a1)          # 满了淘汰最旧
    assert cache.get("k2") is None and cache.get("k4") is a1


def test_availability_respects_env(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key-123456")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("LLM_MODEL", "deepseek-chat")
    monkeypatch.delenv("ARENA_AI_ADVICE", raising=False)
    assert ai_advice.availability() == {"enabled": True, "model": "deepseek-chat"}
    monkeypatch.setenv("ARENA_AI_ADVICE", "0")
    assert ai_advice.availability() == {"enabled": False, "model": None}


# ── HTTP 层 ─────────────────────────────────────────────────────────────────


def _server(tmp_path):
    db = tmp_path / "advice.db"
    srv = api.make_server(db, port=0, quiet=True, admin_token="k-test")
    host, port = srv.server_address[:2]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, db, host, port


def _req(host, port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection(host, port, timeout=20)
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    conn.close()
    return resp.status, (json.loads(raw) if raw else None)


def _new_session(host, port, db):
    status, created = _req(host, port, "POST", "/sessions", {"task_id": "dbg-001-order-report"},
                           {"X-Admin-Token": "k-test"})
    assert status == 201, created
    token = created["session"]["token"]
    conn = store.connect(db)
    try:
        user_id = conn.execute("SELECT user_id FROM sessions WHERE token = ?", (token,)).fetchone()[0]
        store.ensure_user(conn, str(user_id))
        cookie = "arena_login=" + auth.issue_login(conn, str(user_id))
    finally:
        conn.close()
    return token, cookie


def test_http_ai_advice_disabled_and_enabled(tmp_path, monkeypatch):
    srv, db, host, port = _server(tmp_path)
    try:
        token, cookie = _new_session(host, port, db)
        monkeypatch.setattr(ai_advice, "is_configured", lambda: False)
        monkeypatch.setattr(ai_advice, "availability", lambda: {"enabled": False, "model": None})

        status, dash = _req(host, port, "GET", f"/s/{token}/dashboard", headers={"Cookie": cookie})
        assert status == 200 and dash["ai_advice"]["enabled"] is False
        status, body = _req(host, port, "POST", f"/s/{token}/ai-advice", {}, {"Cookie": cookie})
        assert status == 503 and body["error"]["code"] == "ai_unavailable"

        # 没登录 cookie → 仍然 401（新端点不绕过登录门禁）
        status, body = _req(host, port, "POST", f"/s/{token}/ai-advice", {})
        assert status == 401 and body["error"]["code"] == "login_required"

        fake = FakeClient()
        monkeypatch.setattr(ai_advice, "is_configured", lambda: True)
        monkeypatch.setattr(ai_advice, "availability", lambda: {"enabled": True, "model": "fake-model"})
        monkeypatch.setattr(ai_advice, "load_client", lambda: fake)

        status, dash = _req(host, port, "GET", f"/s/{token}/dashboard", headers={"Cookie": cookie})
        assert status == 200 and dash["ai_advice"] == {"enabled": True, "model": "fake-model"}

        status, body = _req(host, port, "POST", f"/s/{token}/ai-advice", {}, {"Cookie": cookie})
        assert status == 200 and body["reused"] is False
        assert body["advice"]["headline"] == GOOD["headline"]
        assert body["advice"]["steps"] == GOOD["steps"]
        assert len(fake.calls) == 1

        # 同一份上下文再点一次：走缓存，不再花钱
        status, body = _req(host, port, "POST", f"/s/{token}/ai-advice", {}, {"Cookie": cookie})
        assert status == 200 and body["reused"] is True and len(fake.calls) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_ai_advice_model_errors_are_friendly(tmp_path, monkeypatch):
    srv, db, host, port = _server(tmp_path)
    try:
        token, cookie = _new_session(host, port, db)
        monkeypatch.setattr(ai_advice, "is_configured", lambda: True)
        monkeypatch.setattr(ai_advice, "availability", lambda: {"enabled": True, "model": "fake-model"})

        def boom():
            raise ai_advice.LLMError("upstream timeout")

        monkeypatch.setattr(ai_advice, "load_client", boom)
        status, body = _req(host, port, "POST", f"/s/{token}/ai-advice", {}, {"Cookie": cookie})
        assert status == 503 and body["error"]["code"] == "ai_unavailable"
        assert "timeout" not in body["error"]["message"]

        monkeypatch.setattr(ai_advice, "load_client", lambda: FakeClient("不是 JSON"))
        status, body = _req(host, port, "POST", f"/s/{token}/ai-advice", {}, {"Cookie": cookie})
        assert status == 502 and body["error"]["code"] == "ai_bad_response"
    finally:
        srv.shutdown()
        srv.server_close()


# ── 候选题目与推荐（AI 只能从真实题库里挑）──────────────────────────────────


def _catalog():
    return {
        "sections": [
            {"skill_id": "multi_step_planning", "skill": "多步任务分解", "tasks": [
                {"task_id": "fix-006", "title": "导出复核", "family_label": "定位向",
                 "difficulty": 2, "state": "tried", "ratio": 0.8, "passed": False},
                {"task_id": "fix-002", "title": "定位二档", "family_label": "定位向",
                 "difficulty": 1, "state": "new", "ratio": None, "passed": False},
                {"task_id": "fix-001", "title": "定位一档", "family_label": "定位向",
                 "difficulty": 1, "state": "new", "ratio": None, "passed": False},
            ]},
            {"skill_id": "tool_param_validation", "skill": "工具参数校验", "tasks": [
                {"task_id": "param-001", "title": "参数一档", "family_label": "参数向",
                 "difficulty": 1, "state": "passed", "ratio": 1.0, "passed": True},
                {"task_id": "param-002", "title": "参数二档", "family_label": "参数向",
                 "difficulty": 2, "state": "new", "ratio": None, "passed": False},
            ]},
        ]
    }


def test_build_candidates_prioritizes_gaps_and_skips_passed_and_current():
    dash = _dashboard()
    dash["review"] = {"today": [{"review_id": "r1", "task_id": "param-002", "task_title": "参数二档",
                                 "skill": "工具参数校验", "kind_label": "重做", "overdue_text": "今天到期"}]}
    cands = ai_advice.build_candidates(catalog=_catalog(), report=_report(), dashboard=dash,
                                       next_task_id="fix-002")
    ids = [c["task_id"] for c in cands]
    assert "param-001" not in ids and "fix-006" not in ids   # 已通过 / 当前题不入池
    assert ids[0] == "fix-001" or ids[0] == "fix-002"         # 薄弱技能（多步任务分解）优先
    assert {"fix-001", "fix-002", "param-002"} <= set(ids)
    first = cands[0]
    assert "多步任务分解" in first["why"] and first["skill"] == "多步任务分解"
    rev = next(c for c in cands if c["task_id"] == "param-002")
    assert rev["why"].startswith("今天到期")
    nxt = next(c for c in cands if c["task_id"] == "fix-002")
    assert "同族下一档" in nxt["why"] or "补短板" in nxt["why"]


def test_build_candidates_reference_report_gives_no_gap_boost():
    rep = _report()
    rep["verification"] = {"label": "仅作参考", "level": "reference", "enters_mastery": False}
    cands = ai_advice.build_candidates(catalog=_catalog(), report=rep, dashboard=_dashboard())
    why_by_id = {c["task_id"]: c["why"] for c in cands}
    assert not any("补短板" in w for w in why_by_id.values())


def test_build_candidates_skill_cap_and_empty_catalog():
    cat = {"sections": [{"skill_id": "multi_step_planning", "skill": "多步任务分解", "tasks": [
        {"task_id": f"t-{i}", "title": f"题{i}", "difficulty": 1, "state": "new", "passed": False}
        for i in range(10)]}]}
    cands = ai_advice.build_candidates(catalog=cat, report=None, dashboard=_dashboard())
    assert len(cands) == 4                       # 同一技能最多 4 道
    assert ai_advice.build_candidates(catalog=None, report=None, dashboard=_dashboard()) == []


def _pool():
    return [{"task_id": "fix-002", "title": "定位二档", "skill": "多步任务分解", "status": "没做过",
             "difficulty": 1, "why": "补短板"}]


def test_parse_advice_drops_hallucinated_task_ids_and_fills_from_pool():
    payload = dict(GOOD)
    payload["recommendations"] = [
        {"task_id": "fix-002", "reason": "先补多步任务分解"},
        {"task_id": "made-up-999", "reason": "这道题不存在"},
        {"task_id": "fix-002", "reason": "重复推荐"},
        {"task_id": "fix-002", "reason": 123},
        {"task_id": "fix-002", "reason": "   "},
    ]
    a = ai_advice.parse_advice(payload, candidates=_pool())
    assert [r.task_id for r in a.recommendations] == ["fix-002"]
    rec = a.recommendations[0]
    assert rec.title == "定位二档" and rec.skill == "多步任务分解"      # 标题/技能取自候选池
    assert rec.reason == "先补多步任务分解" and rec.status == "没做过"


def test_parse_advice_caps_recommendations_and_requires_list():
    pool = [{"task_id": f"t{i}", "title": f"题{i}", "skill": "S", "status": "没做过",
             "difficulty": 1} for i in range(5)]
    payload = dict(GOOD)
    payload["recommendations"] = [{"task_id": f"t{i}", "reason": "练一下"} for i in range(5)]
    a = ai_advice.parse_advice(payload, candidates=pool)
    assert len(a.recommendations) == ai_advice.MAX_RECOMMENDATIONS == 3
    assert [r.task_id for r in a.recommendations] == ["t0", "t1", "t2"]
    bad = dict(GOOD, recommendations="fix-002")
    with pytest_raises(ai_advice.AdviceError):
        ai_advice.parse_advice(bad, candidates=pool)
    # 没有候选池时，模型给的推荐一律丢掉（不展示无法验证的 task_id）
    assert ai_advice.parse_advice(payload).recommendations == ()


def test_advise_validates_recommendations_against_context_candidates():
    payload = dict(GOOD)
    payload["recommendations"] = [{"task_id": "fix-002", "reason": "先补多步任务分解"}]
    client = FakeClient(json.dumps(payload, ensure_ascii=False))
    ctx = ai_advice.build_context(dashboard=_dashboard(), report=_report(),
                                  latest_task_title="导出复核", candidates=_pool())
    a = ai_advice.advise(ctx, client=client, now="2026-12-30T00:00:00Z")
    sent = json.loads(client.calls[0]["messages"][1]["content"].split("（JSON）：\n", 1)[1])
    assert sent["candidate_tasks"][0]["task_id"] == "fix-002"
    assert a.recommendations[0].title == "定位二档"
    assert a.to_dict()["recommendations"][0]["task_id"] == "fix-002"


def test_http_ai_advice_returns_ai_picked_task_from_real_catalog(tmp_path, monkeypatch):
    class PickClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.n = 0

        def complete(self, messages, **kwargs):
            self.n += 1
            data = json.loads(messages[1]["content"].split("（JSON）：\n", 1)[1])
            first = data["candidate_tasks"][0]["task_id"]
            reply = dict(GOOD, recommendations=[
                {"task_id": "not-a-real-task", "reason": "编的"},
                {"task_id": first, "reason": "对应你最近的薄弱项"},
            ])
            self.calls.append({"messages": messages, **kwargs})
            return FakeCompletion(json.dumps(reply, ensure_ascii=False))

    srv, db, host, port = _server(tmp_path)
    try:
        token, cookie = _new_session(host, port, db)
        fake = PickClient()
        monkeypatch.setattr(ai_advice, "is_configured", lambda: True)
        monkeypatch.setattr(ai_advice, "availability", lambda: {"enabled": True, "model": "fake-model"})
        monkeypatch.setattr(ai_advice, "load_client", lambda: fake)
        status, body = _req(host, port, "POST", f"/s/{token}/ai-advice", {}, {"Cookie": cookie})
        assert status == 200, body
        recs = body["advice"]["recommendations"]
        assert len(recs) == 1 and recs[0]["task_id"] != "not-a-real-task"
        assert recs[0]["title"] and recs[0]["reason"] == "对应你最近的薄弱项"
        assert recs[0]["task_id"] != "dbg-001-order-report"    # 当前题不入候选
    finally:
        srv.shutdown()
        srv.server_close()
