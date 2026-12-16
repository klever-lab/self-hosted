"""Unit and contract tests for Kobo-friendly on-demand book requests."""

from contextlib import redirect_stdout
from http.cookies import SimpleCookie
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import urlencode
from xml.etree import ElementTree
import zipfile

import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'integrations/books'))

import althub_api  # noqa: E402
import book_requests  # noqa: E402
from book_storage import sha256  # noqa: E402
import import_books  # noqa: E402
import usenet_cart  # noqa: E402


class MemoryStorage:
    def __init__(self):
        self.data = {}
        self.metadata = {}
        self._lock = threading.Lock()

    def put(self, key, file, digest, name=None):
        raw = Path(file).read_bytes()
        with self._lock:
            self.data.setdefault(key, raw)
            self.metadata.setdefault(key, {
                'x-amz-meta-sha256': digest,
                'x-amz-meta-filename': name or Path(file).name,
                'content-length': str(len(raw)),
            })

    def head(self, key):
        with self._lock:
            return self.metadata.get(key)

    def objects(self, prefix):
        with self._lock:
            keys = sorted(key for key in self.data if key.startswith(prefix))
        return iter(keys)

    def download(self, key, path, digest):
        with self._lock:
            raw = self.data[key]
        Path(path).write_bytes(raw)
        if sha256(Path(path)) != digest:
            raise RuntimeError('SHA-256 mismatch')

    def get_text(self, key, *, max_time=15):
        with self._lock:
            raw = self.data.get(key)
        return None if raw is None else raw.decode('utf-8')

    def put_bytes(self, key, data, *, content_type='application/json', max_time=15):
        with self._lock:
            self.data[key] = bytes(data)
            self.metadata[key] = {
                'content-type': content_type,
                'content-length': str(len(data)),
            }

    def delete(self, key, *, max_time=15):
        with self._lock:
            self.data.pop(key, None)
            self.metadata.pop(key, None)


def build_epub(path, *, title='Dune', chapter_text=None, encryption_xml=None,
               rights_xml=False, corrupt_zip=False, binary_chapter=False):
    text = chapter_text or (
        'A beginning is the time for taking the most delicate care that the balances are correct. '
        'This every sister of the Bene Gesserit knows.'
    )
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if corrupt_zip:
        path.write_bytes(b'not-a-valid-epub-zip')
        return path
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', b'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        zf.writestr('META-INF/container.xml', (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles>'
            '</container>'
        ))
        if encryption_xml is not None:
            zf.writestr('META-INF/encryption.xml', encryption_xml)
        if rights_xml:
            zf.writestr('META-INF/rights.xml', '<rights/>')
        zf.writestr('OEBPS/content.opf', (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{title}</dc:title></metadata>'
            '<manifest>'
            '<item id="c1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest>'
            '<spine><itemref idref="c1"/></spine>'
            '</package>'
        ))
        if binary_chapter:
            zf.writestr('OEBPS/chapter1.xhtml', b'\x00\xff\xfe\x80\x81\x82encrypted')
        else:
            zf.writestr('OEBPS/chapter1.xhtml', (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                f'<p>{text}</p></body></html>'
            ))
    return path


def create_calibre_library(books_dir, entries):
    books_dir = Path(books_dir)
    books_dir.mkdir(parents=True, exist_ok=True)
    db_path = books_dir / 'metadata.db'
    shutil.copyfile(ROOT / 'apps/calibre-web/empty-library.db', db_path)
    with sqlite3.connect(db_path) as conn:
        conn.create_function('title_sort', 1, lambda value: value or '')
        conn.create_function('uuid4', 0, lambda: '00000000-0000-0000-0000-000000000000')
        for book_id, title, author, fmt, epub_builder in entries:
            rel_path = f'{author}/{title} ({book_id})'
            conn.execute(
                'INSERT INTO books (id, title, path) VALUES (?, ?, ?)',
                (book_id, title, rel_path),
            )
            conn.execute('INSERT OR IGNORE INTO authors (id, name) VALUES (?, ?)', (book_id, author))
            conn.execute('INSERT INTO books_authors_link (book, author) VALUES (?, ?)', (book_id, book_id))
            ext = fmt.lower()
            target = books_dir / rel_path / f'{title}.{ext}'
            if epub_builder is not None:
                epub_builder(target)
                size = target.stat().st_size
            else:
                (books_dir / rel_path).mkdir(parents=True, exist_ok=True)
                target.write_bytes(b'%PDF-1.4 fake pdf')
                size = target.stat().st_size
            conn.execute(
                'INSERT INTO data (id, book, format, uncompressed_size, name) VALUES (?, ?, ?, ?, ?)',
                (book_id, book_id, fmt, size, title),
            )


