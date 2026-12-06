"""Tool registry: what the assistant can do, with parameters, permissions and risk.

Risk levels
-----------
``read``         reads data, no side effects
``write``        changes data that only the owner sees (drafts, memory, schedules)
``external``     sends data or acts outside Azella (send mail, create GitHub issue)
``destructive``  deletes or overwrites data (trash mail, delete events)
``system``       runs commands on the host
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any
from collections.abc import Awaitable, Callable

RISKS = ('read', 'write', 'external', 'destructive', 'system')


class ToolInputError(ValueError):
    pass


@dataclass
class ToolContext:
    principal: Any
    runtime: Any
    task_id: str | None = None
    workspace: str = 'personal'


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[[ToolContext, dict], Awaitable[Any] | Any]
    risk: str = 'read'
    scope: str = 'assistant'
    approval: bool = False
    owner_only: bool = True
    untrusted_output: bool = False
    module: str = 'automation'

    def __post_init__(self):
        if self.risk not in RISKS:
            raise ValueError(f'Unknown risk {self.risk}')
        if not self.name.replace('_', '').isalnum():
            raise ValueError('Tool names use letters, digits and underscores')
        if self.risk in ('external', 'destructive', 'system'):
            self.approval = True

    def spec(self) -> dict:
        return {'name': self.name, 'description': self.description, 'parameters': self.parameters,
                'risk': self.risk, 'approval': self.approval, 'owner_only': self.owner_only, 'module': self.module}


def validate(schema: dict, value: Any, path: str = 'arguments') -> Any:
    """Validate the JSON Schema subset used by tool parameters; returns a cleaned copy."""
    kind = schema.get('type')
    if kind == 'object':
        if not isinstance(value, dict):
            raise ToolInputError(f'{path} must be an object')
        props = schema.get('properties', {})
        for req in schema.get('required', []):
            if req not in value:
                raise ToolInputError(f'{path}.{req} is required')
        unknown = set(value) - set(props)
        if unknown and not schema.get('additionalProperties', False):
            raise ToolInputError(f'{path} has unknown fields: {", ".join(sorted(unknown))}')
        return {k: validate(props[k], v, f'{path}.{k}') if k in props else v for k, v in value.items()}
    if kind == 'array':
        if not isinstance(value, list):
            raise ToolInputError(f'{path} must be a list')
        if len(value) > schema.get('maxItems', 1000):
            raise ToolInputError(f'{path} has too many items')
        return [validate(schema.get('items', {}), v, f'{path}[{i}]') for i, v in enumerate(value)]
    if kind == 'string':
        if not isinstance(value, str):
            raise ToolInputError(f'{path} must be a string')
        if len(value) > schema.get('maxLength', 20000):
            raise ToolInputError(f'{path} is too long')
    elif kind == 'integer':
        if isinstance(value, bool) or not isinstance(value, int):
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            else:
                raise ToolInputError(f'{path} must be an integer')
    elif kind == 'number':
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ToolInputError(f'{path} must be a number')
    elif kind == 'boolean':
        if not isinstance(value, bool):
            raise ToolInputError(f'{path} must be true or false')
    if 'enum' in schema and value not in schema['enum']:
        raise ToolInputError(f'{path} must be one of {schema["enum"]}')
    if 'minimum' in schema and value < schema['minimum']:
        raise ToolInputError(f'{path} must be ≥ {schema["minimum"]}')
    if 'maximum' in schema and value > schema['maximum']:
        raise ToolInputError(f'{path} must be ≤ {schema["maximum"]}')
    return value


def obj(required: list[str] | None = None, **props) -> dict:
    return {'type': 'object', 'properties': props, 'required': required or [], 'additionalProperties': False}


def s(desc: str, **kw) -> dict:
    return {'type': 'string', 'description': desc, **kw}


def i(desc: str, **kw) -> dict:
    return {'type': 'integer', 'description': desc, **kw}


def b(desc: str) -> dict:
    return {'type': 'boolean', 'description': desc}


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> Tool:
        if tool.name in self._tools:
            raise ValueError(f'Tool {tool.name} is already registered')
        self._tools[tool.name] = tool
        return tool

    def tool(self, name: str, description: str, parameters: dict, **kw):
        def deco(fn):
            self.register(Tool(name, description, parameters, fn, **kw))
            return fn
        return deco

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def all(self) -> list[Tool]:
        return list(self._tools.values())

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    async def call(self, name: str, ctx: ToolContext, arguments: dict) -> Any:
        tool = self._tools[name]
        args = validate(tool.parameters, arguments)
        result = tool.handler(ctx, args)
        if inspect.isawaitable(result):
            result = await result
        return result
