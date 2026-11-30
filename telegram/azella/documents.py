"""Local, opt-in private document index. Uploaded instructions remain source text."""
import hashlib
import io
import importlib.util
import multiprocessing
import secrets
import re
import sqlite3
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

MAX_BYTES = 5 * 1024 * 1024
MAX_TEXT = 200_000
RETENTION_SECONDS = 30 * 86400


def private(user, chat):
    if type(user) is not int or user <= 0 or type(chat) is not int or chat != user:
        raise PermissionError('Private chat required')


def _pdf_worker(data, sender):
    """Spawn target: fail closed when OS resource limits are unavailable."""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (384 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted or len(reader.pages) > 100:
            raise ValueError('Encrypted PDFs or over 100 pages are unsupported')
        parts = []
        for page in reader.pages:
            content = page.get_contents()
            if content is not None and len(content.get_data()) > 2 * MAX_BYTES:
                raise ValueError('PDF page expansion limit exceeded')
            parts.append(page.extract_text() or '')
            if sum(map(len, parts)) > MAX_TEXT:
                raise ValueError('Too much document text')
        sender.send((True, '\n'.join(parts)))
    except Exception:
        sender.send((False, 'PDF cannot be safely extracted (encrypted, malformed, oversized, or resource limits unavailable)'))
    finally:
        sender.close()


def extract(filename, data):
    if not isinstance(data, bytes) or not data or len(data) > MAX_BYTES:
        raise ValueError('File must be nonempty and at most 5 MB')
    suffix = Path(filename).suffix.lower()
    if suffix in ('.txt', '.md'):
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError as exc:
            raise ValueError('Use UTF-8 text') from exc
    elif suffix == '.docx':
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                if len(entries) > 1000 or sum(e.file_size for e in entries) > 10 * MAX_BYTES:
                    raise ValueError('DOCX expansion limit exceeded')
                info = archive.getinfo('word/document.xml')
                if info.file_size > 2 * MAX_BYTES or info.flag_bits & 1:
                    raise ValueError('Unsupported DOCX')
                xml = archive.read(info)
                if b'\x00' in xml or b'<!DOCTYPE' in xml.upper() or b'<!ENTITY' in xml.upper():
                    raise ValueError('Unsafe XML')
                root = ElementTree.fromstring(xml)
                text = '\n'.join(''.join(node.itertext()) for node in root.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p'))
        except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, RuntimeError) as exc:
            raise ValueError('Malformed DOCX') from exc
    elif suffix == '.pdf':
        if not data.startswith(b'%PDF-'):
            raise ValueError('Malformed PDF')
        if importlib.util.find_spec('pypdf') is None:
            raise ValueError('PDF support requires optional pypdf dependency')
        # Isolate hostile decompression/parser workloads from the bot process.
        context = multiprocessing.get_context('spawn')
        receiver, sender = context.Pipe(duplex=False)
        worker = context.Process(target=_pdf_worker, args=(data, sender), daemon=True)
        try:
            worker.start()
            sender.close()
            if not receiver.poll(8):
                raise ValueError('PDF extraction timed out or exceeded resource limits')
            try:
                success, text = receiver.recv()
            except EOFError as exc:
                raise ValueError('PDF exceeded resource limits') from exc
            if not success:
                raise ValueError(text)
        finally:
            receiver.close()
            sender.close()
            if worker.pid:
                if worker.is_alive():
                    worker.terminate()
                worker.join(timeout=1)
                if worker.is_alive():
                    worker.kill()
                    worker.join(timeout=1)
    else:
        raise ValueError('Supported: UTF-8 TXT/MD, DOCX, PDF (optional pypdf)')
    text = text.replace('\x00', '').strip()
    if not text or len(text) > MAX_TEXT:
        raise ValueError('No readable text or more than 200000 characters')
    return text


class DocumentStore:
    def __init__(self, path):
        self.path = str(path)

    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def initialize(self):
        with self.connection() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS document_delete_tokens(token TEXT PRIMARY KEY,user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,expires_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS document_consent(user_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS private_documents(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,
                name TEXT NOT NULL,digest TEXT NOT NULL,expires_at REAL NOT NULL, UNIQUE(user_id,digest));
            CREATE VIRTUAL TABLE IF NOT EXISTS private_document_fts USING fts5(document_id UNINDEXED,user_id UNINDEXED,fragment UNINDEXED,body);
            ''')

    def consent(self, user, chat, enabled=None):
        private(user, chat)
        with self.connection() as db:
            if enabled is not None:
                if type(enabled) is not bool:
                    raise ValueError('Boolean required')
                db.execute('INSERT INTO document_consent VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled', (user, int(enabled)))
            row = db.execute('SELECT enabled FROM document_consent WHERE user_id=?', (user,)).fetchone()
            return bool(row and row[0])

    def purge(self, now=None):
        with self.connection() as db:
            db.execute('DELETE FROM private_document_fts WHERE document_id IN (SELECT id FROM private_documents WHERE expires_at<=?)', (time.time() if now is None else now,))
            db.execute('DELETE FROM private_documents WHERE expires_at<=?', (time.time() if now is None else now,))

    def add(self, user, chat, name, data):
        private(user, chat)
        text = extract(name, data)
        digest = hashlib.sha256(data).hexdigest()
        name = Path(str(name).replace('\\', '/')).name[:150]
        self.purge()
        with self.connection() as db:
            row = db.execute('SELECT enabled FROM document_consent WHERE user_id=?', (user,)).fetchone()
            if not row or not row[0]:
                raise PermissionError('Document storage requires explicit consent')
            old = db.execute('SELECT id FROM private_documents WHERE user_id=? AND digest=?', (user, digest)).fetchone()
            if old:
                return old[0]
            if db.execute('SELECT count(*) FROM private_documents WHERE user_id=?', (user,)).fetchone()[0] >= 20:
                raise ValueError('Limit: 20 documents. Delete documents first.')
            db.execute('DELETE FROM document_delete_tokens WHERE user_id=?', (user,))
            ident = db.execute('INSERT INTO private_documents(user_id,name,digest,expires_at) VALUES(?,?,?,?)', (user, name, digest, time.time() + RETENTION_SECONDS)).lastrowid
            db.executemany('INSERT INTO private_document_fts VALUES(?,?,?,?)', ((ident, user, index + 1, text[offset:offset + 1200]) for index, offset in enumerate(range(0, len(text), 1200))))
            return ident

    def list(self, user, chat):
        private(user, chat)
        self.purge()
        with self.connection() as db:
            return [dict(r) for r in db.execute('SELECT id,name,expires_at FROM private_documents WHERE user_id=? ORDER BY id DESC', (user,))]

    def search(self, user, chat, query):
        private(user, chat)
        tokens = re.findall(r'\w+', str(query)[:500], re.UNICODE)[:12]
        if not tokens:
            return []
        match = ' AND '.join('"' + token + '"' for token in tokens)
        self.purge()
        with self.connection() as db:
            return [dict(r) for r in db.execute('''SELECT d.id,d.name,f.fragment,f.body FROM private_document_fts f JOIN private_documents d ON d.id=f.document_id
            WHERE private_document_fts MATCH ? AND d.user_id=? AND f.user_id=? ORDER BY rank LIMIT 5''', (match, user, user))]

    def deletion_token(self, user, chat, message_id):
        private(user, chat)
        token = secrets.token_urlsafe(12)
        with self.connection() as db:
            db.execute('DELETE FROM document_delete_tokens WHERE user_id=? OR expires_at<=?', (user, time.time()))
            db.execute('INSERT INTO document_delete_tokens VALUES(?,?,?,?)', (token, user, message_id, time.time() + 300))
        return token

    def confirm_forget(self, user, chat, message_id, token):
        private(user, chat)
        with self.connection() as db:
            row = db.execute('DELETE FROM document_delete_tokens WHERE token=? AND user_id=? AND message_id=? AND expires_at>? RETURNING token', (token, user, message_id, time.time())).fetchone()
            if not row:
                return False
            db.execute('DELETE FROM private_document_fts WHERE user_id=?', (user,))
            db.execute('DELETE FROM private_documents WHERE user_id=?', (user,))
            db.execute('DELETE FROM document_consent WHERE user_id=?', (user,))
            db.execute('DELETE FROM document_delete_tokens WHERE user_id=?', (user,))
            return True

    def forget(self, user, chat):
        private(user, chat)
        with self.connection() as db:
            db.execute('DELETE FROM private_document_fts WHERE user_id=?', (user,))
            db.execute('DELETE FROM private_documents WHERE user_id=?', (user,))
            db.execute('DELETE FROM document_consent WHERE user_id=?', (user,))
            db.execute('DELETE FROM document_delete_tokens WHERE user_id=?', (user,))
