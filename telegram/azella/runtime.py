"""Local singleton and background task lifecycle; no Telegram effects on import."""
import asyncio
from contextlib import contextmanager
import fcntl
import logging
import os


@contextmanager
def process_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another AZELLA process holds the database runtime lock') from None
        yield
    finally:
        os.close(fd)


async def supervise(dispatcher, bot, workers):
    polling = asyncio.create_task(dispatcher.start_polling(bot), name='polling')
    try:
        done, _ = await asyncio.wait([polling, *workers], return_when=asyncio.FIRST_COMPLETED)
        if polling not in done:
            for task in done:
                logging.error('Background task stopped: %s', task.get_name())
            # Cancel polling even if stop_polling is not ready yet. Systemd can
            # restart a failed process; never leave a silently degraded bot.
            raise RuntimeError('AZELLA background task stopped')
        await polling
    finally:
        polling.cancel()
        await asyncio.gather(polling, return_exceptions=True)


class PrivateLogFilter(logging.Filter):
    """Do not serialize exception messages, requests, or configured secrets."""
    def filter(self, record):
        values = record.args.values() if isinstance(record.args, dict) else record.args if isinstance(record.args, tuple) else ()
        error = next((v for v in values if isinstance(v, BaseException)), None)
        if record.exc_info or error:
            kind = record.exc_info[0].__name__ if record.exc_info else type(error).__name__
            record.msg, record.args = 'Operation failed (%s)', (kind,)
            record.exc_info = None
            record.exc_text = None
        else:
            text = record.getMessage()
            for name in ('BOT_TOKEN', 'TMDB_API_KEY', 'OPENAI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY',
                         'GOOGLE_BOOKS_API_KEY', 'META_PAGE_ACCESS_TOKEN',
                         'STUDIO_DATABASE_URL', 'STUDIO_POSTGRES_PASSWORD',
                         'AZELLA_METRICS_KEY','AZELLA_CORE_SECRET','AZELLA_CORE_CREDENTIALS','DISCORD_BOT_TOKEN','AZELLA_TELEGRAM_CORE_SECRET','AZELLA_CONVERSATION_KEY','AZELLA_PRIVACY_KEY'):
                secret = os.getenv(name, '')
                if secret:
                    text = text.replace(secret, '[redacted]')
            try:
                import json
                keys=json.loads(os.getenv('AZELLA_CORE_CREDENTIALS','{}'))
                for value in keys.values():
                    secret=value.get('secret')
                    if isinstance(secret,str) and secret:text=text.replace(secret,'[redacted]')
            except (ValueError,AttributeError,TypeError):pass
            record.msg, record.args = text, ()
        return True
