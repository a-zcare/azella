"""Operator-owned Telegram destinations for a standalone installation."""
import os
import re


def supergroup_id(setting: str) -> int:
    value = os.getenv(setting, '').strip()
    if re.fullmatch(r'-100[0-9]{1,13}', value) and -(2**52) < int(value) < 0:
        return int(value)
    return 0
