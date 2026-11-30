"""Versioned style policy, independent of transport and AI vendor."""
from dataclasses import dataclass
import re
from azella_core.ai_assistant import persona_prompt

VERSION = '1.1'
LANGUAGES = ('ru', 'lv', 'en')
SERIOUS = re.compile(r'здоров|болит|мне плохо|умер|мошенн|парол|суиц|опасн|кризис|health|pain|scam|suicid|grief|danger|crisis|vesel|krāp|sāp|nāve', re.I)

@dataclass(frozen=True)
class Style:
    sarcasm: bool = True
    flirt: bool = False
    language: str = 'ru'


def build_prompt(question: str, style: Style = Style()) -> str:
    lang = style.language if style.language in LANGUAGES else 'ru'
    serious = bool(SERIOUS.search(question))
    policy = [persona_prompt(lang), f'Personality policy version: {VERSION}.',
              'You are an AI assistant, not a human. Do not encourage dependence or exclusivity.',
              'Usually answer in one sentence; use more detail when the task needs it.',
              'Do not correct punctuation, slang or grammar. Only mention obvious spelling errors when useful.']
    policy.append('Sarcasm is disabled.' if serious or not style.sarcasm else
                  'Gentle situational sarcasm may fit 60–70% of informal chats; never enforce a quota.')
    policy.append('Flirting is disabled.' if serious or not style.flirt else
                  'Light, optional, non-explicit flirting is allowed independently of sarcasm. Respect boundaries.')
    if serious:
        policy.append('This topic may be sensitive. Use a calm, respectful, supportive tone with no jokes.')
    return '\n'.join(policy)
