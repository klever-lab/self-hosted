"""Kobo-friendly on-demand book request UI, server-side resolver, and EPUB validator."""

from __future__ import annotations

import hashlib
import hmac
from html import escape
from html.parser import HTMLParser
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
from urllib.parse import parse_qs, quote, quote_plus, unquote
from xml.etree import ElementTree
import zipfile

import requests

from althub_api import AltHub, AltHubError

REQUESTS_PREFIX = 'requests/'
REQUEST_ID_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{7,63}$')
ACTIVE_STATUSES = frozenset({'queued', 'searching', 'downloading', 'importing'})
VALID_STATUSES = ACTIVE_STATUSES | frozenset({'ready', 'paused'})
MAX_BOOK_BYTES = 200 * 1024 * 1024
MAX_FORM_BODY_BYTES = 16 * 1024
MAX_FIELD_LEN = 200
MAX_RECENT_REQUESTS = 25
TOP_CANDIDATE_INSPECT_LIMIT = 3

OPEN_LIBRARY_URL = 'https://openlibrary.org/search.json'
OPEN_LIBRARY_TIMEOUT = (5, 10)

CSP_HEADER = (
    "default-src 'none'; "
    "style-src 'self'; "
    "img-src 'self'; "
    "form-action 'self'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)

ALLOWED_FONT_OBFUSCATION = frozenset({
    'http://ns.adobe.com/pdf/enc#RC',
    'http://www.idpf.org/2008/embedding',
})
FONT_SUFFIXES = frozenset({'.ttf', '.otf', '.woff', '.woff2', '.eot'})

UNWANTED_RELEASE_PATTERNS = (
    ('sample', re.compile(r'\b(?:sample|excerpt|preview)\b', re.I)),
    ('summary', re.compile(r'\b(?:summary|summaries|study\s+guide|sparknotes|cliffsnotes|cliffnotes|workbook|companion|book\s+review|trivia|quiz|analysis)\b', re.I)),
    ('audiobook', re.compile(r'\b(?:audiobook|unabridged\s+audio|narrated\s+by|mp3|m4b)\b', re.I)),
    ('comics', re.compile(r'\b(?:cbz|cbr)\b', re.I)),
    ('collection', re.compile(r'\b(?:box\s*set|boxed\s+set|omnibus|complete\s+series|trilogy|books?\s+1\s*[-–]\s*\d+)\b', re.I)),
)

NON_ENGLISH_PATTERNS = (
    ('french', re.compile(r'(?:\[(?:fr|fre|fra)\]|\((?:french|français|francais)\)|\b(?:french|français|francais|edition\s+francaise)\b)', re.I)),
    ('spanish', re.compile(r'(?:\[(?:es|spa)\]|\((?:spanish|español|espanol)\)|\b(?:spanish|español|espanol)\b)', re.I)),
    ('german', re.compile(r'(?:\[(?:de|ger|deu)\]|\((?:german|deutsch)\)|\b(?:german|deutsch)\b)', re.I)),
    ('italian', re.compile(r'(?:\[(?:it|ita)\]|\((?:italian|italiano)\)|\b(?:italian|italiano)\b)', re.I)),
    ('portuguese', re.compile(r'(?:\[(?:pt|por)\]|\((?:portuguese|português|portugues)\)|\b(?:portuguese|português|portugues)\b)', re.I)),
    ('dutch', re.compile(r'(?:\[(?:nl|dut|nld)\]|\((?:dutch|nederlands)\)|\b(?:dutch|nederlands)\b)', re.I)),
    ('polish', re.compile(r'(?:\[(?:pl|pol)\]|\((?:polish|polski)\)|\b(?:polish|polski)\b)', re.I)),
    ('russian', re.compile(r'(?:\[(?:ru|rus)\]|\((?:russian)\)|\brussian\b)', re.I)),
    ('japanese', re.compile(r'(?:\[(?:jp|ja|jpn)\]|\((?:japanese)\)|\bjapanese\b)', re.I)),
    ('chinese', re.compile(r'(?:\[(?:zh|chi|zho)\]|\((?:chinese)\)|\bchinese\b)', re.I)),
    ('korean', re.compile(r'(?:\[(?:ko|kor)\]|\((?:korean)\)|\bkorean\b)', re.I)),
)

RELEASE_NOISE_TAGS = re.compile(
    r'\b(?:epub|kepub|retail|mobi|azw3|azw|pdf|fb2|ebook|v\d+(?:\.\d+)?|fixed|unabridged|converted|calibre|scan|ocr|clean)\b',
    re.I,
)

REQUEST_CSS = """\
:root {
  --canvas: #ecefec;
  --surface: #f7f8f5;
  --surface-raised: #ffffff;
  --ink: #172027;
  --ink-strong: #0a0d0f;
  --muted: #536168;
  --faint: #778287;
  --line: #c8d1d0;
  --line-strong: #9dacab;
  --action-primary: #d5dcdb;
  --action-primary-hover: #c5cfce;
  --focus: #005fcc;
  --good: #1d6846;
  --good-soft: rgba(29, 104, 70, 0.12);
  --caution: #805600;
  --caution-soft: rgba(128, 86, 0, 0.12);
  --danger: #9a332f;
  --danger-soft: rgba(154, 51, 47, 0.12);
  --ui: "IBM Plex Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --mono: "IBM Plex Mono", Consolas, monospace;
  --radius: 6px;
  --radius-sm: 4px;
  --radius-pill: 9999px;
}

@media (prefers-color-scheme: dark) {
  :root {
    --canvas: #080b0d;
    --surface: #11171b;
    --surface-raised: #151d21;
    --ink: #dbe3e6;
    --ink-strong: #f3f6f5;
    --muted: #849094;
    --faint: #566166;
    --line: #263137;
    --line-strong: #3a4a51;
    --action-primary: #26343a;
    --action-primary-hover: #314249;
    --focus: #9cc8ff;
    --good: #79c99e;
    --good-soft: rgba(121, 201, 158, 0.14);
    --caution: #d6ad63;
    --caution-soft: rgba(214, 173, 99, 0.14);
    --danger: #df7e78;
    --danger-soft: rgba(223, 126, 120, 0.14);
  }
}

*, *::before, *::after {
  box-sizing: border-box;
  margin: 0;
  padding: 0;
}

html {
  background: var(--canvas);
  min-height: 100%;
}

body {
  font-family: var(--ui);
  font-size: 15px;
  line-height: 1.5;
  color: var(--ink);
  background: var(--canvas);
  min-width: 0;
}

button, input {
  font: inherit;
  color: inherit;
}

:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 2px;
}

.page {
  width: 100%;
  max-width: 640px;
  margin: 0 auto;
  padding: 20px 16px 40px;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 24px;
}

.page-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.page-title {
  font-size: 22px;
  font-weight: 600;
  line-height: 1.25;
  color: var(--ink-strong);
}

.header-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.callout {
  font-size: 13.5px;
  line-height: 1.5;
  padding: 14px 16px;
  border: 1px solid transparent;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.callout-label {
  font-weight: 600;
  margin-right: 6px;
}

.callout-info {
  background: var(--surface-raised);
  border-radius: var(--radius);
}

.callout-good {
  background: var(--good-soft);
  border-radius: var(--radius);
}

.callout-caution {
  background: var(--caution-soft);
  border-radius: var(--radius-sm);
}

.callout-danger {
  background: var(--danger-soft);
  border-radius: 0;
}

.request-form {
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-width: 0;
}

.form-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
  width: 100%;
}

.form-label {
  font-size: 13.5px;
  font-weight: 500;
  color: var(--ink-strong);
  display: flex;
  align-items: baseline;
  gap: 6px;
}

.label-note {
  font-size: 12px;
  font-weight: 400;
  color: var(--muted);
}

.input-field {
  width: 100%;
  min-width: 0;
  min-height: 44px;
  padding: 9px 12px;
  font-size: 15px;
  background: var(--surface-raised);
  color: var(--ink-strong);
  border: 1px solid var(--line-strong);
  border-radius: var(--radius);
}

.input-field::placeholder {
  color: var(--faint);
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 44px;
  padding: 9px 16px;
  font-size: 14px;
  font-weight: 500;
  line-height: 1.1;
  border-radius: var(--radius);
  border: 1px solid transparent;
  text-decoration: none;
  cursor: pointer;
  white-space: nowrap;
}

.btn-primary {
  background: var(--action-primary);
  color: var(--ink-strong);
  font-weight: 600;
  border-color: var(--line-strong);
  width: 100%;
}

.btn-primary:hover {
  background: var(--action-primary-hover);
}

.btn-secondary {
  background: var(--surface);
  color: var(--ink-strong);
  border-color: var(--line-strong);
}

.btn-secondary:hover {
  background: var(--surface-raised);
}

.btn-quiet {
  background: transparent;
  color: var(--muted);
  border-color: var(--line);
}

.btn-quiet:hover {
  color: var(--ink-strong);
  background: var(--surface-raised);
}

.btn-compact {
  min-height: 36px;
  padding: 7px 12px;
  font-size: 13.5px;
}

.section-heading {
  font-size: 16px;
  font-weight: 600;
  color: var(--ink-strong);
  margin-bottom: 12px;
}

.record-list {
  list-style: none;
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.record-row {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px 0;
  border-bottom: 1px solid var(--line);
  min-width: 0;
}

.record-row:first-child {
  border-top: 1px solid var(--line);
}

.record-top {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px 12px;
  min-width: 0;
}

.record-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--ink-strong);
  overflow-wrap: anywhere;
}

.record-author {
  font-weight: 400;
  color: var(--muted);
}

.badge {
  display: inline-flex;
  align-items: center;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.2;
  padding: 3px 8px;
  border: 1px solid transparent;
  white-space: nowrap;
}

.badge-nominal {
  background: var(--surface-raised);
  color: var(--muted);
  border-color: var(--line);
  border-radius: var(--radius-pill);
}

.badge-good {
  background: var(--good-soft);
  color: var(--good);
  border-radius: var(--radius-pill);
}

.badge-danger {
  background: var(--danger-soft);
  color: var(--danger);
  border-radius: 0;
}

.record-detail {
  font-size: 13.5px;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.record-error {
  font-size: 13.5px;
  color: var(--danger);
  overflow-wrap: anywhere;
}

.candidate-list {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-left: 10px;
  border-left: 2px solid var(--line-strong);
  font-family: var(--mono);
  font-size: 12px;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.record-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 2px;
}

.inline-form {
  display: inline-flex;
}

.empty-state {
  font-size: 14px;
  color: var(--muted);
  padding: 8px 0;
}
"""


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self._skip_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ('script', 'style'):
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in ('script', 'style') and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth == 0 and data:
            self.parts.append(data)


def sanitize_text(raw, *, extra_secrets=(), max_len=200, default=''):
    text = re.sub(r'[\r\n\t\x00-\x1f\x7f]+', ' ', str(raw or '')).strip()
    for secret in extra_secrets:
        if not secret:
            continue
        for variant in (secret, quote(secret, safe=''), quote_plus(secret)):
            if variant:
                text = text.replace(variant, '[redacted]')
    text = re.sub(r"https?://[^\s<>\"']+", '[private URL]', text)
    text = text[:max_len].strip()
    return text or default


def normalize_text(value):
    text = unicodedata.normalize('NFKC', str(value or ''))
    text = text.replace('&', ' and ').casefold()
    text = re.sub(r'[^\w\s]', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def normalized_request_key(title, author=''):
    return f'{normalize_text(title)}|{normalize_text(author)}'


def utc_now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def new_request_id():
    return time.strftime('%Y%m%dt%H%M%Sz', time.gmtime()).lower() + '-' + secrets.token_hex(4)


def _request_key(request_id):
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        raise ValueError('Invalid request ID')
    return f'{REQUESTS_PREFIX}{request_id}.json'


def load_request(storage, request_id):
    key = _request_key(request_id)
    body = storage.get_text(key, max_time=15)
    if body is None:
        return None
    try:
        record = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict) or record.get('id') != request_id:
        return None
    return record


def save_request(storage, record):
    request_id = record.get('id', '')
    key = _request_key(request_id)
    status = record.get('status', '')
    if status not in VALID_STATUSES:
        raise ValueError(f'Invalid request status: {status}')
    now = utc_now_iso()
    clean = {
        'id': request_id,
        'title': sanitize_text(record.get('title', ''), max_len=MAX_FIELD_LEN),
        'author': sanitize_text(record.get('author', ''), max_len=MAX_FIELD_LEN),
        'normalized_key': str(record.get('normalized_key') or normalized_request_key(
            record.get('title', ''), record.get('author', ''))),
        'status': status,
        'status_detail': sanitize_text(record.get('status_detail', ''), max_len=MAX_FIELD_LEN),
        'error': sanitize_text(record.get('error', ''), max_len=MAX_FIELD_LEN),
        'candidates': [
            {
                'id': str(item.get('id', ''))[:32],
                'title': sanitize_text(item.get('title', ''), max_len=140),
                'size_bytes': int(item.get('size_bytes') or 0),
                'reason': sanitize_text(item.get('reason', ''), max_len=120),
            }
            for item in (record.get('candidates') or [])[:5]
            if isinstance(item, dict)
        ],
        'resolved_title': sanitize_text(record.get('resolved_title', ''), max_len=MAX_FIELD_LEN),
        'resolved_author': sanitize_text(record.get('resolved_author', ''), max_len=MAX_FIELD_LEN),
        'resolved_year': record.get('resolved_year'),
        'release_id': str(record.get('release_id') or '')[:32],
        'release_title': sanitize_text(record.get('release_title', ''), max_len=MAX_FIELD_LEN),
        'nzo_id': str(record.get('nzo_id') or '')[:64],
        'sha256': [str(digest) for digest in (record.get('sha256') or []) if re.fullmatch(r'[0-9a-f]{64}', str(digest))],
        'files': {
            str(k): sanitize_text(v, max_len=160)
            for k, v in (record.get('files') or {}).items()
            if re.fullmatch(r'[0-9a-f]{64}', str(k))
        },
        'book_ids': [int(bid) for bid in (record.get('book_ids') or []) if isinstance(bid, int)],
        'created_at': str(record.get('created_at') or now),
        'updated_at': now,
    }
    payload = (json.dumps(clean, sort_keys=True) + '\n').encode('utf-8')
    storage.put_bytes(key, payload, content_type='application/json', max_time=15)
    return clean


def delete_request(storage, request_id):
    storage.delete(_request_key(request_id), max_time=15)


def list_requests(storage, *, limit=MAX_RECENT_REQUESTS):
    records = []
    for key in storage.objects(REQUESTS_PREFIX):
        if not key.startswith(REQUESTS_PREFIX) or not key.endswith('.json'):
            continue
        stem = key.removeprefix(REQUESTS_PREFIX).removesuffix('.json')
        if not REQUEST_ID_RE.fullmatch(stem):
            continue
        record = load_request(storage, stem)
        if record is not None:
            records.append(record)
    records.sort(key=lambda item: (str(item.get('created_at', '')), str(item.get('id', ''))), reverse=True)
    if limit is not None:
        return records[:limit]
    return records


def has_active_requests(storage, *, statuses=ACTIVE_STATUSES):
    keys = [
        key for key in storage.objects(REQUESTS_PREFIX)
        if key.startswith(REQUESTS_PREFIX) and key.endswith('.json')
    ]
    if not keys:
        return False
    for key in keys:
        stem = key.removeprefix(REQUESTS_PREFIX).removesuffix('.json')
        if not REQUEST_ID_RE.fullmatch(stem):
            continue
        record = load_request(storage, stem)
        if record and record.get('status') in statuses:
            return True
    return False


def _zip_member_lookup(archive):
    by_norm = {}
    for name in archive.namelist():
        norm = posixpath.normpath(name.lstrip('/'))
        by_norm[norm] = name
        by_norm.setdefault(norm.lower(), name)
    return by_norm


def _check_encryption_xml(raw_xml):
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError as exc:
        raise ValueError('EPUB contains unreadable encryption metadata') from exc
    for encrypted in root.findall('.//{http://www.w3.org/2001/04/xmlenc#}EncryptedData'):
        method = encrypted.find('{http://www.w3.org/2001/04/xmlenc#}EncryptionMethod')
        algorithm = method.get('Algorithm', '') if method is not None else ''
        cipher_ref = encrypted.find('.//{http://www.w3.org/2001/04/xmlenc#}CipherReference')
        uri = unquote(cipher_ref.get('URI', '') if cipher_ref is not None else '')
        suffix = Path(uri.split('?', 1)[0]).suffix.lower()
        if algorithm in ALLOWED_FONT_OBFUSCATION and suffix in FONT_SUFFIXES:
            continue
        raise ValueError('EPUB is DRM-encrypted and cannot be read on Kobo')


def validate_epub_readability(path):
    """Validate that an EPUB/KEPUB is a non-corrupt, DRM-free archive with readable chapters."""
    file = Path(path)
    if not file.is_file():
        raise ValueError('EPUB file is missing')
    size = file.stat().st_size
    if not 0 < size <= MAX_BOOK_BYTES:
        raise ValueError('EPUB is empty or exceeds the 200 MiB limit')
    suffix = file.suffix.lower()
    if suffix not in ('.epub', '.kepub'):
        raise ValueError('Book file is not an EPUB or KEPUB')
    try:
        with zipfile.ZipFile(file) as archive:
            members = _zip_member_lookup(archive)
            if 'mimetype' not in members or archive.read(members['mimetype']).strip() != b'application/epub+zip':
                raise ValueError('EPUB has missing or invalid mimetype')
            if archive.testzip() is not None:
                raise ValueError('EPUB contains a corrupt ZIP member')
            if 'meta-inf/rights.xml' in members:
                raise ValueError('EPUB contains DRM rights metadata')
            if 'meta-inf/encryption.xml' in members:
                _check_encryption_xml(archive.read(members['meta-inf/encryption.xml']))
            if 'meta-inf/container.xml' not in members:
                raise ValueError('EPUB is missing META-INF/container.xml')
            try:
                container = ElementTree.fromstring(archive.read(members['meta-inf/container.xml']))
            except ElementTree.ParseError as exc:
                raise ValueError('EPUB container.xml is malformed') from exc
            rootfile = container.find('.//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile')
            if rootfile is None or not rootfile.get('full-path'):
                raise ValueError('EPUB has no package document')
            opf_path = posixpath.normpath(unquote(rootfile.attrib['full-path']).lstrip('/'))
            opf_member = members.get(opf_path) or members.get(opf_path.lower())
            if not opf_member:
                raise ValueError('EPUB package document is missing from archive')
            try:
                package = ElementTree.fromstring(archive.read(opf_member))
            except ElementTree.ParseError as exc:
                raise ValueError('EPUB package OPF is malformed') from exc

            opf_dir = posixpath.dirname(opf_path)
            manifest = {}
            for item in package.findall('.//{http://www.idpf.org/2007/opf}item'):
                item_id = item.get('id', '')
                href = item.get('href', '')
                media_type = item.get('media-type', '')
                if item_id and href:
                    resolved = posixpath.normpath(posixpath.join(opf_dir, unquote(href))).lstrip('/')
                    manifest[item_id] = (resolved, media_type)

            chapter_paths = []
            for itemref in package.findall('.//{http://www.idpf.org/2007/opf}itemref'):
                ref_id = itemref.get('idref', '')
                if ref_id not in manifest:
                    continue
                resolved, media_type = manifest[ref_id]
                if (media_type in ('application/xhtml+xml', 'text/html')
                        or Path(resolved).suffix.lower() in ('.xhtml', '.html', '.htm')):
                    chapter_paths.append(resolved)
            if not chapter_paths:
                chapter_paths = [
                    resolved for resolved, media_type in manifest.values()
                    if media_type in ('application/xhtml+xml', 'text/html')
                    or Path(resolved).suffix.lower() in ('.xhtml', '.html', '.htm')
                ]
            if not chapter_paths:
                raise ValueError('EPUB contains no XHTML or HTML chapter files')

            total_word_chars = 0
            checked_chapters = 0
            for chapter in chapter_paths[:25]:
                member = members.get(chapter) or members.get(chapter.lower())
                if not member:
                    continue
                raw = archive.read(member)
                if b'\x00' in raw:
                    raise ValueError('EPUB chapter contains binary or encrypted content')
                try:
                    decoded = raw.decode('utf-8')
                except UnicodeDecodeError as exc:
                    raise ValueError('EPUB chapter text is not readable UTF-8') from exc
                extractor = _TextExtractor()
                extractor.feed(decoded)
                extractor.close()
                text = ' '.join(extractor.parts)
                total_word_chars += sum(1 for ch in text if ch.isalnum())
                checked_chapters += 1
            if checked_chapters == 0 or total_word_chars < 20:
                raise ValueError('EPUB has no readable chapter text')
    except zipfile.BadZipFile as exc:
        raise ValueError('Downloaded book is not a valid ZIP/EPUB archive') from exc


def _author_matches(expected_author, candidate_authors):
    expected_tokens = [tok for tok in normalize_text(expected_author).split() if len(tok) > 1]
    if not expected_tokens:
        return True
    for candidate in candidate_authors:
        cand_norm = normalize_text(candidate)
        if not cand_norm:
            continue
        if cand_norm == normalize_text(expected_author):
            return True
        cand_tokens = set(cand_norm.split())
        if all(token in cand_tokens for token in expected_tokens):
            return True
    return False


def _library_has_directories(books_dir):
    return any(entry.is_dir() for entry in books_dir.iterdir())


def _resolve_calibre_book_file(books_dir, book_path, data_name, fmt):
    book_dir = books_dir / book_path if book_path else books_dir
    if not book_dir.exists():
        return None
    ext = fmt.lower()
    candidates = [book_dir / f'{data_name}.{ext}']
    if ext == 'kepub':
        candidates.append(book_dir / f'{data_name}.kepub.epub')
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_relative_to(books_dir.resolve()) and resolved.is_file():
            return resolved
    return None


def find_library_match(books_dir, title, author=''):
    """Check Calibre-Web's read-only metadata.db for a readable matching EPUB/KEPUB."""
    books_path = Path(books_dir)
    metadata_db = books_path / 'metadata.db'
    norm_title = normalize_text(title)
    if not norm_title or not metadata_db.is_file():
        return None
    conn = None
    try:
        conn = sqlite3.connect(f'file:{metadata_db}?mode=ro', uri=True, timeout=5.0)
        rows = conn.execute(
            "SELECT b.id, b.title, b.path, UPPER(d.format), d.name, d.uncompressed_size "
            "FROM books b JOIN data d ON d.book = b.id "
            "WHERE UPPER(d.format) IN ('EPUB', 'KEPUB') AND d.uncompressed_size > 0"
        ).fetchall()
        author_rows = conn.execute(
            'SELECT l.book, a.name FROM books_authors_link l JOIN authors a ON a.id = l.author'
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()

    authors_by_book = {}
    for book_id, author_name in author_rows:
        authors_by_book.setdefault(book_id, []).append(author_name)

    has_dirs = _library_has_directories(books_path)
    for book_id, row_title, book_path, fmt, data_name, _ in rows:
        if normalize_text(row_title) != norm_title:
            continue
        book_authors = authors_by_book.get(book_id, [])
        if author and not _author_matches(author, book_authors):
            continue
        if book_path or has_dirs:
            book_file = _resolve_calibre_book_file(books_path, book_path, data_name, fmt)
            if book_file is None:
                continue
            try:
                validate_epub_readability(book_file)
            except ValueError:
                continue
        return {
            'book_id': int(book_id),
            'title': row_title,
            'authors': book_authors,
            'format': fmt,
        }
    return None


def _is_unwanted_title(candidate_title, requested_title):
    req_norm = normalize_text(requested_title)
    for name, pattern in UNWANTED_RELEASE_PATTERNS:
        if pattern.search(candidate_title) and not pattern.search(req_norm):
            return name
    return None


def _is_non_english(candidate_title, requested_title):
    req_norm = normalize_text(requested_title)
    for lang, pattern in NON_ENGLISH_PATTERNS:
        if pattern.search(candidate_title) and not re.search(rf'\b{lang}\b', req_norm, re.I):
            return lang
    return None


def resolve_open_library(title, author='', *, session=None):
    """Resolve canonical English title, author, and publication year via Open Library."""
    fallback = {
        'title': title.strip(),
        'author': author.strip(),
        'year': None,
        'ambiguous': False,
        'candidates': [],
        'source': 'fallback',
    }
    params = {
        'title': title.strip(),
        'limit': '10',
        'fields': 'title,author_name,first_publish_year,language,edition_count',
    }
    if author.strip():
        params['author'] = author.strip()
    own_session = session is None
    client = session or requests.Session()
    try:
        response = client.get(OPEN_LIBRARY_URL, params=params, timeout=OPEN_LIBRARY_TIMEOUT)
        if response.status_code != 200:
            return fallback
        payload = response.json()
    except (requests.RequestException, ValueError):
        return fallback
    finally:
        if own_session:
            client.close()

    docs = payload.get('docs') if isinstance(payload, dict) else None
    if not isinstance(docs, list) or not docs:
        return fallback

    norm_req_title = normalize_text(title)
    scored = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        doc_title = str(doc.get('title') or '').strip()
        if not doc_title:
            continue
        if _is_unwanted_title(doc_title, title):
            continue
        langs = doc.get('language') or []
        if isinstance(langs, list) and langs and 'eng' not in langs:
            continue
        doc_authors = [str(name).strip() for name in (doc.get('author_name') or []) if str(name).strip()]
        if author.strip() and not _author_matches(author, doc_authors):
            continue
        norm_doc_title = normalize_text(doc_title)
        exact_title = norm_doc_title == norm_req_title
        if not exact_title:
            # Allow subtitle match only when main title before colon/dash matches
            main_part = normalize_text(re.split(r'[:–—]', doc_title, maxsplit=1)[0])
            if main_part != norm_req_title:
                continue
        editions = int(doc.get('edition_count') or 0)
        year = doc.get('first_publish_year')
        year_int = int(year) if isinstance(year, int) or (isinstance(year, str) and year.isdigit()) else None
        score = (1000 if exact_title else 500) + min(editions, 400)
        scored.append({
            'score': score,
            'editions': editions,
            'title': doc_title,
            'author': doc_authors[0] if doc_authors else author.strip(),
            'all_authors': doc_authors,
            'year': year_int,
        })

    if not scored:
        return fallback

    scored.sort(key=lambda item: (item['score'], item['editions']), reverse=True)
    # Check ambiguity when no author was provided and multiple distinct authors match
    if not author.strip():
        by_author = []
        seen_authors = set()
        for item in scored:
            auth_key = normalize_text(item['author'])
            if auth_key and auth_key not in seen_authors:
                seen_authors.add(auth_key)
                by_author.append(item)
        if len(by_author) >= 2:
            first, second = by_author[0], by_author[1]
            if second['editions'] >= 5 and first['editions'] < second['editions'] * 3:
                return {
                    'title': title.strip(),
                    'author': '',
                    'year': None,
                    'ambiguous': True,
                    'candidates': [
                        {
                            'id': '',
                            'title': f"{item['title']} — {item['author']}" + (f" ({item['year']})" if item['year'] else ''),
                            'size_bytes': 0,
                            'reason': f"{item['editions']} editions on Open Library",
                        }
                        for item in by_author[:4]
                    ],
                    'source': 'openlibrary',
                }

    best = scored[0]
    return {
        'title': best['title'],
        'author': best['author'] or author.strip(),
        'year': best['year'],
        'ambiguous': False,
        'candidates': [],
        'source': 'openlibrary',
    }


def _strip_release_metadata(raw_title):
    cleaned = re.sub(r'\[[^\]]*\]|\([^)]*\)', ' ', raw_title)
    cleaned = re.sub(r'\.(?:epub|kepub|mobi|azw3|azw|pdf|fb2)\b', ' ', cleaned, flags=re.I)
    cleaned = RELEASE_NOISE_TAGS.sub(' ', cleaned)
    cleaned = re.sub(r'\b(?:19|20)\d{2}\b', ' ', cleaned)
    return re.sub(r'\s+', ' ', cleaned).strip(' -._')


def _candidate_title_and_author_match(release_title, target_title, target_author):
    """Check whether a release title matches the requested book without matching sequels."""
    norm_target = normalize_text(target_title)
    if not norm_target:
        return False, 0
    stripped = _strip_release_metadata(release_title)
    segments = [seg.strip() for seg in re.split(r'\s+-\s+|\s+by\s+', stripped, flags=re.I) if seg.strip()]
    norm_segments = [normalize_text(seg) for seg in segments if normalize_text(seg)]
    norm_full = normalize_text(stripped)

    author_tokens = [tok for tok in normalize_text(target_author).split() if len(tok) > 1]
    surname = author_tokens[-1] if author_tokens else ''
    has_author = bool(surname and re.search(rf'\b{re.escape(surname)}\b', norm_full))

    exact_segment = any(seg == norm_target for seg in norm_segments)
    subtitle_segment = any(
        normalize_text(re.split(r'[:–—]', seg, maxsplit=1)[0]) == norm_target
        for seg in segments
    )
    if exact_segment:
        title_score = 120
    elif subtitle_segment:
        title_score = 90
    elif norm_full == norm_target:
        title_score = 120
    elif author_tokens:
        # Handle "Author Title" without dash separator (e.g. "Frank Herbert Dune")
        remainder = norm_full
        for tok in author_tokens:
            remainder = re.sub(rf'\b{re.escape(tok)}\b', ' ', remainder)
        remainder = re.sub(r'\s+', ' ', remainder).strip()
        if remainder == norm_target:
            title_score = 100
        else:
            return False, 0
    else:
        return False, 0

    if target_author:
        # Reject if release clearly specifies an unrelated author in "Author - Title" format
        other_segments = [seg for seg in norm_segments if seg != norm_target]
        if other_segments and not has_author:
            # Check if other segment contains at least surname; if not, it names a different author
            return False, 0

    score = title_score
    if has_author:
        score += 80
    if re.search(r'\bkepub\b|\bepub\b', release_title, re.I):
        score += 30
    if re.search(r'\bretail\b', release_title, re.I):
        score += 15
    if re.search(r'\bpdf\b', release_title, re.I) and not re.search(r'\bepub\b|\bkepub\b', release_title, re.I):
        score -= 25
    return True, score


def _infer_release_author(release_title, target_title):
    stripped = _strip_release_metadata(release_title)
    norm_target = normalize_text(target_title)
    segments = [seg.strip() for seg in re.split(r'\s+-\s+|\s+by\s+', stripped, flags=re.I) if seg.strip()]
    others = [normalize_text(seg) for seg in segments if normalize_text(seg) and normalize_text(seg) != norm_target]
    return others[0] if others else ''


def _summarize_candidate(item, reason):
    return {
        'id': str(item.get('id', '')),
        'title': sanitize_text(item.get('title', ''), max_len=140),
        'size_bytes': int(item.get('size_bytes') or 0),
        'reason': sanitize_text(reason, max_len=120),
    }


def resolve_release(req, althub, *, ol_session=None):
    """Resolve canonical metadata, rank altHUB candidates, and verify an EPUB/KEPUB inside the NZB."""
    user_title = req['title'].strip()
    user_author = req.get('author', '').strip()
    resolved = resolve_open_library(user_title, user_author, session=ol_session)
    if resolved['ambiguous']:
        return {
            'ok': False,
            'error': 'Multiple books match that title. Add the author name and retry.',
            'candidates': resolved['candidates'],
            'resolved': resolved,
        }

    target_title = resolved['title'] or user_title
    target_author = resolved['author'] or user_author
    queries = []
    primary_query = f'{target_title} {target_author}'.strip()
    if primary_query:
        queries.append(primary_query)
    user_query = f'{user_title} {user_author}'.strip()
    if user_query and normalize_text(user_query) != normalize_text(primary_query):
        queries.append(user_query)

    raw_results = []
    seen_ids = set()
    try:
        for query in queries:
            payload = althub.search(query, category='ebook', limit=20)
            for item in payload.get('results', []):
                if item['id'] not in seen_ids:
                    seen_ids.add(item['id'])
                    raw_results.append(item)
            if raw_results:
                break
    except AltHubError as exc:
        return {
            'ok': False,
            'error': sanitize_text(str(exc), extra_secrets=(althub.api_key,), default='altHUB search failed.'),
            'candidates': [],
            'resolved': resolved,
        }

    if not raw_results:
        return {
            'ok': False,
            'error': f'No matching English EPUB release found on altHUB for "{user_title}".',
            'candidates': [],
            'resolved': resolved,
        }

    eligible = []
    rejected_summary = []
    for item in raw_results:
        rel_title = item.get('title', '')
        size = int(item.get('size_bytes') or 0)
        if size <= 0 or size > MAX_BOOK_BYTES:
            rejected_summary.append(_summarize_candidate(item, 'Outside 200 MiB size limit'))
            continue
        unwanted = _is_unwanted_title(rel_title, user_title)
        if unwanted:
            rejected_summary.append(_summarize_candidate(item, f'Excluded ({unwanted})'))
            continue
        non_english = _is_non_english(rel_title, user_title)
        if non_english:
            rejected_summary.append(_summarize_candidate(item, f'Excluded ({non_english})'))
            continue
        matched, score = _candidate_title_and_author_match(rel_title, target_title, target_author)
        if not matched and normalize_text(user_title) != normalize_text(target_title):
            matched, score = _candidate_title_and_author_match(rel_title, user_title, target_author)
        if not matched:
            rejected_summary.append(_summarize_candidate(item, 'Title or author mismatch'))
            continue
        if resolved['year'] and str(resolved['year']) in rel_title:
            score += 10
        eligible.append((score, size, item))

    if not eligible:
        return {
            'ok': False,
            'error': 'No eligible English EPUB candidates matched the requested title and author.',
            'candidates': rejected_summary[:4],
            'resolved': resolved,
        }

    # Check if multiple distinct authors conflict when no author was supplied or resolved
    if not target_author:
        inferred_authors = {
            _infer_release_author(item['title'], target_title)
            for _, _, item in eligible
        } - {''}
        if len(inferred_authors) >= 2:
            return {
                'ok': False,
                'error': 'Multiple authors match that title on altHUB. Add the author name and retry.',
                'candidates': [_summarize_candidate(item, 'Ambiguous author match') for _, _, item in eligible[:4]],
                'resolved': resolved,
            }

    eligible.sort(key=lambda entry: (entry[0], -entry[1]), reverse=True)
    inspected_candidates = []
    for _, _, candidate in eligible[:TOP_CANDIDATE_INSPECT_LIMIT]:
        try:
            file_info = althub.files(candidate['id'])
        except AltHubError as exc:
            return {
                'ok': False,
                'error': sanitize_text(str(exc), extra_secrets=(althub.api_key,), default='altHUB NZB inspection failed.'),
                'candidates': inspected_candidates + [_summarize_candidate(candidate, 'NZB inspection error')],
                'resolved': resolved,
            }

        epub_files = [
            entry for entry in file_info.get('files', [])
            if entry.get('format') in ('epub', 'kepub')
            and entry.get('name')
            and 0 <= int(entry.get('size_bytes') or 0) <= MAX_BOOK_BYTES
            and not _is_unwanted_title(entry['name'], user_title)
            and not _is_non_english(entry['name'], user_title)
        ]
        if epub_files:
            return {
                'ok': True,
                'candidate': candidate,
                'epub_files': epub_files,
                'resolved': resolved,
            }
        formats = ', '.join(file_info.get('formats') or ['unknown'])
        inspected_candidates.append(_summarize_candidate(candidate, f'No verified EPUB/KEPUB in NZB ({formats})'))

    return {
        'ok': False,
        'error': 'Top altHUB candidates did not contain a verified EPUB or KEPUB file inside the NZB.',
        'candidates': inspected_candidates,
        'resolved': resolved,
    }


def _load_or_create_csrf_secret(state_dir):
    if state_dir is not None:
        key_path = Path(state_dir) / 'request-csrf.key'
        try:
            if key_path.is_file():
                raw = bytes.fromhex(key_path.read_text().strip())
                if len(raw) == 32:
                    return raw
            key_path.parent.mkdir(parents=True, exist_ok=True)
            secret = secrets.token_bytes(32)
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, secret.hex().encode('ascii'))
            finally:
                os.close(fd)
            return secret
        except (OSError, ValueError):
            pass
    return secrets.token_bytes(32)


def _sign_csrf(secret, nonce):
    sig = hmac.new(secret, nonce.encode('ascii'), hashlib.sha256).hexdigest()
    return f'{nonce}.{sig}'


def _verify_csrf(secret, cookie_nonce, submitted_token):
    if not cookie_nonce or not submitted_token:
        return False
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,64}', cookie_nonce):
        return False
    expected = _sign_csrf(secret, cookie_nonce)
    return hmac.compare_digest(expected, submitted_token)


