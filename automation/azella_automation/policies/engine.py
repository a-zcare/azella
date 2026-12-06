"""Policy decisions for tool calls: allow, require approval, or deny.

Defaults are conservative: shell commands are disabled, nothing outside the
configured folders is reachable, every external/destructive action needs an
approval, and a task that has read untrusted content (mail, web pages,
documents) needs approval for any further side effect.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from azella_modules.security.auth import Principal

from azella_automation.tools.registry import Tool

NEVER_AUTO = {'destructive', 'system'}


@dataclass
class Decision:
    action: str      # allow | approve | deny
    reason: str = ''

    @property
    def allowed(self) -> bool:
        return self.action == 'allow'


@dataclass
class Policy:
    disabled_tools: set[str] = field(default_factory=set)
    always_approve: set[str] = field(default_factory=set)
    auto_approve: set[str] = field(default_factory=set)
    public_tools: set[str] = field(default_factory=lambda: {'time_now', 'knowledge_search', 'knowledge_ask',
                                                            'memory_search', 'memory_save', 'reminder_create',
                                                            'tasks_list'})
    filesystem_roots: list[str] = field(default_factory=list)
    filesystem_read_only: list[str] = field(default_factory=list)
    shell_allowlist: list[str] = field(default_factory=list)
    approval_ttl: int = 900
    max_steps: int = 8

    @classmethod
    def from_config(cls, cfg: dict) -> Policy:
        p = cls()
        for name in ('disabled_tools', 'always_approve', 'auto_approve', 'public_tools'):
            if name in cfg:
                setattr(p, name, set(cfg[name]))
        for name in ('filesystem_roots', 'filesystem_read_only', 'shell_allowlist'):
            if name in cfg:
                setattr(p, name, list(cfg[name]))
        p.approval_ttl = int(cfg.get('approval_ttl', p.approval_ttl))
        p.max_steps = int(cfg.get('max_steps', p.max_steps))
        return p

    def available(self, tool: Tool, principal: Principal) -> bool:
        return self.decide(tool, principal).action != 'deny'

    def decide(self, tool: Tool, principal: Principal, tainted: bool = False) -> Decision:
        if tool.name in self.disabled_tools:
            return Decision('deny', 'tool is disabled by policy')
        if tool.name == 'shell_run' and not self.shell_allowlist:
            return Decision('deny', 'shell commands are disabled (no allowlist configured)')
        if not principal.can(tool.scope):
            return Decision('deny', f'missing permission "{tool.scope}"')
        if not principal.is_owner:
            if tool.owner_only or tool.name not in self.public_tools:
                return Decision('deny', 'available to the owner only')
        needs = tool.approval or tool.name in self.always_approve
        if tool.name in self.auto_approve and tool.risk not in NEVER_AUTO:
            needs = tool.name in self.always_approve
        if tainted and tool.risk != 'read':
            needs = True
        if needs and not principal.is_owner and principal.via:
            # Delegated non-owner users cannot approve; their side effects need the owner.
            return Decision('approve', 'requires owner approval')
        return Decision('approve' if needs else 'allow', 'requires approval' if needs else '')
