"""Preview deterministic Studio recipe categories without writing to the catalog."""

import argparse
from collections import Counter
import json
import os

from azella.recipe_categories import CATEGORIES, classify


def preview(repo):
    """Report suggested tags for active recipes, omitting titles and record contents."""
    records = []
    counts = Counter()
    with repo.connection() as database:
        database.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        recipes = database.execute("""
            SELECT i.id, i.title, i.description, i.attributes,
                   ARRAY(SELECT t.name FROM studio_item_tags it
                         JOIN studio_tags t ON t.id = it.tag_id
                         WHERE it.item_id = i.id ORDER BY t.name) AS tags
            FROM studio_items i
            WHERE i.kind = 'recipe' AND i.trashed_at IS NULL AND NOT i.archived
            ORDER BY i.id
        """)
        for recipe in recipes:
            tags = set(recipe['tags'])
            payload = dict(recipe['attributes'], description=recipe['description'], tags=recipe['tags'])
            result = classify(payload, recipe['title'])
            proposed = (tags - set(CATEGORIES)) | set(result['categories'])
            counts.update(result['categories'])
            records.append({
                'id': recipe['id'],
                'categories': result['categories'],
                'would_change': tags != proposed,
                'review': result['review'],
            })
    return {
        'total': len(records),
        'would_change': sum(record['would_change'] for record in records),
        'categories': dict(counts),
        'review': [record['id'] for record in records if record['review']],
        'records': records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--details', action='store_true', help='Include internal recipe IDs in the private report')
    args = parser.parse_args()
    from azella.studio.repository import Repository

    dsn = os.getenv('STUDIO_DATABASE_URL')
    if not dsn:
        parser.error('STUDIO_DATABASE_URL is required')
    result = preview(Repository(dsn))
    if not args.details:
        result['needs_review'] = len(result.pop('review'))
        result.pop('records')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