def _status_presentation(record):
    status = record.get('status', 'queued')
    if status == 'ready':
        return 'Ready — Sync Kobo', 'badge-good'
    if status == 'paused':
        return 'Paused — Needs Review', 'badge-danger'
    return 'Working', 'badge-nominal'


def _flash_cookie_encode(kind, label, message):
    payload = json.dumps({'kind': kind, 'label': label, 'message': message}, separators=(',', ':'))
    return quote(payload, safe='')


def _flash_cookie_decode(raw_value):
    if not raw_value:
        return None
    try:
        data = json.loads(unquote(raw_value))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    kind = data.get('kind', 'info')
    if kind not in ('info', 'good', 'caution', 'danger'):
        kind = 'info'
    return {
        'kind': kind,
        'label': sanitize_text(data.get('label', ''), max_len=40),
        'message': sanitize_text(data.get('message', ''), max_len=240),
    }


def render_request_page(*, requests_list, csrf_token, flash=None):
    """Render pure server-side HTML for /request with zero JavaScript."""
    flash_html = ''
    if flash and flash.get('message'):
        cls = f"callout callout-{flash.get('kind', 'info')}"
        label = escape(flash.get('label') or 'Status')
        msg = escape(flash['message'])
        flash_html = (
            f'<div class="{cls}" role="status">'
            f'<span class="callout-label">{label}:</span>{msg}'
            f'</div>'
        )

    rows_html = []
    for item in requests_list:
        req_id = escape(item.get('id', ''), quote=True)
        display_title = item.get('resolved_title') or item.get('title') or 'Untitled'
        display_author = item.get('resolved_author') or item.get('author') or ''
        year = item.get('resolved_year')
        title_line = escape(display_title)
        if year:
            title_line += f' <span class="record-author">({escape(str(year))})</span>'
        if display_author:
            title_line += f' <span class="record-author">by {escape(display_author)}</span>'

        badge_text, badge_class = _status_presentation(item)
        status = item.get('status', 'queued')
        detail_text = item.get('status_detail') or ''
        error_text = item.get('error') or ''

        detail_html = ''
        if status == 'paused' and error_text:
            detail_html = f'<p class="record-error">{escape(error_text)}</p>'
        elif detail_text:
            detail_html = f'<p class="record-detail">{escape(detail_text)}</p>'

        candidates = item.get('candidates') or []
        candidates_html = ''
        if status == 'paused' and candidates:
            items_li = []
            for cand in candidates[:4]:
                size_mib = cand.get('size_bytes', 0) / (1024 * 1024)
                size_str = f'{size_mib:.1f} MiB' if cand.get('size_bytes') else ''
                parts = [cand.get('title', ''), size_str, cand.get('reason', '')]
                text = ' · '.join(p for p in parts if p)
                items_li.append(f'<li>{escape(text)}</li>')
            candidates_html = '<ul class="candidate-list">' + ''.join(items_li) + '</ul>'

        actions_html = ''
        if status in ('paused', 'ready'):
            buttons = []
            if status == 'paused':
                buttons.append(
                    '<form class="inline-form" method="post" action="/request">'
                    f'<input type="hidden" name="csrf_token" value="{escape(csrf_token, quote=True)}">'
                    f'<input type="hidden" name="request_id" value="{req_id}">'
                    '<input type="hidden" name="action" value="retry">'
                    '<button type="submit" class="btn btn-secondary btn-compact">Retry</button>'
                    '</form>'
                )
            buttons.append(
                '<form class="inline-form" method="post" action="/request">'
                f'<input type="hidden" name="csrf_token" value="{escape(csrf_token, quote=True)}">'
                f'<input type="hidden" name="request_id" value="{req_id}">'
                '<input type="hidden" name="action" value="dismiss">'
                '<button type="submit" class="btn btn-quiet btn-compact">Dismiss</button>'
                '</form>'
            )
            actions_html = '<div class="record-actions">' + ''.join(buttons) + '</div>'

        rows_html.append(
            '<li class="record-row">'
            '<div class="record-top">'
            f'<div class="record-title">{title_line}</div>'
            f'<span class="badge {badge_class}">{escape(badge_text)}</span>'
            '</div>'
            f'{detail_html}'
            f'{candidates_html}'
            f'{actions_html}'
            '</li>'
        )

    if rows_html:
        list_section = '<ul class="record-list">' + ''.join(rows_html) + '</ul>'
    else:
        list_section = '<p class="empty-state">No recent book requests.</p>'

    return (
        '<!DOCTYPE html>\n'
        '<html lang="en">\n'
        '<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<title>Request Book — K Books</title>\n'
        '<link rel="stylesheet" href="/request/app.css">\n'
        '</head>\n'
        '<body>\n'
        '<main class="page">\n'
        '<header class="page-header">\n'
        '<h1 class="page-title">Request Book</h1>\n'
        '<div class="header-actions">\n'
        '<a class="btn btn-secondary btn-compact" href="/request">Refresh</a>\n'
        '<a class="btn btn-quiet btn-compact" href="/">Library</a>\n'
        '</div>\n'
        '</header>\n'
        f'{flash_html}\n'
        '<form class="request-form" method="post" action="/request">\n'
        f'<input type="hidden" name="csrf_token" value="{escape(csrf_token, quote=True)}">\n'
        '<input type="hidden" name="action" value="request">\n'
        '<div class="form-group">\n'
        '<label class="form-label" for="book-title">Book title <span class="label-note">(required)</span></label>\n'
        '<input class="input-field" id="book-title" name="title" type="text" required maxlength="200" '
        'autocomplete="off" placeholder="Dune">\n'
        '</div>\n'
        '<div class="form-group">\n'
        '<label class="form-label" for="book-author">Author <span class="label-note">(optional)</span></label>\n'
        '<input class="input-field" id="book-author" name="author" type="text" maxlength="200" '
        'autocomplete="off" placeholder="Frank Herbert">\n'
        '</div>\n'
        '<button type="submit" class="btn btn-primary">Request Book</button>\n'
        '</form>\n'
        '<section aria-labelledby="recent-heading">\n'
        '<h2 class="section-heading" id="recent-heading">Recent Requests</h2>\n'
        f'{list_section}\n'
        '</section>\n'
        '</main>\n'
        '</body>\n'
        '</html>\n'
    )


