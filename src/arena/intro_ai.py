"""入门体验「真 AI 助手」：小步工具调用的对话沙盒（不计分、不写库）。

## 它是什么

首页「入门体验（不计分）」原来的四步剧本是固定台词。本模块给同一个入口加一个**真实
大模型对话**模式：用户问「今天适合去室外打球吗？」，模型应**先反问城市**，再调用
`get_weather(city)` 工具，最后按工具返回的降雨概率给建议。目的是让新人一眼看懂
「助手要先问清参数、再查工具、再作答」。

## 边界（先写死，防后面走样）

- **不写库、不计分**：不创建会话、不写 trace、不影响掌握度/复习/报告。
- **工具是服务端确定性执行**：`get_weather` 只支持 武汉、杭州 两座城市，数据在
  `FORECAST` 里写死；模型不能自己编天气。
- **防「瞎猜城市」**：即使模型第一轮就想调 `get_weather(武汉)`，只要用户的话里没提过
  这座城市，服务端就拒绝执行并把 `city_not_provided_by_user` 喂回模型，逼它先反问。
- **输出只认 JSON**：`{"action":"reply","text":"…"}` 或
  `{"action":"tool","tool":"get_weather","args":{"city":"武汉"}}`；不合规一律
  `IntroAIError`（HTTP 502），不把残缺内容塞给前端。
- **花销有边界**：历史最多 6 轮、单条 ≤ 300 字、每次最多 2 次工具往返；另有按用户的
  每小时次数上限（`IntroBudget`，默认 20 次请求）。配置沿用 `LLM_*`，与首页
  「AI 学习建议」共用同一个开关（`ARENA_AI_ADVICE=0` 一起关）。
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Iterable, Mapping

try:  # 作为包被 import
    from . import ai_advice
    from .llm_client import LLMError
except ImportError:  # 作为独立脚本运行
    import ai_advice  # type: ignore[no-redef]
    from llm_client import LLMError  # type: ignore[no-redef]

FORECAST: dict[str, dict[str, Any]] = {
    "武汉": {"weather": "晴", "rain": 5},
    "杭州": {"weather": "阵雨", "rain": 80},
}
TOOL_NAME = "get_weather"
MAX_HISTORY = 12          # user/assistant 各算一条 ⇒ 最多 6 轮历史
MAX_MESSAGE_CHARS = 300
MAX_REPLY_CHARS = 300
MAX_TOOL_ROUNDS = 2       # 一次请求里最多执行 2 次工具调用，之后必须给回复
INTRO_MAX_TOKENS = 1024
INTRO_TEMPERATURE = 0.2

INTRO_SYSTEM_PROMPT = """你是 Agent Arena 入门体验里的天气助手，正在和一位第一次来的学习者对话。

你可以调用一个工具：get_weather(city)，只能查询 武汉、杭州 今天的天气和降雨概率。

必须遵守：
1. 用户问「今天适合去室外打球吗」之类的问题但没说城市时，先反问他在哪座城市，绝不能猜或默认某个城市。
2. 用户说出城市后，必须调用 get_weather，不能凭记忆回答天气。
3. 如果用户说的城市不是 武汉 或 杭州，就告诉他这个体验版只支持这两座城市，请他说「武汉」或「杭州」。
4. 工具返回后，按降雨概率给建议：大于 50% 建议改去室内球馆，否则可以安排室外活动；顺便说出天气和降雨概率。
5. 回复简短口语化，每次不超过 60 个汉字；不要提「JSON」「工具调用」这些内部词。

