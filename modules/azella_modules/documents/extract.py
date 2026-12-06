"""Text extraction with page numbers for the knowledge index.

Built-in (no extra dependencies): TXT, Markdown, CSV, HTML, DOCX, XLSX, EML.
Optional: PDF via pypdf (``azella-modules[documents]``); OCR for images via
the ``tesseract`` binary, or for images and scanned PDFs via an external OCR
endpoint (``AZELLA_OCR_ENDPOINT``) that implements the small contract in
docs/modules/knowledge.md.
"""
from __future__ import annotations

import csv
import email
import email.policy
import html.parser
import io
import os
import shutil
import subprocess
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from defusedxml.ElementTree import fromstring as safe_fromstring  # no entity expansion / external entities

MAX_FILE_BYTES = int(os.getenv('AZELLA_MAX_DOCUMENT_BYTES', 50 * 1024 * 1024))
TEXT_EXT = {'.txt', '.md', '.markdown', '.rst', '.log', '.json', '.yaml', '.yml', '.toml', '.ini'}
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.tif', '.tiff', '.bmp', '.webp', '.gif'}
SUPPORTED = TEXT_EXT | IMAGE_EXT | {'.csv', '.tsv', '.html', '.htm', '.docx', '.xlsx', '.pdf', '.eml'}


class ExtractionError(Exception):
    pass


@dataclass
class Page:
    number: int | None
    text: str
    label: str = ''      # sheet name, attachment name...


@dataclass
class Extracted:
    pages: list[Page]
    mime: str
    metadata: dict = field(default_factory=dict)
    ocr: bool = False
    attachments: list[tuple[str, bytes]] = field(default_factory=list)

    @property
    def text(self) -> str:
        return '\n\n'.join(p.text for p in self.pages if p.text)


