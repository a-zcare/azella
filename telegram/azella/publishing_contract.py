"""Shared publication invariants; platform adapters retain native presentation."""
import hashlib
import json


def idempotency(platform,item,revision,destination):
    return hashlib.sha256(json.dumps([platform,str(item),str(revision),str(destination)],separators=(',',':')).encode()).hexdigest()


def reviewed(item,revision):
    return bool(item and not item.get('trashed_at') and not item.get('archived') and item.get('revision')==revision and item.get('review_revision')==revision and item.get('lifecycle') in ('approved','published'))


def safe_retry(state,*,evidence=None):
    if state in ('sending','uncertain','sent'):raise ValueError('Reconcile remote evidence; never blindly retry an uncertain or confirmed delivery')
    if state not in ('failed','cancelled'):raise ValueError('Delivery is not retryable')
    return True
