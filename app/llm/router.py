"""Intelligent LLM Router — selects the best provider, handles fallback, tracks usage.

This is the core orchestration layer that all services call through.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncGenerator

from app.llm.providers.base import (
    EmbeddingResponse,
    LLMProviderBase,
    LLMResponse,
    ProviderCapability,
    ProviderRequestError,
)
from app.llm.providers.registry import get_provider_registry

logger = logging.getLogger(__name__)


class LLMRouter:
    """Routes LLM requests to the best available provider with automatic fallback.

    Selection strategy:
    1. Use explicitly requested provider/model if specified
    2. Use the highest-priority healthy provider
    3. On failure, cascade through fallback chain
    4. If no healthy providers, try all registered providers once (half-open recovery)
    5. Never expose internal errors to callers — return empty response as last resort
    """

    def __init__(self) -> None:
        self._registry = get_provider_registry()

    # ------------------------------------------------------------------
    # Provider resolution
    # ------------------------------------------------------------------

    def _resolve_provider(
        self,
        provider_name: str | None = None,
        capability: ProviderCapability = ProviderCapability.CHAT,
        allow_half_open: bool = True,
    ) -> list[LLMProviderBase]:
        """Return an ordered list of providers to try.

        If provider_name is given, that provider is tried first.
        Remaining healthy providers follow in priority order.
        If no healthy providers and allow_half_open is True, try all registered
        providers once to allow half-open recovery.
        """
        # First, try explicitly requested provider
        if provider_name:
            requested = self._registry.get(provider_name)
            if requested:
                others = [p for p in self._registry.get_healthy(capability) if p.name != provider_name]
                if requested.is_healthy:
                    return [requested] + others
                elif allow_half_open:
                    # Requested provider is unhealthy but half-open allowed - try it first (half-open)
                    return [requested] + others
                else:
                    # Requested provider unhealthy and half-open not allowed - try it last
                    return others + [requested]
            # No such provider - fall through to normal logic

        # Normal case: healthy providers by priority
        candidates = self._registry.get_healthy(capability)

        if candidates:
            return candidates

        # No healthy providers — if half-open allowed, try all registered providers once
        if allow_half_open:
            logger.warning("No healthy providers for %s; attempting half-open recovery on all registered providers", capability)
            all_providers = self._registry.get_by_priority(capability)
            return all_providers

        return []

    # ------------------------------------------------------------------
    # Chat
    # ------------------------------------------------------------------

    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        provider: str | None = None,
        temperature: float = 0.3,
        max_tokens: int = 2048,
        json_mode: bool = False,
        tools: list[dict] | None = None,
        json_schema: dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Send a chat request with automatic provider fallback and half-open recovery."""
        candidates = self._resolve_provider(provider, ProviderCapability.CHAT, allow_half_open=True)

        if not candidates:
            logger.error("No LLM providers available for chat (none registered)")
            return LLMResponse(content="", model=model or "unknown", provider="none")

        last_response = None
        for prov in candidates:
            try:
                logger.debug("Attempting chat with provider '%s' (model=%s, healthy=%s)", prov.name, model or prov.config.default_model, prov.is_healthy)
                chat_kwargs: dict[str, Any] = {
                    "model": model if provider else None,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "json_mode": json_mode,
                    "tools": tools,
                }
                if json_schema is not None:
                    chat_kwargs["json_schema"] = json_schema
                try:
                    response = await prov.chat(messages, **chat_kwargs)
                except TypeError:
                    chat_kwargs.pop("json_schema", None)
                    response = await prov.chat(messages, **chat_kwargs)

                if response.content or response.tool_calls:
                    logger.info(
                        "Chat completed: provider=%s model=%s tokens=%d tool_calls=%d latency=%.0fms",
                        response.provider,
                        response.model,
                        response.total_tokens,
                        len(response.tool_calls or []),
                        response.latency_ms,
                    )
                    return response

                last_response = response
                logger.warning("Provider '%s' returned empty content and no tool_calls, trying next", prov.name)

            except Exception as exc:
                logger.warning("Provider '%s' chat failed: %s", prov.name, exc)
                prov.mark_unhealthy()
                continue

        logger.error("All providers exhausted for chat request")
        return last_response or LLMResponse(content="", model=model or "unknown", provider="none")

    # ------------------------------------------------------------------
    # Streaming Chat
    # ------------------------------------------------------------------

    async def stream_chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        provider: str | None = None,
        temperature: float = 0.3,
        max_tokens: int = 2048,
    ) -> AsyncGenerator[str, None]:
        """Stream chat tokens with automatic provider fallback."""
        candidates = self._resolve_provider(provider, ProviderCapability.STREAMING, allow_half_open=True)

        for prov in candidates:
            tokens_emitted = False
            try:
                async for token in prov.stream_chat(
                    messages,
                    model=model if provider else None,
                    temperature=temperature,
                    max_tokens=max_tokens,
                ):
                    tokens_emitted = True
                    yield token

                if tokens_emitted:
                    return
                logger.warning("Provider '%s' stream returned no tokens, trying next", prov.name)

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Provider '%s' stream failed: %s", prov.name, exc)
                prov.mark_unhealthy()
                if tokens_emitted:
                    return
                continue

        logger.error("All providers exhausted for stream request")

    async def stream_chat_events(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        provider: str | None = None,
        temperature: float = 0.3,
        max_tokens: int = 2048,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Stream structured token/done events and propagate ProviderRequestError."""
        candidates = self._resolve_provider(provider, ProviderCapability.STREAMING, allow_half_open=True)
        last_error: ProviderRequestError | None = None

        for prov in candidates:
            tokens_emitted = False
            try:
                if hasattr(prov, "stream_chat_events"):
                    async for event in prov.stream_chat_events(
                        messages,
                        model=model if provider else None,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    ):
                        if event.get("type") == "token":
                            tokens_emitted = True
                        yield {**event, "provider": prov.name}
                    return

                async for token in prov.stream_chat(
                    messages,
                    model=model if provider else None,
                    temperature=temperature,
                    max_tokens=max_tokens,
                ):
                    tokens_emitted = True
                    yield {"type": "token", "content": token, "model": model or prov.config.default_model, "provider": prov.name}
                if tokens_emitted:
                    yield {"type": "done", "model": model or prov.config.default_model, "provider": prov.name}
                    return

            except asyncio.CancelledError:
                raise
            except ProviderRequestError as exc:
                last_error = exc
                logger.warning("Provider '%s' structured stream failed (%s): %s", prov.name, exc.code, exc.message)
                prov.mark_unhealthy()
                if tokens_emitted:
                    raise
                continue
            except Exception as exc:
                last_error = ProviderRequestError(
                    502,
                    "stream_interrupted" if tokens_emitted else "provider_error",
                    "Unable to generate a response.",
                    retryable=True,
                    provider=prov.name,
                )
                logger.warning("Provider '%s' structured stream unexpected error: %s", prov.name, exc)
                prov.mark_unhealthy()
                if tokens_emitted:
                    raise last_error from exc
                continue

        if last_error is not None:
            raise last_error
        raise ProviderRequestError(
            503,
            "provider_unavailable",
            "The AI service is temporarily unavailable.",
            retryable=True,
        )

    # ------------------------------------------------------------------
    # Embeddings
    # ------------------------------------------------------------------

    async def embed(
        self,
        texts: list[str],
        *,
        model: str | None = None,
        provider: str | None = None,
    ) -> EmbeddingResponse:
        """Generate embeddings with automatic provider fallback."""
        candidates = self._resolve_provider(provider, ProviderCapability.EMBEDDING, allow_half_open=True)

        for prov in candidates:
            try:
                response = await prov.embed(texts, model=model if provider else None)
                if response.embeddings and any(len(e) > 0 for e in response.embeddings):
                    return response
                logger.warning("Provider '%s' returned empty embeddings, trying next", prov.name)
            except Exception as exc:
                logger.warning("Provider '%s' embed failed: %s", prov.name, exc)
                prov.mark_unhealthy()
                continue

        logger.error("All providers exhausted for embedding request")
        return EmbeddingResponse(embeddings=[], model=model or "unknown", provider="none")

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------

    async def health_check(self) -> dict[str, Any]:
        """Run health checks on all providers."""
        results = await self._registry.health_check_all()
        
        # For Ollama, get detailed health info
        detailed_results = {}
        for name, provider in self._registry.get_all().items():
            if hasattr(provider, 'health_check_detailed'):
                detailed_results[name] = await provider.health_check_detailed()
            else:
                detailed_results[name] = {"healthy": results.get(name, False)}
        
        healthy_count = sum(1 for v in detailed_results.values() if v.get("healthy", False))
        total_count = len(detailed_results)
        return {
            "healthy": healthy_count > 0,
            "providers": detailed_results,
            "healthy_count": healthy_count,
            "total_count": total_count,
        }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """Close all provider connections."""
        await self._registry.close_all()


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_router: LLMRouter | None = None


def get_llm_router() -> LLMRouter:
    """Return the global LLM router singleton."""
    global _router
    if _router is None:
        _router = LLMRouter()
    return _router