class _HTMLText(html.parser.HTMLParser):
    SKIP = {'script', 'style', 'noscript', 'template', 'svg'}
    BLOCK = {'p', 'div', 'br', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'section', 'article', 'table'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.title = ''
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag == 'title':
            self._in_title = True
        if tag in self.BLOCK:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == 'title':
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.parts.append(data)


def html_to_text(markup: str) -> tuple[str, str]:
    parser = _HTMLText()
    parser.feed(markup)
    text = ''.join(parser.parts)
    lines = [' '.join(line.split()) for line in text.splitlines()]
    return parser.title.strip(), '\n'.join(line for line in lines if line)


def _decode(data: bytes) -> str:
    for enc in ('utf-8-sig', 'utf-16', 'cp1251', 'latin-1'):
        try:
            text = data.decode(enc)
            if enc == 'utf-16' and not data[:2] in (b'\xff\xfe', b'\xfe\xff'):
                continue
            return text
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', errors='replace')


def _safe_zip(data: bytes) -> zipfile.ZipFile:
    zf = zipfile.ZipFile(io.BytesIO(data))
    if sum(i.file_size for i in zf.infolist()) > 20 * MAX_FILE_BYTES:
        raise ExtractionError('Archive expands too much')
    return zf


W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
S = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'


def _docx(data: bytes) -> list[Page]:
    with _safe_zip(data) as zf:
        root = safe_fromstring(zf.read('word/document.xml'))
    pages, current, number = [], [], 1
    for para in root.iter(W + 'p'):
        text = ''
        for node in para.iter():
            if node.tag == W + 't' and node.text:
                text += node.text
            elif node.tag == W + 'tab':
                text += '\t'
            elif node.tag == W + 'br' and node.get(W + 'type') == 'page':
                pages.append(Page(number, '\n'.join(current).strip()))
                current, number = [], number + 1
            elif node.tag == W + 'lastRenderedPageBreak' and current:
                pages.append(Page(number, '\n'.join(current).strip()))
                current, number = [], number + 1
        current.append(text)
    pages.append(Page(number, '\n'.join(current).strip()))
    return [p for p in pages if p.text]


def _xlsx(data: bytes) -> list[Page]:
    with _safe_zip(data) as zf:
        shared: list[str] = []
        if 'xl/sharedStrings.xml' in zf.namelist():
            for si in safe_fromstring(zf.read('xl/sharedStrings.xml')).iter(S + 'si'):
                shared.append(''.join(t.text or '' for t in si.iter(S + 't')))
        names = {}
        rels = {}
        if 'xl/workbook.xml' in zf.namelist():
            wb = safe_fromstring(zf.read('xl/workbook.xml'))
            for sheet in wb.iter(S + 'sheet'):
                rid = sheet.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                names[rid] = sheet.get('name')
        if 'xl/_rels/workbook.xml.rels' in zf.namelist():
            for rel in safe_fromstring(zf.read('xl/_rels/workbook.xml.rels')):
                rels['xl/' + rel.get('Target', '').lstrip('/').removeprefix('xl/')] = names.get(rel.get('Id'), '')
        pages = []
        sheets = sorted(n for n in zf.namelist() if n.startswith('xl/worksheets/sheet') and n.endswith('.xml'))
        for index, name in enumerate(sheets, 1):
            rows = []
            for row in safe_fromstring(zf.read(name)).iter(S + 'row'):
                cells = []
                for c in row.iter(S + 'c'):
                    v = c.find(S + 'v')
                    if c.get('t') == 's' and v is not None and v.text is not None:
                        cells.append(shared[int(v.text)] if int(v.text) < len(shared) else '')
                    elif c.get('t') == 'inlineStr':
                        cells.append(''.join(t.text or '' for t in c.iter(S + 't')))
                    else:
                        cells.append(v.text if v is not None and v.text else '')
                if any(cells):
                    rows.append(' | '.join(cells))
            pages.append(Page(index, '\n'.join(rows), label=rels.get(name, f'Sheet{index}')))
        return [p for p in pages if p.text]


def _pdf(data: bytes) -> list[Page]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ExtractionError('Install azella-modules[documents] (pypdf) to index PDF files') from exc
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt('')
        except Exception as exc:
            raise ExtractionError('PDF is password-protected') from exc
    return [Page(i, (page.extract_text() or '').strip()) for i, page in enumerate(reader.pages, 1)]


def ocr_available() -> bool:
    return bool(shutil.which(os.getenv('AZELLA_TESSERACT', 'tesseract'))) or bool(os.getenv('AZELLA_OCR_ENDPOINT'))


def _ocr_image(data: bytes, languages: str | None = None) -> str:
    binary = shutil.which(os.getenv('AZELLA_TESSERACT', 'tesseract'))
    if not binary:
        raise ExtractionError('OCR is not installed (install tesseract-ocr or set AZELLA_OCR_ENDPOINT)')
    langs = languages or os.getenv('AZELLA_OCR_LANGUAGES', 'eng')
    try:
        result = subprocess.run([binary, 'stdin', 'stdout', '-l', langs], input=data, capture_output=True,
                                timeout=int(os.getenv('AZELLA_OCR_TIMEOUT', 120)), check=False)
    except subprocess.TimeoutExpired as exc:
        raise ExtractionError('OCR timed out') from exc
    if result.returncode != 0:
        raise ExtractionError('OCR failed: ' + result.stderr.decode(errors='replace')[:200])
    return result.stdout.decode(errors='replace').strip()


def _eml(data: bytes) -> Extracted:
    msg = email.message_from_bytes(data, policy=email.policy.default)
    body = msg.get_body(preferencelist=('plain', 'html'))
    text = ''
    if body is not None:
        content = body.get_content()
        text = html_to_text(content)[1] if body.get_content_type() == 'text/html' else content
    header = f"From: {msg.get('from', '')}\nTo: {msg.get('to', '')}\nDate: {msg.get('date', '')}\nSubject: {msg.get('subject', '')}"
    attachments = []
    for part in msg.iter_attachments():
        name = part.get_filename() or 'attachment'
        payload = part.get_payload(decode=True) or b''
        if payload and len(payload) <= MAX_FILE_BYTES:
            attachments.append((name, payload))
    return Extracted([Page(None, header + '\n\n' + text.strip())], 'message/rfc822',
                     {'subject': str(msg.get('subject', '')), 'from': str(msg.get('from', '')), 'date': str(msg.get('date', ''))},
                     attachments=attachments)


def extract_bytes(name: str, data: bytes, *, ocr: bool = True) -> Extracted:
    if len(data) > MAX_FILE_BYTES:
        raise ExtractionError(f'File is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB')
    ext = Path(name).suffix.lower()
    if ext in TEXT_EXT:
        return Extracted([Page(None, _decode(data))], 'text/markdown' if ext in ('.md', '.markdown') else 'text/plain')
    if ext in ('.csv', '.tsv'):
        text = _decode(data)
        rows = list(csv.reader(io.StringIO(text), delimiter='\t' if ext == '.tsv' else ','))
        return Extracted([Page(None, '\n'.join(' | '.join(r) for r in rows))], 'text/csv', {'rows': len(rows)})
    if ext in ('.html', '.htm'):
        title, text = html_to_text(_decode(data))
        return Extracted([Page(None, text)], 'text/html', {'title': title})
    if ext in ('.docx', '.xlsx'):
        try:
            if ext == '.docx':
                return Extracted(_docx(data), 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
            return Extracted(_xlsx(data), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except (zipfile.BadZipFile, KeyError, ET.ParseError, ValueError) as exc:  # defusedxml errors are ValueErrors
            raise ExtractionError(f'Damaged or unsafe {ext} file ({type(exc).__name__})') from exc
    if ext == '.eml':
        return _eml(data)
    if ext == '.pdf':
        pages = _pdf(data)
        if ocr and pages and not any(p.text for p in pages):
            remote = _remote_ocr(name, data)
            if remote is not None:
                return remote
            raise ExtractionError('PDF has no text layer; it looks scanned. Set AZELLA_OCR_ENDPOINT to OCR scanned PDFs.')
        return Extracted(pages, 'application/pdf', {'pages': len(pages)})
    if ext in IMAGE_EXT:
        if not ocr:
            raise ExtractionError('OCR is disabled')
        remote = _remote_ocr(name, data)
        if remote is not None:
            return remote
        return Extracted([Page(1, _ocr_image(data))], 'image/' + ext.lstrip('.'), ocr=True)
    raise ExtractionError(f'Unsupported file type {ext or "(none)"}')


def _remote_ocr(name: str, data: bytes) -> Extracted | None:
    """POST the file to the owner's OCR endpoint; expects {"pages":[{"page":n,"text":...}]}.

    Nothing is uploaded unless ``AZELLA_OCR_ENDPOINT`` is set. The endpoint
    should be on the owner's private network.
    """
    url = os.getenv('AZELLA_OCR_ENDPOINT', '')
    token = os.getenv('AZELLA_OCR_TOKEN', '')
    if not url:
        return None
    import httpx
    try:
        response = httpx.post(url, files={'file': (name, data)},
                              headers={'Authorization': f'Bearer {token}'} if token else {}, timeout=300)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ExtractionError(f'OCR endpoint failed: {type(exc).__name__}') from exc
    pages = [Page(p.get('page'), p.get('text', '')) for p in body.get('pages', [])]
    return Extracted(pages, body.get('mime', 'application/octet-stream'), {'source': 'ocr-endpoint'}, ocr=True)


def extract_file(path: Path, *, ocr: bool = True) -> Extracted:
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ExtractionError(f'File is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB')
    return extract_bytes(path.name, path.read_bytes(), ocr=ocr)
