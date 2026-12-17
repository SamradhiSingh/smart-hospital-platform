"""Azure OpenAI (optional). Without AOAI_ENDPOINT/AOAI_API_KEY/CHAT_DEPLOYMENT the agents use their rule/template path,
so the platform runs offline. Token use and errors are metered; prompts are never logged."""
from __future__ import annotations

import time

from common.config import env, env_int
from common.logs import log
from common.telemetry import llm_errors, llm_tokens, span

DAILY = {"day": "", "used": 0}


def enabled() -> bool:
    return bool(env("AOAI_ENDPOINT") and env("CHAT_DEPLOYMENT") and env("AOAI_API_KEY"))


async def complete(agent: str, system: str, user: str, max_tokens: int | None = None) -> str | None:
    if not enabled():
        return None
    today = time.strftime("%Y-%m-%d")
    if DAILY["day"] != today:
        DAILY.update(day=today, used=0)
    if DAILY["used"] > env_int("DAILY_TOKEN_BUDGET", 200000):
        llm_errors.labels("budget").inc()
        return None
    from langchain_openai import AzureChatOpenAI

    dep = env("CHAT_DEPLOYMENT")
    model = AzureChatOpenAI(azure_endpoint=env("AOAI_ENDPOINT"), api_key=env("AOAI_API_KEY"), azure_deployment=dep,
                            api_version=env("AOAI_API_VERSION", "2024-10-21"), timeout=20, max_retries=2,
                            max_tokens=max_tokens or env_int("MAX_TOKENS_PER_REQUEST", 600))
    with span("llm.call", deployment=dep, agent=agent) as s:
        try:
            res = await model.ainvoke([("system", system), ("human", user)])
        except Exception as e:
            code = "429" if "429" in str(e) else "timeout" if "timeout" in str(e).lower() else "filter" if "filter" in str(e).lower() else "error"
            llm_errors.labels(code).inc()
            log("llm.error", level=40, error_code="LLM_RATE_LIMIT" if code == "429" else "LLM_TIMEOUT", agent=agent)
            return None
        u = res.usage_metadata or {}
        s.set_attribute("tokens_in", u.get("input_tokens", 0))
        s.set_attribute("tokens_out", u.get("output_tokens", 0))
        llm_tokens.labels(dep, "prompt", agent).inc(u.get("input_tokens", 0))
        llm_tokens.labels(dep, "completion", agent).inc(u.get("output_tokens", 0))
        DAILY["used"] += u.get("total_tokens", 0)
        return str(res.content)
