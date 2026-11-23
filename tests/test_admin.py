"""The back office: one password stands between the public and the working files.

The demo hides the operator's documents on purpose, so the area that shows them is
the one place where a missing check is a leak rather than a bug. These checks pin
the door: no password configured, no area; no cookie, no dashboard; a cookie we did
not sign, no dashboard; and the actions behind it are guarded the same way.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import admin  # noqa: E402
import app  # noqa: E402
import intake  # noqa: E402
import settings  # noqa: E402

PASSWORD = 'correct-horse-battery'


def isolate() -> None:
    root = Path(tempfile.mkdtemp())
    settings.UPLOADS = root / 'uploads'
    settings.PENDING = root / 'pending'
    settings.INBOX = root / 'inbox'
    settings.INBOX_DONE = settings.INBOX / 'processed'
    settings.CONFIRMED = root / 'confirmed.jsonl'
    settings.TRACES = root / 'traces'
    for directory in (settings.UPLOADS, settings.PENDING, settings.INBOX, settings.INBOX_DONE):
        directory.mkdir(parents=True, exist_ok=True)
    settings.CONFIRMED.write_text('', encoding='utf-8')
    settings.DEMO_MODE = True
    settings.ADMIN_PASSWORD = PASSWORD
    settings.ADMIN_SECRET = 'a-secret-for-the-test'
    settings.ADMIN_TTL = 3600
    settings.ADMIN_ATTEMPTS = 3
    settings.ADMIN_ATTEMPT_WINDOW = 3600
    admin.reset_attempts()


def seed_working_document(doc_id: str = 'abcdef0123') -> str:
    """A document of ours: no demo session, so the public demo must not show it."""
    meta = {
        'id': doc_id,
        'filename': 'our-working-invoice.jpg',
        'uploaded_at': '2026-11-23T01:00:00',
        'suffix': '.jpg',
        'source': 'upload',
        'parsed': {
            'type': 'invoice_ua',
            'type_label': 'Ukrainian invoice',
            'confidence': 0.81,
            'issues': [],
            'fields': {
                'supplier': {'value': 'ТОВ «Наш постачальник»', 'confidence': 0.9},
                'total': {'value': 11800.0, 'confidence': 0.8},
                'currency': {'value': 'UAH', 'confidence': 0.9},
            },
        },
        'items': [],
        'text_preview': 'Рахунок',
    }
    (settings.PENDING / f'{doc_id}.json').write_text(
        json.dumps(meta, ensure_ascii=False), encoding='utf-8'
    )
    (settings.UPLOADS / f'{doc_id}.jpg').write_bytes(b'\xff\xd8\xff')
    return doc_id


def signed_in(client: TestClient) -> TestClient:
    client.post('/admin/login', data={'password': PASSWORD}, follow_redirects=False)
    return client


def test_without_a_configured_password_the_area_does_not_exist():
    isolate()
    settings.ADMIN_PASSWORD = ''
    with TestClient(app.app) as client:
        assert client.get('/admin', follow_redirects=False).status_code == 404
        assert client.get('/admin/login', follow_redirects=False).status_code == 404
        assert client.post('/admin/login', data={'password': ''}).status_code == 404


def test_the_dashboard_is_behind_the_password():
    isolate()
    with TestClient(app.app) as client:
        response = client.get('/admin', follow_redirects=False)
        assert response.status_code == 303
        assert response.headers['location'].endswith('/admin/login')


def test_a_wrong_password_does_not_sign_in():
    isolate()
    with TestClient(app.app) as client:
        response = client.post(
            '/admin/login', data={'password': 'nope'}, follow_redirects=False
        )
        assert response.status_code == 303
        assert 'error=' in response.headers['location']
        assert admin.COOKIE not in response.cookies
        assert client.get('/admin', follow_redirects=False).status_code == 303


def test_a_forged_or_expired_cookie_is_refused():
    isolate()
    assert not admin.valid('9999999999.not-a-signature')
    assert not admin.valid('garbage')
    assert not admin.valid(admin.issue(now=0))  # signed, but long expired
    assert admin.valid(admin.issue())
    with TestClient(app.app) as client:
        client.cookies.set(admin.COOKIE, '9999999999.not-a-signature')
        assert client.get('/admin', follow_redirects=False).status_code == 303


def test_guessing_is_slow():
    isolate()
    with TestClient(app.app) as client:
        for _ in range(settings.ADMIN_ATTEMPTS):
            client.post('/admin/login', data={'password': 'nope'}, follow_redirects=False)
        response = client.post(
            '/admin/login', data={'password': PASSWORD}, follow_redirects=False
        )
        assert 'error=too' in response.headers['location']
        assert admin.COOKIE not in response.cookies


def test_the_owner_sees_the_documents_the_demo_hides():
    isolate()
    doc_id = seed_working_document()
    with TestClient(app.app) as client:
        assert client.get('/api/documents').json() == []
        signed_in(client)
        page = client.get('/admin')
        assert page.status_code == 200
        assert 'our-working-invoice.jpg' in page.text
        assert doc_id in page.text


def test_a_re_run_goes_through_the_pipeline_from_the_back_office():
    isolate()
    doc_id = seed_working_document()
    calls: list[tuple] = []

    def fake_process(*args, **kwargs):
        calls.append((args, kwargs))
        return {'id': doc_id}

    original = intake._process
    intake._process = fake_process
    try:
        with TestClient(app.app) as client:
            assert client.post(
                f'/admin/reprocess/{doc_id}', follow_redirects=False
            ).status_code == 303
            assert calls == []

            signed_in(client)
            response = client.post(f'/admin/reprocess/{doc_id}', follow_redirects=False)
            assert response.status_code == 303
            assert response.headers['location'] == f'/admin?rerun={doc_id}'
            assert len(calls) == 1
            args, kwargs = calls[0]
            assert args[0] == doc_id
            assert kwargs['persist'] is True
    finally:
        intake._process = original


def test_a_re_run_of_an_unknown_document_is_a_404():
    isolate()
    with TestClient(app.app) as client:
        signed_in(client)
        assert client.post('/admin/reprocess/ffffffffff').status_code == 404
        assert client.post('/admin/reprocess/..%2f..%2fetc').status_code == 404


def test_the_trace_page_hides_without_a_cookie():
    isolate()
    doc_id = seed_working_document()
    trace_dir = settings.TRACES / doc_id
    trace_dir.mkdir(parents=True, exist_ok=True)
    (trace_dir / 'trace.jsonl').write_text(
        json.dumps({'step': 'extract', 'duration_ms': 12.5}) + '\n', encoding='utf-8'
    )
    with TestClient(app.app) as client:
        assert client.get(f'/admin/trace/{doc_id}', follow_redirects=False).status_code == 303
        signed_in(client)
        page = client.get(f'/admin/trace/{doc_id}')
        assert page.status_code == 200
        assert 'extract' in page.text


def test_the_public_pages_do_not_link_to_the_back_office():
    isolate()
    with TestClient(app.app) as client:
        for page in ('/', '/app'):
            body = client.get(page).text
            assert '/admin' not in body


def test_signing_out_ends_the_session():
    isolate()
    with TestClient(app.app) as client:
        signed_in(client)
        assert client.get('/admin').status_code == 200
        client.post('/admin/logout', follow_redirects=False)
        assert client.get('/admin', follow_redirects=False).status_code == 303