class RequestHttpClient:
    """Drive the real HTTP server bound to 127.0.0.1 with cookie & CSRF handling."""

    def __init__(self, base_url):
        self.base_url = base_url.rstrip('/')
        self.session = requests.Session()

    def close(self):
        self.session.close()

    def get(self, path='/request'):
        return self.session.get(self.base_url + path, timeout=5)

    def extract_csrf(self, html_text):
        match = re.search(r'<input type="hidden" name="csrf_token" value="([^"]+)">', html_text)
        return match.group(1) if match else ''

    def post_form(self, data, *, follow_redirects=False):
        return self.session.post(
            self.base_url + '/request',
            data=data,
            allow_redirects=follow_redirects,
            timeout=5,
        )


class RequestUITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.books_dir = self.root / 'books'
        self.state_dir = self.root / 'state'
        self.books_dir.mkdir()
        self.state_dir.mkdir()
        self.storage = MemoryStorage()
        self.server = book_requests.create_server(
            self.storage, host='127.0.0.1', port=0, books_dir=self.books_dir, state_dir=self.state_dir,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        port = self.server.server_address[1]
        self.client = RequestHttpClient(f'http://127.0.0.1:{port}')
        self.addCleanup(self.client.close)

    def test_minimal_html_no_js_strict_csp_csrf_prg_and_reload_persistence(self):
        css_resp = self.client.get('/request/app.css')
        self.assertEqual(css_resp.status_code, 200)
        self.assertIn('--canvas:', css_resp.text)
        self.assertIn('border-radius: 0;', css_resp.text)

        health_resp = self.client.get('/request/healthz')
        self.assertEqual(health_resp.status_code, 200)

        page = self.client.get('/request')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers['Content-Security-Policy'], book_requests.CSP_HEADER)
        self.assertNotIn('<script', page.text.lower())
        self.assertNotIn('onclick=', page.text.lower())
        self.assertIn('name="title"', page.text)
        self.assertIn('name="author"', page.text)
        self.assertIn('Request Book', page.text)

        # Missing/bad CSRF must be rejected with 403 and enqueue nothing
        bad_post = requests.post(
            f'{self.client.base_url}/request',
            data={'title': 'Dune', 'author': 'Frank Herbert', 'csrf_token': 'bad'},
            allow_redirects=False,
            timeout=5,
        )
        self.assertEqual(bad_post.status_code, 403)
        self.assertEqual(list(self.storage.objects('requests/')), [])

        csrf = self.client.extract_csrf(page.text)
        self.assertTrue(csrf)

        post_resp = self.client.post_form({
            'csrf_token': csrf,
            'action': 'request',
            'title': 'The Left Hand of Darkness',
            'author': 'Ursula K. Le Guin',
        })
        self.assertEqual(post_resp.status_code, 303)
        self.assertEqual(post_resp.headers['Location'], '/request')

        after = self.client.get('/request')
        self.assertEqual(after.status_code, 200)
        self.assertIn('The Left Hand of Darkness', after.text)
        self.assertIn('Working', after.text)

        # Reloading /request keeps the persisted item and clears transient flash
        reloaded = self.client.get('/request')
        self.assertEqual(reloaded.status_code, 200)
        self.assertIn('The Left Hand of Darkness', reloaded.text)
        self.assertNotIn('callout-label">Queued:', reloaded.text)

    def test_existing_library_match_short_circuits_without_queuing(self):
        create_calibre_library(self.books_dir, [
            (1, 'Dune', 'Frank Herbert', 'EPUB', lambda p: build_epub(p, title='Dune')),
        ])
        page = self.client.get('/request')
        csrf = self.client.extract_csrf(page.text)

        resp = self.client.post_form({
            'csrf_token': csrf,
            'action': 'request',
            'title': 'Dune',
            'author': 'Herbert',
        })
        self.assertEqual(resp.status_code, 303)
        after = self.client.get('/request')
        self.assertIn('Ready — Sync Kobo', after.text)
        self.assertIn('Already in your library — tap Sync on Kobo', after.text)
        keys = list(self.storage.objects('requests/'))
        self.assertEqual(len(keys), 1)
        saved = json.loads(self.storage.get_text(keys[0]))
        self.assertEqual(saved['status'], 'ready')

    def test_unreadable_or_non_epub_library_copy_does_not_short_circuit(self):
        drm_xml = (
            '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
            'xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
            '<enc:EncryptedData>'
            '<enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
            '<enc:CipherData><enc:CipherReference URI="OEBPS/chapter1.xhtml"/></enc:CipherData>'
            '</enc:EncryptedData></encryption>'
        )
        create_calibre_library(self.books_dir, [
            (1, 'Dune', 'Frank Herbert', 'EPUB', lambda p: build_epub(p, encryption_xml=drm_xml)),
            (2, 'Flatland', 'Edwin Abbott', 'PDF', None),
        ])
        page = self.client.get('/request')
        csrf = self.client.extract_csrf(page.text)
        for title, author in (('Dune', 'Frank Herbert'), ('Flatland', 'Edwin Abbott')):
            self.client.post_form({
                'csrf_token': csrf,
                'action': 'request',
                'title': title,
                'author': author,
            })
        records = book_requests.list_requests(self.storage)
        self.assertEqual(len(records), 2)
        self.assertTrue(all(item['status'] == 'queued' for item in records))

    def test_duplicate_active_requests_are_deduplicated(self):
        page = self.client.get('/request')
        csrf = self.client.extract_csrf(page.text)
        self.client.post_form({
            'csrf_token': csrf,
            'action': 'request',
            'title': '  The   Dispossessed! ',
            'author': 'Ursula K. Le Guin',
        })
        self.client.post_form({
            'csrf_token': csrf,
            'action': 'request',
            'title': 'the dispossessed',
            'author': 'ursula k le guin',
        })
        self.assertEqual(len(list(self.storage.objects('requests/'))), 1)


class PipelineAndValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.downloads = self.root / 'downloads'
        self.books = self.downloads / 'complete/books'
        self.books.mkdir(parents=True)
        self.ledger = self.root / 'imports.sqlite3'
        self.storage = MemoryStorage()
        self.api_key = 'secret-althub-key-999'
        self.sab_key = 'secret-sab-key-888'

        for patcher in (
            patch.object(import_books, 'DOWNLOADS', self.downloads),
            patch.object(import_books, 'LEDGER', self.ledger),
            patch.object(import_books, 'read_secret', side_effect=lambda name: {
                'althub-api-key': self.api_key,
                'althub-cart-rss-url': 'https://althub.co.za/rss?t=-2&i=1&r=secret-rss',
                'sab-api-key': self.sab_key,
                'calibre-password': 'secret-calibre-password',
            }[name]),
            patch.object(usenet_cart, 'read_secret', side_effect=lambda name: {
                'althub-api-key': self.api_key,
                'althub-cart-rss-url': 'https://althub.co.za/rss?t=-2&i=1&r=secret-rss',
            }[name]),
            patch.dict(os.environ, {'SABNZBD_URL': 'http://127.0.0.1:8080', 'CALIBRE_URL': 'http://127.0.0.1:8083'}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _enqueue(self, title, author=''):
        rec = {
            'id': book_requests.new_request_id(),
            'title': title,
            'author': author,
            'status': 'queued',
            'status_detail': 'Queued for search',
        }
        return book_requests.save_request(self.storage, rec)

    def _ol_response(self, docs, status=200):
        resp = Mock()
        resp.status_code = status
        resp.json.return_value = {'docs': docs}
        return resp

    def test_end_to_end_happy_path_filters_bad_candidates_and_imports_verified_epub(self):
        req = self._enqueue('Dune', 'Frank Herbert')
        id_pdf = '1' * 32
        id_good = '2' * 32
        id_sample = '3' * 32
        id_french = '4' * 32
        id_huge = '5' * 32
        id_sequel = '6' * 32
        id_summary = '7' * 32

        alt = Mock()
        alt.api_key = self.api_key
        alt.cart_items.return_value = {}
        alt.search.return_value = {
            'results': [
                {'id': id_sample, 'title': 'Frank Herbert - Dune Sample [EPUB]', 'size_bytes': 50000},
                {'id': id_summary, 'title': 'Dune: Summary & Study Guide by SparkNotes [EPUB]', 'size_bytes': 90000},
                {'id': id_french, 'title': 'Frank Herbert - Dune (French) [EPUB]', 'size_bytes': 800000},
                {'id': id_huge, 'title': 'Frank Herbert - Dune [EPUB]', 'size_bytes': 250 * 1024 * 1024},
                {'id': id_sequel, 'title': 'Frank Herbert - Dune Messiah [EPUB]', 'size_bytes': 900000},
                {'id': id_pdf, 'title': 'Frank Herbert - Dune (1965) [Retail EPUB]', 'size_bytes': 1500000},
                {'id': id_good, 'title': 'Frank Herbert - Dune (1965) [EPUB]', 'size_bytes': 1200000},
            ],
        }
        alt.files.side_effect = [
            {'id': id_pdf, 'formats': ['pdf'], 'files': [
                {'name': 'Dune.pdf', 'format': 'pdf', 'size_bytes': 1500000},
            ]},
            {'id': id_good, 'formats': ['epub'], 'files': [
                {'name': 'Dune - Frank Herbert.epub', 'format': 'epub', 'size_bytes': 1200000},
            ]},
        ]
        alt.nzb.return_value = ElementTree.fromstring('<nzb><file subject=\'"Dune - Frank Herbert.epub"\'/></nzb>')

        sab_queue = []
        sab_history = []

        def sab_jobs_fn(mode, category='books'):
            return list(sab_history if mode == 'history' else sab_queue)

        def sab_request_fn(mode, **kwargs):
            self.assertEqual(kwargs['cat'], 'books')
            self.assertEqual(kwargs['nzbname'], 'althub-' + id_good)
            nzo = 'SABnzbd_nzo_dune_1'
            sab_queue.append({'nzo_id': nzo, 'filename': 'althub-' + id_good, 'status': 'Downloading', 'cat': 'books'})
            return {'status': True, 'nzo_ids': [nzo]}

        ol_mock = MagicMock()
        ol_mock.__enter__.return_value = ol_mock
        ol_mock.get.return_value = self._ol_response([{
            'title': 'Dune',
            'author_name': ['Frank Herbert'],
            'first_publish_year': 1965,
            'language': ['eng'],
            'edition_count': 200,
        }])

        with patch.object(usenet_cart, 'AltHub', return_value=alt), \
                patch.object(usenet_cart, 'sab_jobs', side_effect=sab_jobs_fn), \
                patch.object(usenet_cart, 'sab_request', side_effect=sab_request_fn), \
                patch.object(book_requests.requests, 'Session', return_value=ol_mock):
            usenet_cart.poll(self.storage)

        after_queue = book_requests.load_request(self.storage, req['id'])
        self.assertEqual(after_queue['status'], 'downloading')
        self.assertEqual(after_queue['release_id'], id_good)
        self.assertEqual(after_queue['resolved_title'], 'Dune')
        self.assertEqual(after_queue['resolved_author'], 'Frank Herbert')
        self.assertEqual(after_queue['resolved_year'], 1965)
        self.assertEqual(alt.files.call_count, 2)

        # Simulate SABnzbd completing the download
        sab_queue.clear()
        job_dir = self.books / 'Dune'
        epub_file = build_epub(job_dir / 'Dune - Frank Herbert.epub', title='Dune')
        expected_digest = sha256(epub_file)
        sab_history.append({
            'nzo_id': 'SABnzbd_nzo_dune_1',
            'nzb_name': 'althub-' + id_good,
            'category': 'books',
            'status': 'Completed',
            'storage': str(job_dir),
        })

        with patch.object(usenet_cart, 'AltHub', return_value=alt), \
                patch.object(usenet_cart, 'sab_jobs', side_effect=sab_jobs_fn), \
                patch.object(usenet_cart, 'sab_request', side_effect=sab_request_fn):
            usenet_cart.poll(self.storage)

        after_upload = book_requests.load_request(self.storage, req['id'])
        self.assertEqual(after_upload['status'], 'importing')
        self.assertEqual(after_upload['sha256'], [expected_digest])

        # Calibre-Web worker validates readability and imports into Calibre-Web
        calibre_resp = Mock(text='<input name="csrf_token" value="cw-csrf">', url='http://127.0.0.1:8083/')
        calibre_resp.json.return_value = {'location': '/book/77'}
        calibre_session = MagicMock()
        calibre_session.__enter__.return_value = calibre_session
        calibre_session.get.return_value = calibre_resp
        calibre_session.post.return_value = calibre_resp

        with patch.object(import_books.requests, 'Session', return_value=calibre_session):
            import_books.import_inbox(self.storage)

        final_rec = book_requests.load_request(self.storage, req['id'])
        self.assertEqual(final_rec['status'], 'ready')
        self.assertEqual(final_rec['book_ids'], [77])
        self.assertIn('Sync on Kobo', final_rec['status_detail'])

    def test_open_library_unreachable_falls_back_gracefully(self):
        req = self._enqueue('Hyperion', 'Dan Simmons')
        id_good = 'a' * 32
        alt = Mock()
        alt.api_key = self.api_key
        alt.search.return_value = {'results': [
            {'id': id_good, 'title': 'Dan Simmons - Hyperion [EPUB]', 'size_bytes': 900000},
        ]}
        alt.files.return_value = {'id': id_good, 'formats': ['epub'], 'files': [
            {'name': 'Hyperion.epub', 'format': 'epub', 'size_bytes': 900000},
        ]}
        alt.nzb.return_value = ElementTree.fromstring('<nzb><file subject=\'"Hyperion.epub"\'/></nzb>')
        ol_session = Mock()
        ol_session.get.side_effect = requests.Timeout('Open Library timed out')

        sab_req = Mock(return_value={'status': True, 'nzo_ids': ['SABnzbd_nzo_hyp']})
        book_requests.process_usenet_requests(
            self.storage, althub=alt, sab_request_fn=sab_req, sab_jobs_fn=lambda m: [], ol_session=ol_session,
        )
        rec = book_requests.load_request(self.storage, req['id'])
        self.assertEqual(rec['status'], 'downloading')
        self.assertEqual(rec['release_id'], id_good)

    def test_pauses_and_logs_on_no_match_ambiguity_non_epub_and_api_errors(self):
        # 1. No match on altHUB
        req_none = self._enqueue('Obscure Nonexistent Book', 'Unknown Author')
        alt_none = Mock(api_key=self.api_key)
        alt_none.search.return_value = {'results': []}
        ol_empty = Mock()
        ol_empty.get.return_value = self._ol_response([])
        out = io.StringIO()
        with redirect_stdout(out):
            book_requests.process_usenet_requests(
                self.storage, althub=alt_none, sab_request_fn=Mock(), sab_jobs_fn=lambda m: [], ol_session=ol_empty,
            )
        rec_none = book_requests.load_request(self.storage, req_none['id'])
        self.assertEqual(rec_none['status'], 'paused')
        self.assertIn('No matching', rec_none['error'])
        self.assertIn('paused', out.getvalue().lower())
        book_requests.delete_request(self.storage, req_none['id'])

        # 2. Ambiguous Open Library match when author is omitted
        req_amb = self._enqueue('Foundation')
        ol_amb = Mock()
        ol_amb.get.return_value = self._ol_response([
            {'title': 'Foundation', 'author_name': ['Isaac Asimov'], 'first_publish_year': 1951,
             'language': ['eng'], 'edition_count': 50},
            {'title': 'Foundation', 'author_name': ['Peter Ackroyd'], 'first_publish_year': 2011,
             'language': ['eng'], 'edition_count': 40},
        ])
        out = io.StringIO()
        with redirect_stdout(out):
            book_requests.process_usenet_requests(
                self.storage, althub=alt_none, sab_request_fn=Mock(), sab_jobs_fn=lambda m: [], ol_session=ol_amb,
            )
        rec_amb = book_requests.load_request(self.storage, req_amb['id'])
        self.assertEqual(rec_amb['status'], 'paused')
        self.assertIn('author', rec_amb['error'].lower())
        self.assertEqual(len(rec_amb['candidates']), 2)
        book_requests.delete_request(self.storage, req_amb['id'])

        # 3. Inspects up to top 3 candidates and pauses if none have verified EPUB/KEPUB
        req_no_epub = self._enqueue('Dune', 'Frank Herbert')
        alt_no_epub = Mock(api_key=self.api_key)
        alt_no_epub.search.return_value = {
            'results': [
                {'id': f'{i}' * 32, 'title': f'Frank Herbert - Dune [EPUB] v{i}', 'size_bytes': 100000 + i}
                for i in range(1, 6)
            ],
        }
        alt_no_epub.files.return_value = {'id': '1' * 32, 'formats': ['pdf'], 'files': [
            {'name': 'Dune.pdf', 'format': 'pdf', 'size_bytes': 100000},
        ]}
        ol_dune = Mock()
        ol_dune.get.return_value = self._ol_response([{
            'title': 'Dune', 'author_name': ['Frank Herbert'], 'first_publish_year': 1965,
            'language': ['eng'], 'edition_count': 200,
        }])
        out = io.StringIO()
        with redirect_stdout(out):
            book_requests.process_usenet_requests(
                self.storage, althub=alt_no_epub, sab_request_fn=Mock(), sab_jobs_fn=lambda m: [], ol_session=ol_dune,
            )
        self.assertEqual(alt_no_epub.files.call_count, 3)
        rec_no_epub = book_requests.load_request(self.storage, req_no_epub['id'])
        self.assertEqual(rec_no_epub['status'], 'paused')
        self.assertEqual(len(rec_no_epub['candidates']), 3)
        book_requests.delete_request(self.storage, req_no_epub['id'])

        # 4. altHUB API error redacts secrets and pauses
        req_err = self._enqueue('Dune', 'Frank Herbert')
        alt_err = Mock(api_key=self.api_key)
        alt_err.search.side_effect = althub_api.AltHubError(
            f'altHUB API error 429: key {self.api_key} https://api.althub.co.za/getnzb/abc?r=tok',
        )
        out = io.StringIO()
        with redirect_stdout(out):
            book_requests.process_usenet_requests(
                self.storage, althub=alt_err, sab_request_fn=Mock(), sab_jobs_fn=lambda m: [], ol_session=ol_dune,
            )
        rec_err = book_requests.load_request(self.storage, req_err['id'])
        self.assertEqual(rec_err['status'], 'paused')
        self.assertNotIn(self.api_key, rec_err['error'])
        self.assertNotIn('getnzb', rec_err['error'])
        self.assertNotIn(self.api_key, out.getvalue())

    def test_sabnzbd_failure_pauses_and_retry_resets_to_queued(self):
        req = book_requests.save_request(self.storage, {
            'id': book_requests.new_request_id(),
            'title': 'Dune',
            'author': 'Frank Herbert',
            'status': 'downloading',
            'release_id': 'a' * 32,
            'nzo_id': 'SABnzbd_nzo_fail_1',
        })
        alt = Mock(api_key=self.api_key)
        failed_history = [{
            'nzo_id': 'SABnzbd_nzo_fail_1',
            'category': 'books',
            'status': 'Failed',
            'fail_message': f'Article missing https://api.althub.co.za/getnzb?apikey={self.api_key}',
        }]
        out = io.StringIO()
        with redirect_stdout(out):
            book_requests.process_usenet_requests(
                self.storage,
                althub=alt,
                sab_request_fn=Mock(),
                sab_jobs_fn=lambda mode: failed_history if mode == 'history' else [],
            )
        paused = book_requests.load_request(self.storage, req['id'])
        self.assertEqual(paused['status'], 'paused')
        self.assertIn('Article missing', paused['error'])
        self.assertNotIn(self.api_key, paused['error'])
        self.assertNotIn(self.api_key, out.getvalue())

        # Retry resets paused -> queued
        service = book_requests.BookRequestService(self.storage, books_dir=self.root / 'books', state_dir=self.root)
        kind, _, _ = service.handle_retry(req['id'])
        self.assertEqual(kind, 'info')
        retried = book_requests.load_request(self.storage, req['id'])
        self.assertEqual(retried['status'], 'queued')
        self.assertEqual(retried['error'], '')
        self.assertEqual(retried['release_id'], '')

        # Dismiss on ready removes from storage
        retried['status'] = 'ready'
        book_requests.save_request(self.storage, retried)
        service.handle_dismiss(req['id'])
        self.assertIsNone(book_requests.load_request(self.storage, req['id']))

    def test_unreadable_or_drm_epub_is_paused_and_not_uploaded(self):
        drm_xml = (
            '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
            'xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
            '<enc:EncryptedData>'
            '<enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
            '<enc:CipherData><enc:CipherReference URI="OEBPS/chapter1.xhtml"/></enc:CipherData>'
            '</enc:EncryptedData></encryption>'
        )
        font_obf_xml = (
            '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
            'xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
            '<enc:EncryptedData>'
            '<enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
            '<enc:CipherData><enc:CipherReference URI="OEBPS/fonts/body.ttf"/></enc:CipherData>'
            '</enc:EncryptedData></encryption>'
        )
        # Font obfuscation only should validate cleanly
        ok_epub = build_epub(self.root / 'font-obf.epub', encryption_xml=font_obf_xml)
        book_requests.validate_epub_readability(ok_epub)

        for idx, kwargs in enumerate((
            {'encryption_xml': drm_xml},
            {'corrupt_zip': True},
            {'binary_chapter': True},
            {'rights_xml': True},
        )):
            with self.subTest(case=idx):
                storage = MemoryStorage()
                bad_file = build_epub(self.root / f'bad-{idx}.epub', **kwargs)
                digest = sha256(bad_file)
                storage.put('inbox/' + digest, bad_file, digest, name=bad_file.name)
                req = book_requests.save_request(storage, {
                    'id': book_requests.new_request_id(),
                    'title': 'Broken Book',
                    'status': 'importing',
                    'sha256': [digest],
                    'files': {digest: bad_file.name},
                })
                calibre_session = MagicMock()
                calibre_session.__enter__.return_value = calibre_session
                out = io.StringIO()
                with patch.object(import_books.requests, 'Session', return_value=calibre_session), redirect_stdout(out):
                    import_books.import_inbox(storage)
                calibre_session.post.assert_not_called()
                paused = book_requests.load_request(storage, req['id'])
                self.assertEqual(paused['status'], 'paused')
                self.assertTrue(paused['error'])
                self.assertIn('paused', out.getvalue().lower())


class ManifestContractTests(unittest.TestCase):
    def test_caddyfile_routes_request_paths_to_8084_and_keeps_calibre_default(self):
        caddy = (ROOT / 'apps/calibre-web/Caddyfile').read_text()
        self.assertIn('path /request /request/*', caddy)
        self.assertIn('reverse_proxy calibre-web:8084', caddy)
        self.assertIn('reverse_proxy calibre-web:8083', caddy)

    def test_calibre_web_stack_exposes_8084_mounts_library_ro_and_preserves_restricted_security(self):
        docs = list(yaml.safe_load_all((ROOT / 'apps/calibre-web/stack.yaml').read_text()))
        svc = next(d for d in docs if d['kind'] == 'Service')
        self.assertIn({'name': 'request', 'port': 8084, 'targetPort': 8084}, svc['spec']['ports'])

        cw_netpol = next(d for d in docs if d['kind'] == 'NetworkPolicy' and d['metadata']['name'] == 'calibre-web')
        self.assertEqual(cw_netpol['spec']['ingress'][0]['ports'], [
            {'protocol': 'TCP', 'port': 8083},
            {'protocol': 'TCP', 'port': 8084},
        ])

        edge_netpol = next(d for d in docs if d['kind'] == 'NetworkPolicy' and d['metadata']['name'] == 'edge-upstream')
        self.assertEqual(edge_netpol['spec']['egress'][0]['ports'], [
            {'protocol': 'TCP', 'port': 8083},
            {'protocol': 'TCP', 'port': 8084},
        ])

        deploy = next(d for d in docs if d['kind'] == 'Deployment')
        pod_spec = deploy['spec']['template']['spec']
        self.assertTrue(pod_spec['securityContext']['runAsNonRoot'])
        for container in pod_spec['initContainers'] + pod_spec['containers']:
            self.assertIn('@sha256:', container['image'])
            sc = container['securityContext']
            self.assertFalse(sc['allowPrivilegeEscalation'])
            self.assertTrue(sc['readOnlyRootFilesystem'])
            self.assertEqual(sc['capabilities'], {'drop': ['ALL']})

        inbox = next(c for c in pod_spec['containers'] if c['name'] == 'books-inbox')
        self.assertIn({'name': 'library', 'mountPath': '/books', 'readOnly': True}, inbox['volumeMounts'])

    def test_books_kustomization_includes_book_requests(self):
        kust = yaml.safe_load((ROOT / 'integrations/books/kustomization.yaml').read_text())
        self.assertIn('book_requests.py', kust['configMapGenerator'][0]['files'])


if __name__ == '__main__':
    unittest.main()
