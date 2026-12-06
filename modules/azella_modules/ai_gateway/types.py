"""Provider-neutral request/response types for the Azella AI Gateway."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal['system', 'user', 'assistant', 'tool']
# Data classes, from least to most sensitive. Provider policies list the
# highest class each provider may receive.
DATA_CLASSES = ('public', 'personal', 'sensitive', 'secret')


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Message:
    role: Role
    content: str = ''
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    images: list[tuple[str, bytes]] = field(default_factory=list)  # (mime, bytes)


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass
class ChatRequest:
    messages: list[Message]
    task: str = 'chat'                     # routing key: chat, plan, summarize, code, vision...
    data_class: str = 'personal'           # most sensitive data contained in the request
    tools: list[ToolSpec] = field(default_factory=list)
    response_schema: dict[str, Any] | None = None  # JSON Schema for structured output
    max_tokens: int = 800
    temperature: float | None = None
    timeout: float | None = None
    models: list[str] | None = None        # explicit "provider:model" override list
    local_only: bool = False               # only models on hardware the owner controls
    providers: list[str] | None = None     # restrict to these provider names (workspace policy)

    def __post_init__(self):
        if self.data_class not in DATA_CLASSES:
            raise ValueError(f'Unknown data class {self.data_class!r}')


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class ChatResponse:
    text: str
    provider: str
    model: str
    usage: Usage = field(default_factory=Usage)
    tool_calls: list[ToolCall] = field(default_factory=list)
    cost: float = 0.0
    structured: Any = None
    attempts: list[str] = field(default_factory=list)


@dataclass
class StreamChunk:
    text: str = ''
    done: bool = False
    usage: Usage | None = None
    provider: str = ''
    model: str = ''


class ProviderError(Exception):
    """Base class; ``retryable`` errors may succeed on the same provider later."""
    retryable = False


class RateLimited(ProviderError):
    retryable = True

    def __init__(self, message: str = 'Rate limited', retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class Unavailable(ProviderError):
    retryable = True


class AuthFailed(ProviderError):
    pass


class BadRequest(ProviderError):
    pass


class NotSupported(ProviderError):
    pass


class PolicyDenied(ProviderError):
    pass


class BudgetExceeded(ProviderError):
    pass


class AllProvidersFailed(Exception):
    def __init__(self, message: str, attempts: list[str], retry_after: float | None = None):
        super().__init__(message)
        self.attempts = attempts
        self.retry_after = retry_after
