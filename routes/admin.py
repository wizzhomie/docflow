"""The back office: everything the public demo hides, behind one password.

The dashboard is rendered on the server instead of asking the page to fetch a JSON
API: an "all documents" endpoint would be one more public address that answers
questions it must not, and the guard here is a single decorator-shaped check at the
top of every route.
"""
from __future__ import annotations

import json
from datetime import datetime
from html import escape

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import admin
import docstore
import impact
import intake
import settings

router = APIRouter()

MAX_ROWS = 200


def _client(request: Request) -> str:
    """The address a login attempt is counted against."""
    forwarded = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    return forwarded or (request.client.host if request.client else 'unknown')


def _template(name: str) -> str:
    return (settings.BASE / 'templates' / name).read_text(encoding='utf-8')


def _no_store(html: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        html, status_code=status, headers={'Cache-Control': 'no-store, must-revalidate'}
    )


def _guard(request: Request) -> None:
    """404, not 403: an area that is not configured must not advertise itself."""
    if not admin.enabled():
        raise HTTPException(404, 'Not found')


def _signed_in(request: Request) -> bool:
    return admin.enabled() and admin.signed_in(request)


# --- formatting ------------------------------------------------------------------


def _money(row: dict) -> str:
    fields = row.get('fields') or {}
    total = fields.get('total')
    if total in (None, ''):
        return '—'
    currency = fields.get('currency') or ''
    try:
        text = f'{float(total):,.2f}'
    except (TypeError, ValueError):
        text = str(total)
    return f'{text} {currency}'.strip()


def _when(value: str | None) -> str:
    """`2026-11-21T05:20:24` reads as a date and a time, not as a stamp."""
    if not value:
        return '—'
    try:
        moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return escape(str(value))
    return moment.strftime('%Y-%m-%d %H:%M')


def _percent(value) -> str:
    try:
        return f'{float(value) * 100:.0f}%'
    except (TypeError, ValueError):
        return '—'


def _text(value, limit: int = 40) -> str:
    text = '' if value is None else str(value)
    if len(text) > limit:
        text = text[: limit - 1] + '…'
    return escape(text)


def _actions(row: dict) -> str:
    doc_id = _text(row.get('id'), 40)
    return (
        f'<a class="act" href="/files/{doc_id}" target="_blank" rel="noopener">open</a>'
        f'<form method="post" action="/admin/reprocess/{doc_id}" class="inline">'
        '<button class="act" type="submit">re-run</button></form>'
        f'<a class="act" href="/admin/trace/{doc_id}">trace</a>'
    )


def _row(cells: list[str]) -> str:
    return '<tr>' + ''.join(f'<td>{cell}</td>' for cell in cells) + '</tr>'


def _pending_table(rows: list[dict]) -> str:
    if not rows:
        return '<p class="empty">The queue is empty.</p>'
    body = ''.join(
        _row(
            [
                _text(row.get('filename')),
                _text(row.get('doc_type') or '—'),
                _text((row.get('fields') or {}).get('supplier')),
                _money(row),
                _percent(row.get('confidence')),
                _text(row.get('source')),
                _when(row.get('uploaded_at')),
                _actions(row),
            ]
        )
        for row in rows
    )
    return (
        '<table><thead><tr>'
        '<th>File</th><th>Type</th><th>Supplier</th><th>Amount</th>'
        '<th>Confidence</th><th>Source</th><th>Uploaded</th><th></th>'
        f'</tr></thead><tbody>{body}</tbody></table>'
    )


def _confirmed_table(rows: list[dict]) -> str:
    if not rows:
        return '<p class="empty">Nothing has been confirmed yet.</p>'
    body = ''.join(
        _row(
            [
                _text(row.get('filename')),
                _text(row.get('doc_type') or '—'),
                _text((row.get('fields') or {}).get('supplier')),
                _money(row),
                _percent(row.get('confidence')),
                _text(row.get('destination') or '—'),
                _text(row.get('source')),
                _when(row.get('confirmed_at')),
                _actions(row),
            ]
        )
        for row in rows
    )
    return (
        '<table><thead><tr>'
        '<th>File</th><th>Type</th><th>Supplier</th><th>Amount</th>'
        '<th>Confidence</th><th>Goes to</th><th>Source</th><th>Confirmed</th><th></th>'
        f'</tr></thead><tbody>{body}</tbody></table>'
    )


def _stats_cards(pending: list[dict], confirmed: list[dict]) -> str:
    report = impact.build_impact(confirmed, settings.MANUAL_BASELINE_MINUTES)
    # The impact report already counts accuracy in percent, while a confidence is
    # a fraction. Totals are not summed across the cards: the documents do not all
    # carry the same currency, and one number over two currencies is a wrong number.
    accuracy = report.get('field_accuracy') or 0
    cards = [
        ('Documents', str(len(confirmed))),
        ('Waiting', str(len(pending))),
        ('Field accuracy', f'{float(accuracy):.1f}%'),
        ('Time saved', f'{report.get("time_saved_minutes", 0)} min'),
    ]
    return ''.join(
        f'<div class="card"><b>{escape(value)}</b><span>{escape(title)}</span></div>'
        for title, value in cards
    )


# --- pages -----------------------------------------------------------------------


