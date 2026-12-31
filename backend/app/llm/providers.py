"""Which AI services can be used. A service is found by its key in .env, so adding a key is enough."""

import hashlib
from dataclasses import dataclass
from urllib.parse import urlsplit

from pydantic import SecretStr


@dataclass(frozen=True)
class Provider:
    name: str  # as written in LLM_ORDER
    url: str
    key: SecretStr
    model: str
    protocol: str = "openai"  # or "claude"
    limit_field: str = "max_tokens"  # OpenAI itself only accepts the newer name on current models
    thinks: bool = False  # hidden reasoning counts as output, so it needs more room and time

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or self.url

    @property
    def account(self) -> str:
        """Limits belong to a key. A new key gets its own budget and is not held back by the old one's pause."""
        return f"{self.host}#{hashlib.sha256(self.key.get_secret_value().encode()).hexdigest()[:8]}"


def is_set(key: SecretStr | None) -> bool:
    value = key.get_secret_value().strip() if key else ""
    return bool(value) and not value.startswith("replace-with")


def detect(s) -> list[Provider]:
    """Every service that has a key, in the order they are tried."""
    found: list[Provider] = []
    if is_set(s.llm_api_key) and s.llm_base_url and s.llm_model:
        found.append(Provider("main", s.llm_base_url, s.llm_api_key, s.llm_model))
    if s.llm_fallback_model:
        if is_set(s.llm_fallback_api_key) and (url := s.llm_fallback_base_url or s.llm_base_url):
            found.append(Provider("fallback", url, s.llm_fallback_api_key, s.llm_fallback_model))
        elif found and not s.llm_fallback_base_url:  # another model with the main key
            found.append(Provider("fallback", s.llm_base_url, s.llm_api_key, s.llm_fallback_model))
    if is_set(s.openai_api_key):
        found.append(Provider("openai", "https://api.openai.com/v1", s.openai_api_key, s.openai_model, limit_field="max_completion_tokens", thinks=True))
    if is_set(s.anthropic_api_key):
        found.append(Provider("claude", "https://api.anthropic.com/v1", s.anthropic_api_key, s.anthropic_model, protocol="claude", thinks=True))
    if is_set(s.gemini_api_key):
        found.append(Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", s.gemini_api_key, s.gemini_model))
    same = {"anthropic": "claude", "gpt": "openai", "google": "gemini"}
    first = [same.get(n, n) for n in (part.strip().lower() for part in s.llm_order.split(",")) if n]
    if unknown := set(first) - {"main", "fallback", "openai", "claude", "gemini"}:
        raise ValueError(f"LLM_ORDER has an unknown name: {', '.join(sorted(unknown))}. Use main, fallback, openai, claude or gemini")
    return sorted(found, key=lambda p: first.index(p.name) if p.name in first else len(first))  # the rest keep their order