class BookRequestService:
    """Thread-safe controller backing the /request HTTP server."""

    def __init__(self, storage, *, books_dir=Path('/books'), state_dir=Path('/state')):
        self.storage = storage
        self.books_dir = Path(books_dir)
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.csrf_secret = _load_or_create_csrf_secret(self.state_dir)
        self._lock = threading.Lock()

    def handle_submit(self, title, author):
        clean_title = sanitize_text(title, max_len=MAX_FIELD_LEN)
        clean_author = sanitize_text(author, max_len=MAX_FIELD_LEN)
        if not clean_title:
            return 'caution', 'Missing title', 'Enter a book title to request.'

        with self._lock:
            existing_requests = list_requests(self.storage, limit=None)
            req_key = normalized_request_key(clean_title, clean_author)

            match = find_library_match(self.books_dir, clean_title, clean_author)
            if match is not None:
                matched_author = ', '.join(match['authors']) if match['authors'] else clean_author
                for item in existing_requests:
                    if item.get('normalized_key') == req_key and item.get('status') == 'ready':
                        item['status_detail'] = 'Already in your library — tap Sync on Kobo'
                        save_request(self.storage, item)
                        return 'good', 'In Library', f"{match['title']}: Already in your library — tap Sync on Kobo."
                record = {
                    'id': new_request_id(),
                    'title': clean_title,
                    'author': clean_author,
                    'normalized_key': req_key,
                    'status': 'ready',
                    'status_detail': 'Already in your library — tap Sync on Kobo',
                    'resolved_title': match['title'],
                    'resolved_author': matched_author,
                    'book_ids': [match['book_id']],
                    'created_at': utc_now_iso(),
                }
                save_request(self.storage, record)
                return 'good', 'In Library', f"{match['title']}: Already in your library — tap Sync on Kobo."

            for item in existing_requests:
                if item.get('normalized_key') == req_key and item.get('status') in ACTIVE_STATUSES:
                    return 'info', 'Already Active', f'"{item["title"]}" is already in progress ({item["status"]}).'

            record = {
                'id': new_request_id(),
                'title': clean_title,
                'author': clean_author,
                'normalized_key': req_key,
                'status': 'queued',
                'status_detail': 'Queued for server-side search',
                'created_at': utc_now_iso(),
            }
            save_request(self.storage, record)
            return 'info', 'Queued', f'Requested "{clean_title}". Check back shortly, then tap Sync on Kobo.'

    def handle_retry(self, request_id):
        if not REQUEST_ID_RE.fullmatch(request_id or ''):
            return 'danger', 'Error', 'Invalid request identifier.'
        with self._lock:
            record = load_request(self.storage, request_id)
            if record is None:
                return 'caution', 'Not Found', 'That book request no longer exists.'
            if record.get('status') != 'paused':
                return 'info', 'Unchanged', 'Only paused requests can be retried.'
            record.update({
                'status': 'queued',
                'status_detail': 'Re-queued for search',
                'error': '',
                'candidates': [],
                'release_id': '',
                'release_title': '',
                'nzo_id': '',
                'sha256': [],
                'files': {},
                'book_ids': [],
            })
            save_request(self.storage, record)
            return 'info', 'Retried', f'Re-queued "{record["title"]}" for review and download.'

    def handle_dismiss(self, request_id):
        if not REQUEST_ID_RE.fullmatch(request_id or ''):
            return 'danger', 'Error', 'Invalid request identifier.'
        with self._lock:
            record = load_request(self.storage, request_id)
            if record is None:
                return 'info', 'Dismissed', 'Request already removed.'
            if record.get('status') not in ('paused', 'ready'):
                return 'caution', 'Active', 'Active requests cannot be dismissed while running.'
            delete_request(self.storage, request_id)
            return 'info', 'Dismissed', f'Removed "{record["title"]}" from recent requests.'