@router.get('/admin/login', response_class=HTMLResponse)
def login_page(request: Request, error: str = ''):
    _guard(request)
    if _signed_in(request):
        return RedirectResponse('/admin', status_code=303)
    page = _template('admin-login.html')
    page = page.replace('{{ERROR}}', _text(error, 200) if error else '')
    page = page.replace('{{HIDDEN}}', '' if error else 'hidden')
    return _no_store(page)


@router.post('/admin/login')
async def login_submit(request: Request):
    _guard(request)
    client = _client(request)
    if admin.throttled(client):
        return RedirectResponse('/admin/login?error=too+many+attempts', status_code=303)
    form = await request.form()
    password = str(form.get('password') or '')
    if not admin.check_password(password):
        admin.note_attempt(client)
        return RedirectResponse('/admin/login?error=wrong+password', status_code=303)
    admin.forget_attempts(client)
    response = RedirectResponse('/admin', status_code=303)
    response.set_cookie(
        admin.COOKIE,
        admin.issue(),
        max_age=settings.ADMIN_TTL,
        httponly=True,
        samesite='lax',
        secure=request.url.scheme == 'https',
        path='/',
    )
    return response


@router.post('/admin/logout')
def logout(request: Request):
    _guard(request)
    response = RedirectResponse('/admin/login', status_code=303)
    response.delete_cookie(admin.COOKIE, path='/')
    return response


@router.get('/admin', response_class=HTMLResponse)
def dashboard(request: Request, rerun: str = ''):
    _guard(request)
    if not _signed_in(request):
        return RedirectResponse('/admin/login', status_code=303)
    pending = docstore._pending_documents(MAX_ROWS)
    confirmed = list(reversed(docstore._read_confirmed()))[:MAX_ROWS]
    page = _template('admin.html')
    page = page.replace('{{CARDS}}', _stats_cards(pending, confirmed))
    page = page.replace('{{PENDING}}', _pending_table(pending))
    page = page.replace('{{CONFIRMED}}', _confirmed_table(confirmed))
    page = page.replace('{{RERUN}}', _rerun_note(rerun))
    return _no_store(page)


def _rerun_note(doc_id: str) -> str:
    """What the last re-run found, right above the tables it changed."""
    if not doc_id:
        return ''
    meta = _meta(doc_id)
    if not meta:
        return ''
    parsed = meta.get('parsed') or {}
    fields = {key: entry.get('value') for key, entry in (parsed.get('fields') or {}).items()}
    shown = ', '.join(f'{name}: {value}' for name, value in fields.items() if value not in (None, ''))
    issues = parsed.get('issues') or []
    return (
        '<div class="note"><b>Re-ran '
        f'{_text(meta.get("filename") or doc_id)}</b>'
        f'<div class="muted">{escape(shown) or "no fields"}</div>'
        f'<div class="muted">Confidence {_percent(parsed.get("confidence"))} · '
        f'issues: {escape(", ".join(issues)) if issues else "none"}</div></div>'
    )


@router.post('/admin/reprocess/{doc_id}')
def reprocess(doc_id: str, request: Request):
    _guard(request)
    if not _signed_in(request):
        return RedirectResponse('/admin/login', status_code=303)
    path = _stored_file(doc_id)
    if path is None:
        raise HTTPException(404, 'Not found')
    meta = _meta(doc_id) or {}
    extra = {'session': meta['session']} if meta.get('session') else None
    intake._process(
        doc_id,
        meta.get('filename') or path.name,
        path,
        source=meta.get('source') or 'upload',
        extra=extra,
        persist=True,
    )
    return RedirectResponse(f'/admin?rerun={doc_id}', status_code=303)


@router.get('/admin/trace/{doc_id}', response_class=HTMLResponse)
def trace_page(doc_id: str, request: Request):
    _guard(request)
    if not _signed_in(request):
        return RedirectResponse('/admin/login', status_code=303)
    page = _template('admin-trace.html')
    page = page.replace('{{ID}}', _text(doc_id, 40))
    page = page.replace('{{TRACE}}', escape(_trace_text(doc_id)))
    return _no_store(page)


# --- storage helpers -------------------------------------------------------------


def _stored_file(doc_id: str):
    if not settings.DEMO_ID_RE.fullmatch(doc_id):
        return None
    for suffix in settings.ALLOWED:
        candidate = settings.UPLOADS / f'{doc_id}{suffix}'
        if candidate.is_file():
            return candidate
    return None


def _meta(doc_id: str) -> dict | None:
    """The pending snapshot of a document, which confirm leaves in place."""
    path = docstore._meta_path(doc_id)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
    return None


def _trace_text(doc_id: str) -> str:
    path = settings.TRACES / doc_id / 'trace.jsonl'
    if not path.exists():
        return 'No trace for this document: it was processed before tracing was on.'
    lines = []
    for raw in path.read_text(encoding='utf-8').splitlines():
        try:
            step = json.loads(raw)
        except ValueError:
            continue
        name = step.get('step') or '?'
        duration = step.get('duration_ms')
        tail = f' · {duration} ms' if isinstance(duration, (int, float)) else ''
        error = step.get('error') or ''
        lines.append(f'{name}{tail}{(" · " + str(error)) if error else ""}')
    return '\n'.join(lines) or 'The trace is empty.'
