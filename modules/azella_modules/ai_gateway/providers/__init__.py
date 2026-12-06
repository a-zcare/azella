"""Provider adapters by kind."""
from __future__ import annotations

from azella_modules.ai_gateway.providers.anthropic import AnthropicProvider
from azella_modules.ai_gateway.providers.base import Provider, ProviderConfig
from azella_modules.ai_gateway.providers.gemini import GeminiProvider
from azella_modules.ai_gateway.providers.ollama import OllamaProvider
from azella_modules.ai_gateway.providers.openai_compat import PRESETS, OpenAICompatibleProvider
from azella_modules.ai_gateway.providers.scripted import ScriptedProvider

KINDS: dict[str, type[Provider]] = {kind: OpenAICompatibleProvider for kind in PRESETS}
KINDS.update({'anthropic': AnthropicProvider, 'gemini': GeminiProvider, 'ollama': OllamaProvider,
              'scripted': ScriptedProvider})
LOCAL_KINDS = {'ollama', 'lmstudio', 'llamacpp', 'scripted'}


def build_provider(config: ProviderConfig, client=None) -> Provider:
    try:
        cls = KINDS[config.kind]
    except KeyError:
        raise ValueError(f'Unknown provider kind {config.kind!r}; known: {", ".join(sorted(KINDS))}') from None
    return cls(config, client)


__all__ = ['KINDS', 'LOCAL_KINDS', 'Provider', 'ProviderConfig', 'build_provider']
