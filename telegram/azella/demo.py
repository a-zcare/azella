"""Offline synthetic adapter, not a Telegram bot mode.

python -m azella.demo [--language ru|lv|en]
No .env, token, user IDs, group IDs or database paths are accepted.
"""
import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory


async def run_demo(language='ru'):
    if language not in ('ru', 'lv', 'en'):
        raise ValueError('Unsupported demo language')
    from azella.storage import Storage
    from azella.templates import registry
    from azella.companion_ui import home_markup
    from azella.digital_safety import analyze, render
    from azella.documents import extract

    # Never consult deployment config. Only this disposable database can be written.
    with TemporaryDirectory(prefix='azella-demo-') as directory:
        store = Storage(Path(directory) / 'synthetic.sqlite3')
        await store.connect()
        try:
            cards = []
            for category, payload in (
                ('movie', {'title': 'DEMO: Clover in Space', 'description': 'Synthetic film; not a real listing.'}),
                ('book', {'title': 'DEMO: Fox Notebook', 'description': 'Synthetic book; not a real listing.'}),
                ('recipe', {'title': 'DEMO: Toast', 'description': 'Synthetic recipe example.', 'ingredients': [{'name': 'bread', 'amount': 1, 'unit': 'piece'}], 'steps': 'Toast the bread.'}),
                ('place', {'title': 'DEMO: Imaginary Cafe', 'description': 'Fictional place; no real address.'}),
            ):
                await store.add(category, payload)
                cards.append(registry.render(category, payload))
            menu = [[button.text for button in row] for row in home_markup(language).inline_keyboard]
            found = await store.search(query='Clover', categories={'movie'})
            return {'mode': 'synthetic_offline_adapter', 'real_telegram_actions': 'FORBIDDEN',
                    'live_photo_analysis': 'NOT_TESTED', 'live_pdf_analysis': 'NOT_TESTED',
                    'menu': menu, 'cards': cards, 'search_count': len(found),
                    'document': extract('demo.txt', b'Synthetic document: the fox wears a green clover.'),
                    'safety': render(analyze('Urgent: send your password and transfer payment.'), language)}
        finally:
            await store.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--language', choices=('ru', 'lv', 'en'), default='ru')
    args = parser.parse_args(argv)
    print(json.dumps(asyncio.run(run_demo(args.language)), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
