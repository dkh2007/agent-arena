"""入门体验「真 AI 助手」（intro_ai）的约束测试。**全程不联网、不花钱**。

锁五条边界：
  ① 模型瞎猜城市（用户没说过）时，服务端拒绝执行工具，逼它先反问；
  ② 支持的 武汉/杭州 由服务端确定性查表，不支持的给出可解释错误；
  ③ 输出不合规/截断/工具死循环一律 IntroAIError，不把半截内容回给前端；
  ④ 历史长度、单条长度、按用户次数上限都有硬边界；
  ⑤ HTTP 层：未配置 503、要登录、请求体严格校验、成功返回 reply + tool_calls。
"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from arena import auth  # noqa: E402
from arena import intro_ai  # noqa: E402
from arena import store  # noqa: E402
from arena import submission_api as api  # noqa: E402


class FakeCompletion:
    def __init__(self, text: str, *, model: str = "fake-model", truncated: bool = False):
        self.text = text
        self.model = model
        self.truncated = truncated
        self.finish_reason = "length" if truncated else "stop"


class FakeClient:
    def __init__(self, replies: list[str | dict], *, truncated: bool = False):
        self.config = SimpleNamespace(model="fake-model")
        self.replies = [json.dumps(r, ensure_ascii=False) if isinstance(r, dict) else r for r in replies]
        self.calls: list[dict] = []
        self.truncated = truncated

    def complete(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        text = self.replies.pop(0) if self.replies else '{"action":"reply","text":"默认回复"}'
        return FakeCompletion(text, truncated=self.truncated)


def tool(city: str) -> dict:
    return {"action": "tool", "tool": "get_weather", "args": {"city": city}}


def reply(text: str) -> dict:
    return {"action": "reply", "text": text}


# ── 校验与工具 ───────────────────────────────────────────────────────────────


def test_history_and_message_validation():
    assert intro_ai.validate_history(None) == []
    assert intro_ai.validate_history([{"role": "user", "content": "你好"}]) == [
        {"role": "user", "content": "你好"}]
    with pytest.raises(intro_ai.IntroAIBadInput):
        intro_ai.validate_history([{"role": "system", "content": "x"}])
    with pytest.raises(intro_ai.IntroAIBadInput):
        intro_ai.validate_history([{"role": "user", "content": "x"}] * 13)
    with pytest.raises(intro_ai.IntroAIBadInput):
        intro_ai.validate_history([{"role": "user", "content": "x", "extra": 1}])
    with pytest.raises(intro_ai.IntroAIBadInput):
        intro_ai.validate_message("")
    with pytest.raises(intro_ai.IntroAIBadInput):
        intro_ai.validate_message("字" * 301)


def test_run_tool_is_deterministic():
    assert intro_ai.run_tool("武汉") == {"ok": True, "city": "武汉", "weather": "晴", "rain": 5}
    assert intro_ai.run_tool(" 杭州 ")["rain"] == 80
    bad = intro_ai.run_tool("北京")
    assert bad["ok"] is False and bad["error"] == "unsupported_city" and "武汉" in bad["message"]
    assert intro_ai.run_tool("")["error"] == "missing_city"


def test_parse_action_accepts_reply_and_tool_and_rejects_bad():
    assert intro_ai.parse_action('```json\n{"action":"reply","text":"你在哪座城市？"}\n```') == {
        "action": "reply", "text": "你在哪座城市？"}
    assert intro_ai.parse_action(tool("杭州"))["args"] == {"city": "杭州"}
    for bad in ("not json", '{"action":"other"}', '{"action":"reply"}', '{"action":"tool","tool":"x","args":{"city":"武汉"}}',
                '{"action":"tool","tool":"get_weather","args":{}}'):
        with pytest.raises(intro_ai.IntroAIError):
            intro_ai.parse_action(bad)


# ── 对话主流程 ───────────────────────────────────────────────────────────────


def test_chat_asks_for_city_first():
    client = FakeClient([reply("你在哪座城市？")])
    out = intro_ai.chat([], "今天适合去室外打球吗？", client=client)
    assert out["reply"] == "你在哪座城市？" and out["tool_calls"] == []
    assert len(client.calls) == 1
    assert client.calls[0]["response_format_json"] is True


def test_chat_runs_tool_then_answers():
    client = FakeClient([tool("杭州"), reply("杭州今天阵雨，降雨概率 80%，建议改去室内球馆。")])
    out = intro_ai.chat([{"role": "user", "content": "今天适合去室外打球吗？"}], "我在杭州", client=client)
    assert out["reply"].startswith("杭州今天阵雨")
    assert out["tool_calls"] == [{"name": "get_weather", "args": {"city": "杭州"},
                                  "result": {"ok": True, "city": "杭州", "weather": "阵雨", "rain": 80}}]
    assert len(client.calls) == 2
    second_messages = client.calls[1]["messages"]
    assert any("工具返回" in m["content"] and "80" in m["content"] for m in second_messages)


def test_chat_refuses_guessed_city_and_loops_back_to_ask():
    client = FakeClient([tool("武汉"), reply("你在哪座城市？")])
    out = intro_ai.chat([], "今天适合去室外打球吗？", client=client)
    assert out["reply"] == "你在哪座城市？"
    assert out["tool_calls"] == []  # 被守卫拦下的调用不展示成已执行
    assert len(client.calls) == 2
    second_messages = client.calls[1]["messages"]
    assert any("city_not_provided_by_user" in m["content"] for m in second_messages)


def test_chat_reports_unsupported_city_to_model():
    client = FakeClient([tool("北京"), reply("这个体验版只支持武汉和杭州，你在哪座城市？")])
    out = intro_ai.chat([], "我在北京，今天适合去室外打球吗？", client=client)
    assert out["tool_calls"][0]["result"]["error"] == "unsupported_city"
    assert out["tool_calls"][0]["result"]["ok"] is False
    assert "只支持" in out["reply"]


def test_chat_rejects_truncated_and_tool_loop():
    with pytest.raises(intro_ai.IntroAIError):
        intro_ai.chat([], "你好", client=FakeClient([reply("x")], truncated=True))
    with pytest.raises(intro_ai.IntroAIError):
        intro_ai.chat([], "我在杭州", client=FakeClient([tool("杭州"), tool("杭州"), tool("杭州")]))
    with pytest.raises(intro_ai.IntroAIError):
        intro_ai.chat([], "你好", client=FakeClient(["不是 JSON"]))


def test_chat_retries_once_on_empty_body_glitch():
    class GlitchClient(FakeClient):
        def __init__(self):
            super().__init__([reply("你在哪座城市？")])
            self.n = 0

        def complete(self, messages, **kwargs):
            self.n += 1
            if self.n == 1:
                from arena.llm_client import LLMError
                raise LLMError("正文为空（finish_reason=stop，completion_tokens=2）")
            return super().complete(messages, **kwargs)

    glitch = GlitchClient()
    assert intro_ai.chat([], "今天适合去室外打球吗？", client=glitch)["reply"] == "你在哪座城市？"
    assert glitch.n == 2


def test_budget_sliding_window():
    now = [0.0]
    budget = intro_ai.IntroBudget(limit=2, window_s=10, clock=lambda: now[0])
    assert budget.take("u1") and budget.take("u1")
    assert budget.take("u1") is False
    assert budget.take("u2") is True          # 按 key 分开计
    now[0] += 11
    assert budget.take("u1") is True


# ── HTTP 层 ─────────────────────────────────────────────────────────────────


def _server(tmp_path):
    db = tmp_path / "intro.db"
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


def test_http_intro_chat_flow(tmp_path, monkeypatch):
    srv, db, host, port = _server(tmp_path)
    try:
        token, cookie = _new_session(host, port, db)
        path = f"/s/{token}/intro-chat"

        # 未配置 → 503；未登录 → 401
        monkeypatch.setattr(intro_ai, "is_configured", lambda: False)
        status, body = _req(host, port, "POST", path, {"history": [], "message": "你好"}, {"Cookie": cookie})
        assert status == 503 and body["error"]["code"] == "ai_unavailable"
        monkeypatch.setattr(intro_ai, "is_configured", lambda: True)
        status, body = _req(host, port, "POST", path, {"history": [], "message": "你好"})
        assert status == 401 and body["error"]["code"] == "login_required"

        # 请求体严格校验
        status, body = _req(host, port, "POST", path, {"message": "你好"}, {"Cookie": cookie})
        assert status == 400 and body["error"]["code"] == "bad_request"
        status, body = _req(host, port, "POST", path, {"history": [], "message": ""}, {"Cookie": cookie})
        assert status == 400

        fake = FakeClient([tool("杭州"), reply("杭州今天阵雨，降雨概率 80%，建议改去室内球馆。")])
        monkeypatch.setattr(intro_ai, "load_client", lambda: fake)
        status, body = _req(host, port, "POST", path,
                            {"history": [], "message": "我在杭州，今天适合去室外打球吗？"},
                            {"Cookie": cookie})
        assert status == 200
        assert body["reply"].startswith("杭州今天阵雨")
        assert body["tool_calls"][0]["result"]["rain"] == 80

        # 超过按用户限流 → 429
        srv.ctx["intro_budget"] = intro_ai.IntroBudget(limit=0)
        status, body = _req(host, port, "POST", path, {"history": [], "message": "你好"}, {"Cookie": cookie})
        assert status == 429 and body["error"]["code"] == "ai_rate_limited"
    finally:
        srv.shutdown()
        srv.server_close()