def make_handler(service):
    class BookRequestHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, format, *args):
            # Keep stdout quiet for routine polls; errors are logged explicitly.
            return

        def _is_https(self):
            proto = (self.headers.get('X-Forwarded-Proto') or self.headers.get('X-Scheme') or '').lower()
            return proto == 'https'

        def _parse_cookies(self):
            cookie = SimpleCookie()
            raw = self.headers.get('Cookie')
            if raw:
                cookie.load(raw)
            return cookie

        def _send_headers(self, status, content_type, body_bytes, *, extra_headers=()):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body_bytes)))
            self.send_header('Content-Security-Policy', CSP_HEADER)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            for name, value in extra_headers:
                self.send_header(name, value)
            self.end_headers()
            if body_bytes:
                self.wfile.write(body_bytes)

        def _cookie_attr(self):
            return '; HttpOnly; SameSite=Lax; Path=/request' + ('; Secure' if self._is_https() else '')

        def do_GET(self):
            path = self.path.split('?', 1)[0]
            if path == '/request/healthz':
                self._send_headers(HTTPStatus.OK, 'text/plain; charset=utf-8', b'ok\n')
                return
            if path == '/request/app.css':
                body = REQUEST_CSS.encode('utf-8')
                self._send_headers(HTTPStatus.OK, 'text/css; charset=utf-8', body, extra_headers=(
                    ('Cache-Control', 'public, max-age=300'),
                ))
                return
            if path not in ('/request', '/request/'):
                self._send_headers(HTTPStatus.NOT_FOUND, 'text/plain; charset=utf-8', b'Not found\n')
                return

            cookies = self._parse_cookies()
            extra = [('Cache-Control', 'no-store')]
            nonce = cookies['br_csrf'].value if 'br_csrf' in cookies else ''
            if not re.fullmatch(r'[A-Za-z0-9_-]{16,64}', nonce or ''):
                nonce = secrets.token_urlsafe(24)
                extra.append(('Set-Cookie', f'br_csrf={nonce}{self._cookie_attr()}'))
            flash = None
            if 'br_flash' in cookies:
                flash = _flash_cookie_decode(cookies['br_flash'].value)
                extra.append(('Set-Cookie', f'br_flash=; Max-Age=0{self._cookie_attr()}'))

            try:
                items = list_requests(service.storage)
            except (RuntimeError, OSError, ValueError) as exc:
                print(f'Book request UI list failed: {sanitize_text(str(exc))}', flush=True)
                items = []
                if flash is None:
                    flash = {
                        'kind': 'danger',
                        'label': 'Storage Unavailable',
                        'message': 'Could not read recent requests from storage.',
                    }

            csrf_token = _sign_csrf(service.csrf_secret, nonce)
            html_bytes = render_request_page(requests_list=items, csrf_token=csrf_token, flash=flash).encode('utf-8')
            self._send_headers(HTTPStatus.OK, 'text/html; charset=utf-8', html_bytes, extra_headers=extra)

        def do_POST(self):
            path = self.path.split('?', 1)[0]
            if path not in ('/request', '/request/'):
                self._send_headers(HTTPStatus.NOT_FOUND, 'text/plain; charset=utf-8', b'Not found\n')
                return

            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                self._send_headers(HTTPStatus.BAD_REQUEST, 'text/plain; charset=utf-8', b'Invalid Content-Length\n')
                return
            if length <= 0 or length > MAX_FORM_BODY_BYTES:
                self._send_headers(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'text/plain; charset=utf-8', b'Request body invalid\n')
                return

            raw_body = self.rfile.read(length).decode('utf-8', errors='replace')
            form = parse_qs(raw_body, keep_blank_values=True)
            cookies = self._parse_cookies()
            cookie_nonce = cookies['br_csrf'].value if 'br_csrf' in cookies else ''
            submitted_csrf = (form.get('csrf_token') or [''])[0]

            if not _verify_csrf(service.csrf_secret, cookie_nonce, submitted_csrf):
                body = (
                    '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
                    '<title>Session Expired</title>'
                    '<link rel="stylesheet" href="/request/app.css"></head>'
                    '<body><main class="page"><div class="callout callout-danger">'
                    '<span class="callout-label">Security Check:</span>'
                    'Form token expired or invalid. <a href="/request">Reload request page</a>.'
                    '</div></main></body></html>\n'
                ).encode('utf-8')
                self._send_headers(HTTPStatus.FORBIDDEN, 'text/html; charset=utf-8', body, extra_headers=(
                    ('Cache-Control', 'no-store'),
                ))
                return

            action = (form.get('action') or ['request'])[0]
            try:
                if action == 'request':
                    kind, label, message = service.handle_submit(
                        (form.get('title') or [''])[0],
                        (form.get('author') or [''])[0],
                    )
                elif action == 'retry':
                    kind, label, message = service.handle_retry((form.get('request_id') or [''])[0])
                elif action == 'dismiss':
                    kind, label, message = service.handle_dismiss((form.get('request_id') or [''])[0])
                else:
                    kind, label, message = 'danger', 'Error', 'Unsupported action.'
            except (RuntimeError, OSError, ValueError) as exc:
                print(f'Book request POST failed: {sanitize_text(str(exc))}', flush=True)
                kind, label, message = 'danger', 'Storage Error', 'Could not save the request; try again.'

            flash_val = _flash_cookie_encode(kind, label, message)
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header('Location', '/request')
            self.send_header('Content-Length', '0')
            self.send_header('Content-Security-Policy', CSP_HEADER)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Set-Cookie', f'br_flash={flash_val}{self._cookie_attr()}')
            self.end_headers()

    return BookRequestHandler


