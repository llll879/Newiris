"""Клиент Octava API (OpenAI-совместимый /chat/completions).

Возвращает данные в том же виде, что и gemini.py, поэтому остальной код бота
не знает, какой провайдер работает.
"""
import base64
import json
import logging

from aiohttp import ClientSession, ClientTimeout

import config
import selfedit

log = logging.getLogger("octava")


class OctavaError(Exception):
    pass


def _model() -> str:
    return selfedit.setting("model") or config.OCTAVA_MODEL


def _headers() -> dict:
    return {"Authorization": f"Bearer {config.OCTAVA_API_KEY}", "Content-Type": "application/json"}


async def _post(body: dict, timeout: int) -> dict:
    if not (config.OCTAVA_API_KEY and config.OCTAVA_BASE_URL):
        raise OctavaError("no_key")
    if not body.get("model"):
        raise OctavaError("no_model")
    url = f"{config.OCTAVA_BASE_URL}/chat/completions"
    async with ClientSession(timeout=ClientTimeout(total=timeout)) as session:
        async with session.post(url, json=body, headers=_headers()) as resp:
            data = await resp.json(content_type=None)
            if resp.status == 429:
                raise OctavaError("rate")
            if resp.status != 200:
                log.warning("Octava %s: %s", resp.status, str(data)[:300])
                raise OctavaError(f"http_{resp.status}")
    return data


def _text_of(msg: dict) -> str:
    c = msg.get("content")
    if isinstance(c, list):
        c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
    return (c or "").strip()


async def ask_ex(system: str, history: list[tuple[str, str]], user_text: str,
                 temperature: float | None = None, max_tokens: int | None = None, *,
                 media: list[tuple[str, bytes]] | None = None) -> str | None:
    """Обычный запрос. Поиск в интернете и открытие ссылок у Octava не используются."""
    if temperature is None:
        t = selfedit.setting("temperature")
        temperature = 0.95 if t is None else t
    if max_tokens is None:
        max_tokens = selfedit.setting("max_tokens") or 700
    msgs = [{"role": "system", "content": system}]
    for r, t in history:
        msgs.append({"role": "assistant" if r == "model" else "user", "content": t})
    images = [(m, raw) for m, raw in (media or []) if m.startswith("image/")]
    if images:
        content = [{"type": "text", "text": user_text}]
        for mime, raw in images:
            content.append({"type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"}})
    else:
        content = user_text
    msgs.append({"role": "user", "content": content})
    body = {"model": _model(), "messages": msgs, "temperature": temperature, "max_tokens": max_tokens}
    data = await _post(body, 90)
    choices = data.get("choices") or []
    if not choices:
        return None
    return _text_of(choices[0].get("message") or {}) or None


def _gemini_tools_to_openai(tools: list[dict] | None) -> list[dict]:
    out = []
    for group in tools or []:
        for fd in group.get("functionDeclarations", []):
            params = fd.get("parameters") or {"type": "object", "properties": {}}
            out.append({"type": "function", "function": {
                "name": fd["name"], "description": fd.get("description", ""), "parameters": params}})
    return out


def _contents_to_messages(system: str, contents: list[dict]) -> list[dict]:
    """Формат Gemini (parts: text / functionCall / functionResponse) -> формат OpenAI."""
    msgs = [{"role": "system", "content": system}]
    n = 0
    pending: list[str] = []  # id вызовов, ждущих ответов
    for c in contents:
        parts = c.get("parts") or []
        role = c.get("role")
        calls = [p["functionCall"] for p in parts if "functionCall" in p]
        resps = [p["functionResponse"] for p in parts if "functionResponse" in p]
        if calls:
            tcs = []
            pending = []
            for fc in calls:
                n += 1
                cid = f"call_{n}"
                pending.append(cid)
                tcs.append({"id": cid, "type": "function", "function": {
                    "name": fc.get("name", ""), "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False)}})
            text = "".join(p.get("text", "") for p in parts if "text" in p) or None
            msgs.append({"role": "assistant", "content": text, "tool_calls": tcs})
        elif resps:
            for i, fr in enumerate(resps):
                cid = pending[i] if i < len(pending) else f"call_{i}"
                msgs.append({"role": "tool", "tool_call_id": cid, "name": fr.get("name", ""),
                             "content": json.dumps(fr.get("response") or {}, ensure_ascii=False)})
            pending = []
        else:
            text = "".join(p.get("text", "") for p in parts)
            msgs.append({"role": "assistant" if role == "model" else "user", "content": text})
    return msgs


async def chat(system: str, contents: list[dict], tools: list[dict] | None = None,
               temperature: float = 0.3, max_tokens: int = 8192) -> dict | None:
    """Function calling. Принимает и возвращает сообщения в формате Gemini (как gemini.chat)."""
    body = {"model": _model(), "messages": _contents_to_messages(system, contents),
            "temperature": temperature, "max_tokens": max_tokens}
    oa_tools = _gemini_tools_to_openai(tools)
    if oa_tools:
        body["tools"] = oa_tools
        body["tool_choice"] = "auto"
    data = await _post(body, 120)
    choices = data.get("choices") or []
    if not choices:
        return None
    msg = choices[0].get("message") or {}
    parts = []
    text = _text_of(msg)
    if text:
        parts.append({"text": text})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except ValueError:
            args = {}
        parts.append({"functionCall": {"name": fn.get("name", ""), "args": args}})
    if not parts:
        parts = [{"text": ""}]
    return {"role": "model", "parts": parts}
