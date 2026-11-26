from collections.abc import Callable
from functools import partial
from hashlib import sha256
from threading import Lock
from time import monotonic
from typing import Any

import httpx

from app.agents.gemini import MODEL as GEMINI_MODEL, GeminiModel
from app.agents.groq import MODEL as GROQ_MODEL, GroqModel
from app.agents.provider import ModelTask, Output, ResearchProblem, StructuredModel
from app.core.config import AppConfig
from app.graph.state import ApiUsage

PROVIDERS = {"gemini": (GEMINI_MODEL, GeminiModel), "groq": (GROQ_MODEL, GroqModel)}
COOLDOWNS = {
    "provider_unavailable": 30,
    "provider_quota": 60,
    "provider_rejected_request": 30,
}
RECOVERABLE = {*COOLDOWNS, "invalid_provider_response", "invalid_model_output"}


class Circuit:
    def __init__(self) -> None:
        self.until = 0.0
        self.probing = False
        self.generation = 0
        self.lock = Lock()

    def acquire(self) -> int | None:
        with self.lock:
            if self.probing or self.until > monotonic():
                return None
            self.probing = bool(self.until)
            return self.generation

    def release(self, ticket: int, cooldown: float = 0) -> None:
        with self.lock:
            if ticket != self.generation:
                return
            if cooldown:
                self.generation += 1
            self.until = monotonic() + cooldown if cooldown else 0
            self.probing = False


_circuits: dict[tuple[str, bytes], Circuit] = {}
_registry_lock = Lock()


class RoutedModel:
    def __init__(self, routes: list[tuple[str, StructuredModel, Circuit]]) -> None:
        self.routes = routes
        self.provider = routes[0][0]
        self.name = routes[0][1].name
        self.last_usage: dict[str, ApiUsage] = {}

    def generate(
        self, task: ModelTask, payload: dict[str, Any], schema: type[Output], *,
        check: Callable[[Output], None] | None = None,
    ) -> tuple[Output, ApiUsage]:
        self.last_usage = {}
        problems = []
        cooling = False
        for provider, model, circuit in self.routes:
            ticket = circuit.acquire()
            if ticket is None:
                cooling = True
                continue
            self.provider, self.name = provider, model.name
            try:
                result, usage = model.generate(task, payload, schema)
                if check is not None:
                    check(result)
            except ResearchProblem as problem:
                self.last_usage[model.name] = problem.usage
                delay = COOLDOWNS.get(problem.code, 0)
                if problem.retry_after is not None and delay:
                    delay = max(1, problem.retry_after)
                circuit.release(ticket, delay)
                if problem.code not in RECOVERABLE:
                    raise
                problems.append(problem)
            except BaseException:
                circuit.release(ticket)
                raise
            else:
                circuit.release(ticket)
                self.last_usage[model.name] = usage
                return result, usage
        temporary = next((problem for problem in reversed(problems) if problem.pause), None)
        if temporary:
            raise temporary
        if cooling:
            raise ResearchProblem("provider_cooldown", "A configured LLM provider is cooling down", pause=True)
        raise problems[-1]


def configured_providers(config: AppConfig) -> list[str]:
    names = dict.fromkeys((config.llm_primary_provider, config.llm_fallback_provider))
    return [
        name for name in names if name in PROVIDERS
        and getattr(config, f"{name}_api_key")
        and getattr(config, f"{name}_free_tier_confirmed")
    ]


def provider_availability(config: AppConfig) -> dict[str, str]:
    statuses = dict.fromkeys(PROVIDERS, "unavailable")
    for provider in configured_providers(config):
        key = getattr(config, f"{provider}_api_key")
        identity = (provider, sha256(key.get_secret_value().encode()).digest())
        with _registry_lock:
            circuit = _circuits.get(identity)
        statuses[provider] = "configured"
        if circuit:
            with circuit.lock:
                if circuit.until > monotonic():
                    statuses[provider] = "cooling_down"
                elif circuit.probing:
                    statuses[provider] = "checking_recovery"
    return statuses


def build_model(
    config: AppConfig, client: httpx.Client, retry_limit: int, reserve: Callable[[str], None],
    record: Callable[[str, ApiUsage], None] | None = None,
) -> RoutedModel:
    routes = []
    for provider in configured_providers(config):
        name, adapter = PROVIDERS[provider]
        key = getattr(config, f"{provider}_api_key")
        with _registry_lock:
            circuit = _circuits.setdefault((provider, sha256(key.get_secret_value().encode()).digest()), Circuit())
        routes.append((provider, adapter(
            client, key, partial(reserve, name), retry_limit,
            partial(record, name) if record is not None else None,
        ), circuit))
    if not routes:
        raise ResearchProblem("live_setup", "Configure a selected LLM provider and confirm its free tier")
    return RoutedModel(routes)