def create_server(storage, *, host='0.0.0.0', port=8084, books_dir=Path('/books'), state_dir=Path('/state')):
    service = BookRequestService(storage, books_dir=books_dir, state_dir=state_dir)

    class ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return ReusableServer((host, port), make_handler(service))


def start_background_server(storage, *, host=None, port=None, books_dir=Path('/books'), state_dir=Path('/state')):
    bind_host = host or os.environ.get('BOOK_REQUEST_HOST', '0.0.0.0')
    bind_port = int(port if port is not None else os.environ.get('BOOK_REQUEST_PORT', '8084'))
    server = create_server(storage, host=bind_host, port=bind_port, books_dir=books_dir, state_dir=state_dir)
    thread = threading.Thread(target=server.serve_forever, name='book-requests-http', daemon=True)
    thread.start()
    print(f'Serving book request UI on {bind_host}:{server.server_address[1]}.', flush=True)
    return server


def _job_matches_request(job, request):
    nzo_id = request.get('nzo_id') or ''
    if nzo_id and job.get('nzo_id') == nzo_id:
        return True
    release_id = request.get('release_id') or ''
    if release_id:
        for field in ('filename', 'nzb_name', 'name'):
            match = re.match(r'^althub-([0-9a-f]{32})(?:\.nzb)?$', job.get(field) or '')
            if match and match[1] == release_id:
                return True
    return False


