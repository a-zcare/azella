"""Versioned adapters around the existing card renderer; no invented metadata."""
from copy import deepcopy

from azella_core.catalog import normalize
from azella_core.core import CARD_SCHEMAS, card


class TemplateRegistry:
    version = '1.0'

    def schema(self, category):
        if category not in CARD_SCHEMAS:
            raise ValueError('Unsupported catalog category')
        return {'version': self.version, 'category': category, 'required': ['title'],
                'fields': [name for name, _ in CARD_SCHEMAS[category]],
                'additional_properties': True}

    def prepare(self, category, payload, title=None):
        result = normalize(category, deepcopy(payload), title)
        result['template_version'] = self.version
        return result

    def render(self, category, payload, *, compact=False):
        prepared = self.prepare(category, payload)
        if compact:
            fields = {'title', 'category', 'year', 'author', 'genres', 'description', 'tags'}
            prepared = {k: v for k, v in prepared.items() if k in fields}
        return card(category, prepared)


registry = TemplateRegistry()
