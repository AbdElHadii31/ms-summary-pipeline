"""LLM access layer: DeepSeek (OpenAI-compatible) client, token ledger, and cost estimation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com"

# USD per 1M tokens (off-peak). DeepSeek bills ~2x during peak hours; verify against the
# official price list before relying on these numbers for budgeting.
PRICING_USD_PER_M: dict[str, dict[str, float]] = {
    "deepseek-flash": {"cache_hit": 0.003, "cache_miss": 0.15, "output": 0.60},
    "deepseek-v4-pro": {"cache_hit": 0.022, "cache_miss": 0.66, "output": 1.98},
}
PEAK_MULTIPLIER = 2.0


@dataclass(frozen=True)
class TokenUsage:
    prompt: int = 0
    cache_hit: int = 0
    cache_miss: int = 0
    completion: int = 0

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.prompt + other.prompt,
            self.cache_hit + other.cache_hit,
            self.cache_miss + other.cache_miss,
            self.completion + other.completion,
        )


@dataclass
class LLMResponse:
    content: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    finish_reason: str | None = "stop"


class LLMClient(Protocol):
    model: str

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int,
        temperature: float = 0.2,
        json_mode: bool = True,
    ) -> LLMResponse: ...


def estimate_cost(usage: TokenUsage, model: str, *, peak: bool = False) -> float:
    rates = PRICING_USD_PER_M.get(model) or PRICING_USD_PER_M[DEFAULT_MODEL]
    mult = PEAK_MULTIPLIER if peak else 1.0
    return mult * (
        usage.cache_hit * rates["cache_hit"] + usage.cache_miss * rates["cache_miss"] + usage.completion * rates["output"]
    ) / 1_000_000


class UsageLedger:
    """Accumulates token usage per pipeline phase."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.phases: dict[str, TokenUsage] = {}
        self.calls: dict[str, int] = {}

    def record(self, phase: str, usage: TokenUsage) -> None:
        self.phases[phase] = self.phases.get(phase, TokenUsage()) + usage
        self.calls[phase] = self.calls.get(phase, 0) + 1

    @property
    def total(self) -> TokenUsage:
        out = TokenUsage()
        for usage in self.phases.values():
            out = out + usage
        return out

    def summary(self) -> dict[str, Any]:
        total = self.total
        return {
            "model": self.model,
            "calls": sum(self.calls.values()),
            "prompt_tokens": total.prompt,
            "cache_hit_tokens": total.cache_hit,
            "cache_miss_tokens": total.cache_miss,
            "completion_tokens": total.completion,
            "estimated_cost_usd_offpeak": round(estimate_cost(total, self.model), 6),
            "estimated_cost_usd_peak": round(estimate_cost(total, self.model, peak=True), 6),
            "phases": {
                name: {
                    "calls": self.calls[name],
                    "prompt_tokens": u.prompt,
                    "cache_hit_tokens": u.cache_hit,
                    "completion_tokens": u.completion,
                }
                for name, u in self.phases.items()
            },
        }

    def format_report(self) -> str:
        s = self.summary()
        lines = ["", f"── Token usage & cost ({s['model']}) ──"]
        for name, p in s["phases"].items():
            lines.append(
                f"  {name:<14} calls={p['calls']}  prompt={p['prompt_tokens']:>7,}  "
                f"cache_hit={p['cache_hit_tokens']:>7,}  completion={p['completion_tokens']:>6,}"
            )
        lines.append(
            f"  {'TOTAL':<14} calls={s['calls']}  prompt={s['prompt_tokens']:>7,}  "
            f"cache_hit={s['cache_hit_tokens']:>7,}  completion={s['completion_tokens']:>6,}"
        )
        hit_rate = (s["cache_hit_tokens"] / s["prompt_tokens"] * 100) if s["prompt_tokens"] else 0.0
        lines.append(f"  prefix-cache hit rate: {hit_rate:.1f}% of prompt tokens")
        lines.append(
            f"  estimated cost: ${s['estimated_cost_usd_offpeak']:.4f} off-peak / "
            f"${s['estimated_cost_usd_peak']:.4f} peak (estimate; check the official price list)"
        )
        return "\n".join(lines)


def _usage_field(usage: Any, name: str) -> int:
    if usage is None:
        return 0
    value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
    if value is None:
        extra = getattr(usage, "model_extra", None) or {}
        value = extra.get(name)
    return int(value or 0)


def usage_from_api(usage: Any) -> TokenUsage:
    prompt = _usage_field(usage, "prompt_tokens")
    hit = _usage_field(usage, "prompt_cache_hit_tokens")
    miss = _usage_field(usage, "prompt_cache_miss_tokens") or max(prompt - hit, 0)
    return TokenUsage(prompt=prompt, cache_hit=hit, cache_miss=miss, completion=_usage_field(usage, "completion_tokens"))


class DeepSeekClient:
    """OpenAI-compatible DeepSeek client: JSON output mode, thinking disabled for speed/cost."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = 600.0,
        max_retries: int = 3,
        thinking: bool = False,
        client: Any | None = None,
    ) -> None:
        self.model = model
        self.thinking = thinking
        if client is None:
            from openai import OpenAI

            client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=max_retries)
        self._client = client

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int,
        temperature: float = 0.2,
        json_mode: bool = True,
    ) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "extra_body": {"thinking": {"type": "enabled" if self.thinking else "disabled"}},
        }
        if not self.thinking:
            kwargs["temperature"] = temperature
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        response = self._client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        return LLMResponse(
            content=choice.message.content or "",
            usage=usage_from_api(getattr(response, "usage", None)),
            finish_reason=choice.finish_reason,
        )
