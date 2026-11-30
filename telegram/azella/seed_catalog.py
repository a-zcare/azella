"""Create a fresh SQLite catalog from the bundled synthetic records."""
import argparse
import asyncio
from importlib.resources import files
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from azella.storage import Storage


async def create_seed(path: Path) -> None:
    records = json.loads(files('azella').joinpath('seed_catalog.json').read_text(encoding='utf-8'))
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent, prefix='.azella-seed-') as directory:
        temporary = Path(directory) / 'catalog.sqlite3'
        store = Storage(temporary)
        await store.connect()
        try:
            for record in records:
                kind = record['kind']
                category = {'anime': 'movie', 'article': 'book'}.get(kind, kind)
                fields = {key: value for key, value in record.items() if key != 'kind'}
                await store.add(category, {**fields, '_studio_kind': kind})
        finally:
            await store.close()
        # Publish the complete file atomically without replacing an existing database.
        temporary.chmod(0o600)
        os.link(temporary, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path, help='Path to a new SQLite file')
    args = parser.parse_args()
    try:
        asyncio.run(create_seed(args.database))
    except FileExistsError:
        parser.exit(1, 'Destination already exists. Choose a new database path.\n')


if __name__ == '__main__':
    main()
