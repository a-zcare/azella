"""Backup entry point used by the ``backup`` workflow (delegates to azella-cli)."""
from __future__ import annotations

import os
from pathlib import Path


def create_backup(settings) -> Path:
    from azella_cli.backup import create_backup as cli_backup
    passphrase = os.getenv('AZELLA_BACKUP_PASSPHRASE') or None
    return cli_backup(settings.home, settings.backup_dir, passphrase=passphrase)