def process_usenet_requests(storage, *, althub, sab_request_fn, sab_jobs_fn, history=None,
                            queue=None, releases=None, job_files_by_nzo=None,
                            failed_jobs_by_nzo=None, ol_session=None):
    """Advance queued and downloading book requests in the sabnzbd books-inbox worker."""
    requests_list = list_requests(storage, limit=None)
    if not requests_list:
        return
    if history is None:
        history = list(sab_jobs_fn('history'))
    if queue is None:
        queue = list(sab_jobs_fn('queue'))
    if releases is None:
        releases = {
            key.removeprefix('usenet/releases/').removesuffix('.json')
            for key in storage.objects('usenet/releases/')
        }
    job_files_by_nzo = job_files_by_nzo or {}
    failed_jobs_by_nzo = failed_jobs_by_nzo or {}

    # Track downloading requests first (completed, failed, or missing)
    for req in requests_list:
        if req.get('status') != 'downloading':
            continue
        release_id = req.get('release_id', '')
        nzo_id = req.get('nzo_id', '')

        if nzo_id and nzo_id in failed_jobs_by_nzo:
            reason = sanitize_text(failed_jobs_by_nzo[nzo_id], extra_secrets=(althub.api_key,),
                                   default='SABnzbd download failed.')
            req['status'] = 'paused'
            req['error'] = reason
            req['status_detail'] = f'Paused — {reason}'
            save_request(storage, req)
            print(f'Book request {req["id"]} paused: {reason}', flush=True)
            continue

        matched_history = [job for job in history if _job_matches_request(job, req)]
        failed_job = next((job for job in matched_history if job.get('status') == 'Failed'), None)
        if failed_job is not None:
            reason = sanitize_text(
                failed_job.get('fail_message') or 'SABnzbd download failed.',
                extra_secrets=(althub.api_key,),
                default='SABnzbd download failed.',
            )
            req['status'] = 'paused'
            req['error'] = reason
            req['status_detail'] = f'Paused — {reason}'
            save_request(storage, req)
            print(f'Book request {req["id"]} paused: {reason}', flush=True)
            continue

        completed_job = next((job for job in matched_history if job.get('status') == 'Completed'), None)
        digests = []
        file_map = {}
        if completed_job is not None:
            job_id = completed_job.get('nzo_id', '')
            if job_id in job_files_by_nzo:
                file_map = dict(job_files_by_nzo[job_id])
                digests = sorted(file_map.keys())
            elif job_id:
                job_receipt = storage.get_text(f'usenet/jobs/{job_id}.json', max_time=15)
                if job_receipt:
                    try:
                        parsed = json.loads(job_receipt)
                        digests = list(parsed.get('sha256') or [])
                        file_map = dict(parsed.get('files') or {})
                    except ValueError:
                        digests = []
        if not digests and release_id and release_id in releases:
            rel_receipt = storage.get_text(f'usenet/releases/{release_id}.json', max_time=15)
            if rel_receipt:
                try:
                    parsed = json.loads(rel_receipt)
                    digests = list(parsed.get('sha256') or [])
                    file_map = dict(parsed.get('files') or {})
                except ValueError:
                    digests = []

        if digests:
            if file_map and not any(Path(fname).suffix.lower() in ('.epub', '.kepub') for fname in file_map.values()):
                reason = 'Completed Usenet download did not contain an EPUB or KEPUB file.'
                req['status'] = 'paused'
                req['error'] = reason
                req['status_detail'] = f'Paused — {reason}'
                save_request(storage, req)
                print(f'Book request {req["id"]} paused: {reason}', flush=True)
                continue
            req['status'] = 'importing'
            req['sha256'] = digests
            req['files'] = file_map
            req['status_detail'] = 'Downloaded — importing into Calibre-Web'
            save_request(storage, req)
            continue

        in_queue = any(_job_matches_request(job, req) for job in queue)
        if not in_queue and not matched_history:
            reason = 'SABnzbd job disappeared from queue and history.'
            req['status'] = 'paused'
            req['error'] = reason
            req['status_detail'] = f'Paused — {reason}'
            save_request(storage, req)
            print(f'Book request {req["id"]} paused: {reason}', flush=True)

    # Process queued requests (and any stale searching requests)
    for req in reversed(requests_list):
        if req.get('status') not in ('queued', 'searching'):
            continue
        req['status'] = 'searching'
        req['status_detail'] = 'Searching Open Library and altHUB'
        save_request(storage, req)

        decision = resolve_release(req, althub, ol_session=ol_session)
        resolved = decision.get('resolved') or {}
        if resolved.get('title'):
            req['resolved_title'] = resolved['title']
        if resolved.get('author'):
            req['resolved_author'] = resolved['author']
        if resolved.get('year') is not None:
            req['resolved_year'] = resolved['year']

        if not decision.get('ok'):
            err = sanitize_text(decision.get('error'), extra_secrets=(althub.api_key,),
                                default='Book resolution paused for review.')
            req['status'] = 'paused'
            req['error'] = err
            req['status_detail'] = f'Paused — {err}'
            req['candidates'] = decision.get('candidates') or []
            save_request(storage, req)
            print(f'Book request {req["id"]} paused: {err}', flush=True)
            continue

        candidate = decision['candidate']
        release_id = candidate['id']
        req['release_id'] = release_id
        req['release_title'] = candidate['title']
        req['candidates'] = []
        req['error'] = ''

        try:
            nzb_root = althub.nzb(release_id)
            nzb_bytes = ElementTree.tostring(nzb_root, encoding='utf-8', xml_declaration=True)
            name = 'althub-' + release_id
            result = sab_request_fn(
                'addfile',
                files={'nzbfile': (name + '.nzb', nzb_bytes)},
                nzbname=name,
                cat='books',
                pp=3,
            )
            if result.get('status') is not True or not result.get('nzo_ids'):
                raise RuntimeError('SABnzbd did not accept the queued NZB.')
        except (AltHubError, requests.RequestException, RuntimeError, OSError) as exc:
            err = sanitize_text(str(exc), extra_secrets=(althub.api_key,),
                                default='Failed to queue NZB in SABnzbd.')
            req['status'] = 'paused'
            req['error'] = err
            req['status_detail'] = f'Paused — {err}'
            save_request(storage, req)
            print(f'Book request {req["id"]} paused: {err}', flush=True)
            continue

        req['nzo_id'] = str(result['nzo_ids'][0])
        req['status'] = 'downloading'
        req['status_detail'] = 'Queued in SABnzbd for download'
        save_request(storage, req)
        print(f'Queued requested book {req["id"]} via altHUB release {release_id}.', flush=True)


