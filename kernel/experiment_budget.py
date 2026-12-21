"""人民币预算：请求前预留，响应后结算；中断的请求保留预留额。"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path

from kernel import filelock
from kernel.limits import ConfigError


def positive(value):
    try:
        result = Decimal(str(value))
        if isinstance(value, bool) or not result.is_finite() or result <= 0:
            raise ValueError()
        return result
    except Exception:
        raise ConfigError("实验费用和每百万词元单价必须是有限的正数") from None


def validate(raw):
    if not isinstance(raw, dict) or raw.get("currency") != "CNY":
        raise ConfigError("实验预算需要 currency=CNY")
    for key in ("limit", "input_per_million", "output_per_million", "cache_read_per_million"):
        positive(raw.get(key))
    if "request_output_tokens" in raw and (type(raw["request_output_tokens"]) is not int or not 1 <= raw["request_output_tokens"] <= 65536):
        raise ConfigError("request_output_tokens 必须是1至65536之间的整数")
    return raw


class Budget:
    def __init__(self, directory: Path, spec: dict):
        self.spec = validate(spec)
        self.path = Path(directory) / "money.json"

    def _read(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {"spent": "0", "reservations": {}}

    def cost(self, usage):
        s = self.spec
        # Cache writes are charged at the uncached input rate. Reasoning is already in output.
        return ((Decimal(usage.get("input", 0) + usage.get("cache_write", 0)) * positive(s["input_per_million"])
                 + Decimal(usage.get("cache_read", 0)) * positive(s["cache_read_per_million"])
                 + Decimal(usage.get("output", 0)) * positive(s["output_per_million"])) / 1_000_000)

    def reserve(self, body: bytes, api: str):
        try:
            request = json.loads(body)
            if not isinstance(request, dict):
                raise ValueError()
        except (ValueError, TypeError):
            raise ConfigError("模型请求必须是 JSON 对象") from None
        if request.get("previous_response_id") or request.get("conversation"):
            raise ConfigError("人民币预算要求请求包含完整文本上下文，不能引用未计量的远端会话")
        pending = [request]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                if value.get("type") in ("input_image", "image_url", "input_audio", "video_url", "input_file"):
                    raise ConfigError("当前人民币预算只支持文本与工具调用，不能按文本单价计量多模态输入")
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
        field = "max_output_tokens" if api == "responses" else "max_tokens"
        requested = request.get(field, request.get("max_completion_tokens", 32768))
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
            raise ConfigError("模型输出词元上限无效")
        if "request_output_tokens" in self.spec:
            requested = self.spec["request_output_tokens"]
        # Byte count plus protocol headroom is a conservative input reservation, not billed usage.
        input_bound = len(body) + 4096
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with filelock.hold(self.path.with_suffix(".lock")):
            data = self._read()
            remaining = positive(self.spec["limit"]) - Decimal(data["spent"]) - sum(
                (Decimal(v) for v in data["reservations"].values()), Decimal(0))
            available = remaining - self.cost({"input": input_bound})
            output_bound = min(requested, self.spec.get("request_output_tokens", 32768),
                               int(available * 1_000_000 / positive(self.spec["output_per_million"])))
            if output_bound < 1:
                raise ConfigError("本次实验已到人民币费用上限，或剩余额度不足以预留一次请求；现场保留")
            request.pop("max_completion_tokens", None)
            request[field] = output_bound
            if api == "chat" and request.get("stream") is True:
                request["stream_options"] = {"include_usage": True}
            token = uuid.uuid4().hex
            data["reservations"][token] = str(self.cost({"input": input_bound, "output": output_bound}))
            filelock.replace_text(self.path, json.dumps(data))
        return token, json.dumps(request, ensure_ascii=False).encode()

    def settle(self, token, usage=None, rejected=False):
        with filelock.hold(self.path.with_suffix(".lock")):
            data = self._read()
            reserved = data["reservations"].pop(token, None)
            if reserved is None:
                return
            charged = Decimal(0) if rejected else self.cost(usage) if usage is not None else Decimal(reserved)
            data["spent"] = str(Decimal(data["spent"]) + charged)
            filelock.replace_text(self.path, json.dumps(data))

    def status(self):
        data = self._read()
        return {**data, "currency": "CNY", "limit": str(self.spec["limit"])}
