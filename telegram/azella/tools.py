"""Explicit tool contracts. Model text never names executable Python/SQL/shell."""
import asyncio
from dataclasses import dataclass
from typing import Awaitable,Callable
from pydantic import BaseModel,ConfigDict,Field
from azella.digital_safety import analyze,render

class SafetyArguments(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    message: str=Field(min_length=1,max_length=12000)
    language: str=Field(default='ru',pattern='^(ru|lv|en)$')

@dataclass(frozen=True)
class ToolContext:
    user_id:int
    chat_id:int
    private:bool

@dataclass(frozen=True)
class Tool:
    description:str
    arguments:type[BaseModel]
    handler:Callable[...,Awaitable[str]]
    allowed:Callable[[ToolContext],bool]
    timeout:float=3

class ToolRegistry:
    def __init__(self):self._tools={}
    def register(self,name:str,tool:Tool):
        if name in self._tools:raise ValueError('Tool already registered')
        self._tools[name]=tool
    def schemas(self):
        return {name:{'description':tool.description,'arguments':tool.arguments.model_json_schema()} for name,tool in self._tools.items()}
    async def execute(self,name,arguments,context):
        if name not in self._tools:raise ValueError('Unknown tool')
        tool=self._tools[name]
        if type(context.user_id) is not int or context.user_id<=0 or not tool.allowed(context):raise PermissionError('Tool not allowed in this context')
        parsed=tool.arguments.model_validate(arguments)
        async with asyncio.timeout(tool.timeout):return await tool.handler(parsed)

async def _safety(arguments):
    return render(analyze(arguments.message),arguments.language)

registry=ToolRegistry()
registry.register('security_check',Tool('Local explainable warning signs without fetching links or calling external AI.',SafetyArguments,_safety,lambda context:context.private and context.chat_id==context.user_id))


def intent(question:str):
    import re
    if re.search(r'(проверь|проверить|check|pārbaud).{0,45}(подозрит|мошенн|фишинг|сообщени|scam|phish|suspicious|message|krāp|ziņoj)',question,re.I):
        return 'SECURITY_CHECK'
    return 'CHAT'
