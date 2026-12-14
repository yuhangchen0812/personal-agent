"""Native Ollama client for reproducible, local-only benchmark runs."""

import json
from time import perf_counter
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from personal_agent.llm import _prepare_request
from personal_agent.structured_output import StructuredResponseError, checked_schema


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def native_messages(messages):
    calls = {}
    result = []
    for message in messages:
        item = {"role": message["role"], "content": message.get("content") or ""}
        if message.get("tool_calls"):
            item["tool_calls"] = []
            for call in message["tool_calls"]:
                function = call["function"]
                calls[call["id"]] = function["name"]
                item["tool_calls"].append(
                    {
                        "function": {
                            "name": function["name"],
                            "arguments": json.loads(function["arguments"]),
                        }
                    }
                )
        if message["role"] == "tool":
            item["tool_name"] = calls[message["tool_call_id"]]
        result.append(item)
    return result


class OllamaEvalModel:
    def __init__(self, *, model, context, max_tokens, seed, timeout):
        self.model = model
        self.context = context
        self.seed = seed
        self.timeout = timeout
        self.settings = {"protocol": "ollama", "model": model, "max_tokens": max_tokens}
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.audit = []

    def request(self, path, body=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        request = Request(
            "http://127.0.0.1:11434" + path, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as error:
            error.close()
            raise RuntimeError(f"Ollama {path} 返回 HTTP {error.code}。") from None

    def describe(self):
        models = self.request("/api/tags")["models"]
        match = next((item for item in models if self.model in (item.get("name"), item.get("model"))), None)
        if not match or not match.get("digest") or match.get("remote_model") or match.get("remote_host"):
            raise ValueError(f"Ollama 未找到本地模型 {self.model}，请用 ollama list 核对完整标签。")
        info = self.request("/api/show", {"model": self.model})
        if info.get("remote_model") or info.get("remote_host") or "cloud" in info.get("capabilities", []):
            raise ValueError("评测要求已安装在本机的模型。")
        return {
            **self.settings,
            "digest": match["digest"],
            "details": match.get("details"),
            "version": self.request("/api/version")["version"],
            "num_ctx": self.context,
            "seed": self.seed,
            "temperature": 0,
            "think": False,
        }

    def __call__(self, messages, definitions=None, *, on_usage=None, max_tokens=None, response_schema=None):
        schema = checked_schema(response_schema, definitions)
        prepared, options = _prepare_request(messages, definitions)
        maximum = max_tokens if max_tokens is not None else self.settings["max_tokens"]
        payload = {
            "model": self.model,
            "stream": False,
            "think": False,
            "truncate": False,
            "messages": native_messages(prepared),
            "options": {"num_ctx": self.context, "num_predict": maximum, "seed": self.seed, "temperature": 0},
        }
        if definitions:
            payload["tools"] = options["tools"]
        if schema is not None:
            payload["format"] = schema
        event = {
            "input_chars": len(json.dumps(payload["messages"], ensure_ascii=False)),
            "output_limit": maximum,
            "tools": len(definitions or []),
            "structured": schema is not None,
        }
        self.audit.append(event)
        start = perf_counter()
        try:
            try:
                response = self.request("/api/chat", payload)
                if not isinstance(response, dict) or not isinstance(response.get("message"), dict):
                    raise RuntimeError("Ollama 没有返回消息对象。")
            except (OSError, RuntimeError, ValueError):
                event["request_failed"] = True
                raise
            event.update(
                {
                    key: response.get(key)
                    for key in (
                        "prompt_eval_count",
                        "prompt_eval_cached_count",
                        "eval_count",
                        "done_reason",
                        "total_duration",
                        "load_duration",
                        "prompt_eval_duration",
                        "eval_duration",
                    )
                }
            )
            inputs, outputs = event["prompt_eval_count"], event["eval_count"]
            if on_usage is not None and all(type(value) is int and value >= 0 for value in (inputs, outputs)):
                on_usage(
                    {"prompt_tokens": inputs, "completion_tokens": outputs, "total_tokens": inputs + outputs}
                )
            message = response.get("message", {})
            content = message.get("content")
            if response.get("done_reason") == "length":
                raise StructuredResponseError("output_truncated", "max_tokens", content)
            if response.get("done") is not True or message.get("role") != "assistant":
                raise RuntimeError("Ollama 没有返回完成的 assistant 消息。")
            calls = message.get("tool_calls", [])
            if not isinstance(calls, list):
                raise ValueError("Ollama 的 tool_calls 必须是列表。")
            for call in calls:
                function = call.get("function") if isinstance(call, dict) else None
                if (
                    not isinstance(function, dict)
                    or not isinstance(function.get("name"), str)
                    or not function["name"].strip()
                    or not isinstance(function.get("arguments"), dict)
                ):
                    raise ValueError("Ollama 返回了无效的工具名或参数对象。")
            if not calls and (not isinstance(content, str) or not content.strip()):
                raise RuntimeError("Ollama 没有返回正文或工具请求。")
            if calls and not definitions:
                raise StructuredResponseError("unexpected_response", "terminal_text_required", content)
            result = {"role": "assistant", "content": content}
            if calls:
                result["tool_calls"] = [
                    {
                        "id": f"ollama-{len(self.audit)}-{index}",
                        "type": "function",
                        "function": {
                            "name": call["function"]["name"],
                            "arguments": json.dumps(call["function"]["arguments"], ensure_ascii=False),
                        },
                    }
                    for index, call in enumerate(calls)
                ]
            return result
        except Exception as error:
            event["error"] = str(error)
            raise
        finally:
            event["wall_seconds"] = round(perf_counter() - start, 6)