你每一轮只能输出一个 JSON 对象，二选一：
- 反问或直接回答：{"action":"reply","text":"要对用户说的话"}
- 调用工具：{"action":"tool","tool":"get_weather","args":{"city":"武汉"}}
只输出 JSON，不要 markdown 代码块，不要额外解释。"""


class IntroAIError(RuntimeError):
    """模型输出不合规，或工具往返后仍没给回复。HTTP 层回 502。"""


class IntroUnavailable(RuntimeError):
    """未配置模型。HTTP 层回 503。"""


class IntroAIBadInput(ValueError):
    """请求体/历史不合法。HTTP 层回 400。"""


class IntroBudgetExceeded(RuntimeError):
    """按用户的次数超限。HTTP 层回 429。"""


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def is_configured() -> bool:
    return ai_advice.is_configured()


def load_client() -> Any:
    if not is_configured():
        raise IntroUnavailable("AI 助手尚未启用")
    try:
        return ai_advice.load_client()
    except ai_advice.AdviceUnavailable as exc:  # pragma: no cover - 竞态下才会走到
        raise IntroUnavailable(str(exc)) from exc


# ---------------------------------------------------------------------------
# 校验、工具与动作解析
# ---------------------------------------------------------------------------


def validate_history(history: Any) -> list[dict[str, str]]:
    if history is None:
        return []
    if not isinstance(history, list):
        raise IntroAIBadInput("history 必须是数组")
    if len(history) > MAX_HISTORY:
        raise IntroAIBadInput("对话太长了，请点「重新聊」开一轮新的")
    out: list[dict[str, str]] = []
    for i, item in enumerate(history):
        if not isinstance(item, Mapping) or set(item) != {"role", "content"}:
            raise IntroAIBadInput(f"history[{i}] 只能有 role 和 content 两个字段")
        role, content = item.get("role"), item.get("content")
        if role not in ("user", "assistant"):
            raise IntroAIBadInput(f"history[{i}].role 只能是 user 或 assistant")
        if not isinstance(content, str) or not content.strip():
            raise IntroAIBadInput(f"history[{i}].content 必须是非空字符串")
        if len(content) > MAX_MESSAGE_CHARS * 2:
            raise IntroAIBadInput(f"history[{i}].content 过长")
        out.append({"role": str(role), "content": content.strip()})
    return out


def validate_message(message: Any) -> str:
    if not isinstance(message, str) or not message.strip():
        raise IntroAIBadInput("message 必须是非空字符串")
    text = message.strip()
    if len(text) > MAX_MESSAGE_CHARS:
        raise IntroAIBadInput(f"一次最多说 {MAX_MESSAGE_CHARS} 个字")
    return text


def run_tool(city: Any) -> dict[str, Any]:
    """确定性执行 get_weather。不认识的字段/城市都返回可解释的错误，不抛异常。"""
    if not isinstance(city, str) or not city.strip():
        return {"ok": False, "error": "missing_city", "message": "缺少城市参数"}
    name = city.strip()
    if name not in FORECAST:
        return {"ok": False, "error": "unsupported_city",
                "message": f"这个体验版只支持 武汉 和 杭州，暂不支持 {name}",
                "supported": sorted(FORECAST)}
    data = FORECAST[name]
    return {"ok": True, "city": name, "weather": data["weather"], "rain": data["rain"]}


def _strip_fence(text: str) -> str:
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, flags=re.S)
    return m.group(1).strip() if m else text


def parse_action(payload: str | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(payload, str):
        try:
            data = json.loads(_strip_fence(payload.strip()))
        except Exception as exc:  # noqa: BLE001
            raise IntroAIError("模型返回的不是合法 JSON") from exc
    elif isinstance(payload, Mapping):
        data = payload
    else:
        raise IntroAIError("模型返回类型不支持")
    if not isinstance(data, Mapping):
        raise IntroAIError("模型返回的 JSON 必须是对象")
    action = data.get("action")
    if action == "reply":
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise IntroAIError("reply 缺少 text")
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) > MAX_REPLY_CHARS:
            raise IntroAIError(f"reply 过长（{len(text)} 字）")
        return {"action": "reply", "text": text}
    if action == "tool":
        tool = data.get("tool")
        if tool != TOOL_NAME:
            raise IntroAIError(f"不认识的工具 {tool!r}")
        args = data.get("args")
        if not isinstance(args, Mapping) or not isinstance(args.get("city"), str) or not args["city"].strip():
            raise IntroAIError("tool.args.city 必须是非空字符串")
        city = args["city"].strip()
        if len(city) > 20:
            raise IntroAIError("tool.args.city 过长")
        return {"action": "tool", "tool": TOOL_NAME, "args": {"city": city}}
    raise IntroAIError("action 只能是 reply 或 tool")


def _user_said_city(user_texts: Iterable[str], city: str) -> bool:
    return any(city in text for text in user_texts)


# ---------------------------------------------------------------------------
# 对话主流程
# ---------------------------------------------------------------------------


def _complete(client: Any, messages: list[dict[str, str]], *, json_mode: bool = True) -> Any:
    """发一次模型调用；DeepSeek 偶发「200 但正文为空」时原样重试一次。

    `llm_client` 把正文为空判成不可重试（那边是双评一致性场景，重试会掩盖问题）。
    入门体验是单轮对话，偶发空正文重试一次对用户更友好；两次都空就照常上抛。

    **拿到工具结果后的最后一次回复不走 JSON mode**：实测 deepseek-flash 在
    「工具返回：…」之后若仍强制 `response_format=json_object`，会把正文吐成一串空格
    （reasoning 正常、content 全空白，finish_reason=stop）；关掉 JSON mode 就正常说人话。
    """
    for attempt in range(2):
        try:
            return client.complete(
                messages,
                max_tokens=INTRO_MAX_TOKENS,
                temperature=INTRO_TEMPERATURE,
                response_format_json=json_mode,
            )
        except LLMError as exc:
            if "正文为空" not in str(exc) or attempt == 1:
                raise
    raise IntroAIError("模型没有返回内容")  # pragma: no cover - 循环内必然 return/raise


def _reply_from_text(text: str) -> str:
    """把最后一步的模型输出变成给用户看的回复。

    允许两种：JSON `{"action":"reply","text":"…"}`（模型照提示词输出）或直接一段人话
    （关掉 JSON mode 后常见）。如果是工具调用 JSON，说明它还没完，按不合规处理。
    """
    raw = (text or "").strip()
    if not raw:
        raise IntroAIError("模型没有返回内容")
    try:
        data = json.loads(_strip_fence(raw))
    except Exception:  # noqa: BLE001 —— 不是 JSON 就当人话
        data = None
    if isinstance(data, Mapping):
        if data.get("action") == "tool":
            raise IntroAIError("模型还在调用工具，没有给出回答")
        if data.get("action") == "reply" and isinstance(data.get("text"), str) and data["text"].strip():
            raw = data["text"].strip()
        elif "action" in data and data.get("action") != "reply":
            raise IntroAIError("回复的 action 不是 reply")
    raw = re.sub(r"\s+", " ", raw).strip()
    if not raw:
        raise IntroAIError("模型没有返回内容")
    if len(raw) > MAX_REPLY_CHARS:
        raise IntroAIError(f"reply 过长（{len(raw)} 字）")
    return raw


def chat(history: Any, message: Any, *, client: Any) -> dict[str, Any]:
    """跑一次入门体验对话：返回 `{reply, tool_calls, model}`。

    `history` 只含本轮之前的 user/assistant 纯文本；`message` 是本轮用户输入。
    工具往返全在服务端完成，前端只看最终回复与已执行的工具记录。
    """
    clean_history = validate_history(history)
    text = validate_message(message)
    messages: list[dict[str, str]] = [{"role": "system", "content": INTRO_SYSTEM_PROMPT}]
    messages.extend(clean_history)
    messages.append({"role": "user", "content": text})
    user_texts = [m["content"] for m in clean_history if m["role"] == "user"] + [text]

    tool_calls: list[dict[str, Any]] = []
    executed = 0
    model = ""
    for _ in range(MAX_TOOL_ROUNDS + 2):  # 允许若干次工具往返，最后必须给 reply
        completion = _complete(client, messages)
        if getattr(completion, "truncated", False):
            raise IntroAIError("模型输出被截断")
        model = getattr(completion, "model", "") or model
        action = parse_action(completion.text)
        if action["action"] == "reply":
            return {"reply": action["text"], "tool_calls": tool_calls, "model": model}
        executed += 1
        if executed > MAX_TOOL_ROUNDS:
            raise IntroAIError("模型连续调用工具，没有给出回答")
        city = action["args"]["city"]
        # 防「瞎猜城市」：用户没提过这座城市，就不执行，把错误喂回去让它先反问。
        if not _user_said_city(user_texts, city):
            result: dict[str, Any] = {
                "ok": False,
                "error": "city_not_provided_by_user",
                "message": "用户还没说过这座城市，请先问用户在哪座城市；不要猜。",
            }
            messages.append({"role": "assistant", "content": json.dumps(action, ensure_ascii=False)})
            messages.append({"role": "user", "content": "工具返回：" + json.dumps(result, ensure_ascii=False)})
            continue
        result = run_tool(city)
        tool_calls.append({"name": TOOL_NAME, "args": {"city": city}, "result": result})
        messages.append({"role": "assistant", "content": json.dumps(action, ensure_ascii=False)})
        messages.append({"role": "user", "content": "工具返回：" + json.dumps(result, ensure_ascii=False)})
        # 拿到工具结果后：这一步只用自然语言作答（不走 JSON mode，避开空正文问题）。
        final = _complete(client, messages, json_mode=False)
        if getattr(final, "truncated", False):
            raise IntroAIError("模型输出被截断")
        model = getattr(final, "model", "") or model
        return {"reply": _reply_from_text(final.text), "tool_calls": tool_calls, "model": model}
    raise IntroAIError("模型没有给出回答")


# ---------------------------------------------------------------------------
# 按用户的频率上限
# ---------------------------------------------------------------------------


class IntroBudget:
    """滑动窗口限流：每个 key（用户）在 window_s 内最多 limit 次请求。"""

    def __init__(self, *, limit: int = 20, window_s: float = 3600.0,
                 clock=time.monotonic) -> None:
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def take(self, key: str) -> bool:
        now = self._clock()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < self.window_s]
            if len(hits) >= self.limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            return True