def active_importing_requests(storage):
    """Return active importing requests indexed by sha256 digest."""
    by_digest = {}
    requests_list = []
    for req in list_requests(storage, limit=None):
        if req.get('status') != 'importing':
            continue
        requests_list.append(req)
        for digest in req.get('sha256') or []:
            by_digest.setdefault(digest, []).append(req)
    return requests_list, by_digest


def pause_requests_for_digest(storage, requests_for_digest, reason):
    clean = sanitize_text(reason, default='Book validation failed.')
    for req in requests_for_digest:
        req['status'] = 'paused'
        req['error'] = clean
        req['status_detail'] = f'Paused — {clean}'
        save_request(storage, req)
        print(f'Book request {req["id"]} paused: {clean}', flush=True)


def finalize_importing_requests(storage, ledger, requests_list):
    """Transition importing requests to ready once a tracked digest is imported in Calibre-Web."""
    if not requests_list:
        return
    rows = dict(ledger.execute('SELECT sha256, status FROM imports'))
    book_ids_by_digest = {
        digest: book_id
        for digest, book_id in ledger.execute('SELECT sha256, book_id FROM imports WHERE book_id IS NOT NULL')
    }
    for req in requests_list:
        if req.get('status') != 'importing':
            continue
        digests = req.get('sha256') or []
        if not digests:
            continue
        imported_ids = [book_ids_by_digest[d] for d in digests if rows.get(d) == 'imported' and d in book_ids_by_digest]
        if any(rows.get(d) == 'imported' for d in digests):
            # If the request has a known EPUB/KEPUB filename, prefer confirming an EPUB/KEPUB was imported
            files = req.get('files') or {}
            epub_digests = [
                d for d in digests
                if Path(files.get(d, '')).suffix.lower() in ('.epub', '.kepub')
            ]
            if epub_digests and not any(rows.get(d) == 'imported' for d in epub_digests):
                # Wait until the EPUB/KEPUB digest itself is imported or paused
                continue
            req['status'] = 'ready'
            req['error'] = ''
            req['book_ids'] = imported_ids
            req['status_detail'] = 'Ready in Calibre-Web — tap Sync on Kobo'
            save_request(storage, req)
            print(f'Book request {req["id"]} ready in Calibre-Web.', flush=True)
        elif all(rows.get(d) == 'pending' for d in digests):
            reason = 'Upload to Calibre-Web remained pending and needs review.'
            req['status'] = 'paused'
            req['error'] = reason
            req['status_detail'] = f'Paused — {reason}'
            save_request(storage, req)
            print(f'Book request {req["id"]} paused: {reason}', flush=True)
