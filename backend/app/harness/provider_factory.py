from __future__ import annotations

from ..config import Settings
from .openai_provider import OpenAICompatibleProvider
from .provider import ModelProvider, ProviderConfigError

SUPPORTED_PROVIDERS = {"openai_compatible"}


def create_provider(settings: Settings) -> ModelProvider:
    """Build the configured provider. Harness code only sees ModelProvider."""
    name = (settings.harness_provider or "openai_compatible").strip().lower()
    if name in {"openai_compatible", "openai-compatible", "openai"}:
        return OpenAICompatibleProvider(
            base_url=settings.harness_base_url,
            api_key=settings.harness_api_key,
            model=settings.harness_model,
            temperature=settings.harness_temperature,
            max_tokens=settings.harness_max_tokens,
            include_stream_usage=settings.harness_stream_usage,
            timeout_seconds=float(settings.harness_timeout_seconds),
        )
    raise ProviderConfigError(
        f"unsupported harness provider '{settings.harness_provider}'; "
        f"supported: {', '.join(sorted(SUPPORTED_PROVIDERS))}"
    )
