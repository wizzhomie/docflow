"""Everything that turns an incoming file into a pending document.

Three doors lead in — an upload, the watched folder, the mailbox — and all three
end in `_process`, so a document that arrives by e-mail is recognised, reviewed
and routed exactly like one dropped into the folder.
"""
import asyncio
import copy
import json
import logging
import shutil
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path

import docstore
import mailbox
import profiles
import settings
from extractor import extract_text, parse_invoice, parse_items, revise
from tracing import trace

logger = logging.getLogger('docflow')


class ExtractionBusy(RuntimeError):
    """Every extraction slot is taken by someone else.

    Raised instead of waiting forever: the upload route turns it into a 503 with
    a `Retry-After`, so a burst sees a fast, honest refusal while the documents
    already being read still get the CPU.
    """


class _Gate:
    """A bounded number of extractions at once, readable from any thread.

    A `threading.Semaphore` would be simpler, but its size is fixed when it is
    built, and the knob here is a settings value like every other one. The
    condition also makes the waiting time countable, so a caller can decide how
    long "busy" may last before it is told to come back.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._active = 0

    def acquire(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._active >= max(1, settings.EXTRACTIONS):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
            self._active += 1
            return True

    def release(self) -> None:
        with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify()

    def active(self) -> int:
        with self._condition:
            return self._active


GATE = _Gate()


def _pdf_page_count(path: Path) -> int | None:
    """Pages in a PDF, or None when it is not a PDF or cannot be read.

    pypdf walks the page tree without extracting text, so the check costs
    milliseconds even for a document that would take minutes to read.
    """
    if path.suffix.lower() != '.pdf':
        return None
    try:
        from pypdf import PdfReader

        return len(PdfReader(str(path)).pages)
    except Exception:  # noqa: BLE001 - an unreadable PDF is a parse problem, not a limit
        return None


def _document_problem(path: Path, size: int | None = None) -> str | None:
    """Why this file must not be processed, or None when it may be.

    The rule lives here once, and each entry point decides what to do with the
    answer: the upload refuses with 413, the watched folder leaves the file
    alone, the mailbox ignores the attachment.
    """
    actual = path.stat().st_size if size is None else size
    if actual > settings.MAX_UPLOAD_BYTES:
        return f'file is larger than {settings.MAX_UPLOAD_MB:g} MB'
    pages = _pdf_page_count(path)
    if pages is not None and pages > settings.MAX_PDF_PAGES:
        return f'PDF has {pages} pages, the limit is {settings.MAX_PDF_PAGES}'
    return None


def _field_values(parsed: dict) -> dict:
    """Compact view of a parsed record: what the rules or the model settled on."""
    values = {}
    for name, field in (parsed.get('fields') or {}).items():
        if isinstance(field, dict):
            values[name] = field.get('value')
        else:
            values[name] = field
    return values


def _field_sources(parsed: dict) -> dict:
    sources = {}
    for name, field in (parsed.get('fields') or {}).items():
        if isinstance(field, dict):
            sources[name] = {
                'source': field.get('source'),
                'confidence': field.get('confidence'),
                'provenance': field.get('provenance'),
            }
    return sources


def _process(
    doc_id: str,
    filename: str,
    path: Path,
    source: str = 'upload',
    extra: dict | None = None,
    persist: bool = True,
    defer_meaning: bool = False,
) -> dict:
    tracer = trace(doc_id)
    try:
        return _process_traced(
            doc_id, filename, path, source, extra, persist, tracer,
            defer_meaning=defer_meaning,
        )
    finally:
        tracer.close()


def _process_traced(
    doc_id: str,
    filename: str,
    path: Path,
    source: str,
    extra: dict | None,
    persist: bool,
    tracer,
    defer_meaning: bool = False,
) -> dict:
    size = path.stat().st_size if path.exists() else None
    tracer.step(
        'accept',
        inputs={'filename': filename, 'source': source, 'suffix': path.suffix.lower()},
        outputs={'bytes': size},
    )
    with tracer.timed('extract', inputs={'path': str(path)}) as step:
        text = extract_text(path)
        step['outputs'] = {
            'chars': len(text),
            'lines': len(text.splitlines()),
            'head': text[:600],
        }
    items = parse_items(text)
    # First pass to get tax_id/supplier for supplier profile
    parsed_preview = parse_invoice(text, items=items)
    tracer.step(
        'parse_preview',
        outputs={'values': _field_values(parsed_preview), 'type': parsed_preview.get('type')},
    )
    preview_tax_id = parsed_preview['fields'].get('tax_id', {}).get('value')
    preview_supplier = parsed_preview['fields'].get('supplier', {}).get('value')
    # Second pass with supplier profile
    with tracer.timed('parse', inputs={'tax_id': preview_tax_id, 'supplier': preview_supplier}) as step:
        parsed = parse_invoice(
            text, items=items, tax_id=preview_tax_id, supplier_name=preview_supplier
        )
        step['outputs'] = {
            'values': _field_values(parsed),
            'items_count': len(items),
            'items': items[:6],
            'type': parsed.get('type'),
            'issues': parsed.get('issues'),
        }
    queued_meaning = settings.MEANING != 'off' and defer_meaning
    if queued_meaning:
        # The model step is scheduled by the caller and runs after the response has
        # been sent, so its latency belongs to nobody's request. `finish_meaning`
        # merges what it finds through the same invariants; until then the record
        # carries the rules' values, which is a complete answer on its own.
        meta_meaning = {'mode': settings.MEANING, 'state': 'queued'}
        # The model runs after this trace is closed, so say so: a reader must not
        # conclude from the trace that the layer was never asked.
        tracer.step('meaning_deferred', outputs={'state': 'queued', 'mode': settings.MEANING})
    elif settings.MEANING != 'off':
        # The model only says where the value is printed; a pointer whose text is
        # not on that line is dropped and the parser's value stays. The merge is in
        # place, so a failure after it would leave a value no invariant has seen:
        # keep the parser's record and put it back if anything in the layer raises.
        snapshot = copy.deepcopy(parsed)
        try:
            import meaning

            # The model is asked only about the fields the rules could not vouch
            # for: a value the code already approved does not need a second reader,
            # and every field asked for lengthens the answer, which is the slow part.
            asked = meaning.gaps(parsed)
            resolved = meaning.apply(
                parsed, text, shadow=settings.MEANING == 'shadow', fields=asked,
                tracer=tracer,
            )
            if settings.MEANING == 'on':
                # A pointer can name a real line and still the wrong one (the VAT
                # line as the total), so the changed fields go back through the
                # invariants before anyone sees them.
                parsed = revise(parsed, items, profiles.get_profile(parsed.get('type')))
                tracer.step(
                    'invariants',
                    outputs={
                        'values': _field_values(parsed),
                        'sources': _field_sources(parsed),
                        'issues': parsed.get('issues'),
                        'confidence': parsed.get('confidence'),
                    },
                )
            meta_meaning = {
                'mode': settings.MEANING,
                'asked': asked,
                'fields': {
                    name: {'line': item.line, 'text': item.text}
                    for name, item in resolved.items()
                },
            }
        except Exception as error:  # noqa: BLE001 - the model must never break intake
            logger.warning('meaning layer skipped: %s', error)
            tracer.step('meaning_failed', error=str(error))
            parsed.clear()
            parsed.update(snapshot)
            meta_meaning = None
    else:
        meta_meaning = None
    meta = {
        'id': doc_id,
        'filename': filename,
        'uploaded_at': docstore._now(),
        'parsed': parsed,
        'items': items,
        'text_preview': text[:4000],
        'suffix': path.suffix.lower(),
        'source': source,
    }
    if meta_meaning is not None:
        meta['meaning'] = meta_meaning
    if extra:
        meta.update(extra)
    if persist:
        # Signed in, the document's state is the row in the database, and a pending
        # JSON next to it would be a second truth to keep in sync.
        docstore._meta_path(doc_id).write_text(
            json.dumps(meta, ensure_ascii=False), encoding='utf-8'
        )
        tracer.step('persist', outputs={'path': str(docstore._meta_path(doc_id))})
    if queued_meaning:
        # The extracted text goes to the caller that schedules the model step, and is
        # not stored: the record keeps a preview and the original file is on disk, so
        # keeping a second full copy would only widen what a leak costs.
        meta['_source_text'] = text
    return meta


def finish_meaning(meta: dict, text: str, person: dict | None = None) -> dict:
    """The model step, run after the response instead of inside it.

    Best effort by design: a step that is lost leaves the rules' values in place, and
    those are a complete answer. What must not happen is a value no invariant has
    seen, so the merge goes back through `revise` exactly as the synchronous path did.
    """
    if settings.MEANING == 'off' or not text or not meta:
        return {}
    parsed = meta.get('parsed') or {}
    if not parsed.get('fields'):
        return {}
    try:
        import meaning

        asked = meaning.gaps(parsed)
        if not asked:
            return {}
        shadow = settings.MEANING == 'shadow'
        resolved = meaning.apply(parsed, text, shadow=shadow, fields=asked)
        if not resolved:
            return {}
        if not shadow:
            parsed = revise(parsed, meta.get('items'), profiles.get_profile(parsed.get('type')))
            meta['parsed'] = parsed
        meta['meaning'] = {
            'mode': settings.MEANING,
            'state': 'done',
            'asked': asked,
            'fields': {
                name: {'line': item.line, 'text': item.text}
                for name, item in resolved.items()
            },
        }
    except Exception as error:  # noqa: BLE001 - the model must never break intake
        logger.warning(
            'meaning layer: deferred step failed for %s: %s', meta.get('id'), error)
        return {}
    meta.pop('_source_text', None)
    _save_meaning(meta, person)
    return meta['meaning']['fields']


def _save_meaning(meta: dict, person: dict | None) -> None:
    """Write the improved parse back where the document lives, if it is still ours."""
    doc_id = str(meta.get('id') or '')
    if not doc_id:
        return
    try:
        if person is not None:
            import pg_documents

            pg_documents.update_meaning(person, doc_id, meta['parsed'])
            return
        path = docstore._meta_path(doc_id)
        if not path.exists():
            return
        if doc_id in {str(row.get('id')) for row in docstore._read_confirmed()}:
            # A person confirmed the document while the model was reading it. Their
            # record is the truth and it is already written; changing the pending
            # file now would leave two different answers on disk.
            return
        # Written aside and moved into place: the review page may be reading this
        # file at the same moment, and a half-written record is worse than a stale one.
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
    except Exception as error:  # noqa: BLE001 - a failed write must not take a worker down
        logger.warning(
            'meaning layer: could not record the deferred result for %s: %s', doc_id, error)


async def process_async(
    doc_id: str,
    filename: str,
    path: Path,
    source: str = 'upload',
    extra: dict | None = None,
    persist: bool = True,
    defer_meaning: bool = False,
) -> dict:
    """`_process` off the event loop, behind the extraction gate.

    Reading a scan takes tens of seconds and happens in Python and Tesseract, so
    running it in the event loop stopped the whole service — health checks
    included — for the length of one upload. The work goes to a worker thread;
    the gate keeps at most `settings.EXTRACTIONS` of them running at once.
    """
    acquired = await asyncio.to_thread(GATE.acquire, settings.EXTRACTION_WAIT_SECONDS)
    if not acquired:
        raise ExtractionBusy(
            f'all {settings.EXTRACTIONS} extraction slot(s) are busy'
        )
    try:
        return await asyncio.to_thread(
            _process, doc_id, filename, path, source=source, extra=extra, persist=persist,
            defer_meaning=defer_meaning,
        )
    finally:
        GATE.release()


def _process_guarded(*args, **kwargs) -> dict:
    """The same gate for a caller that is already on a worker thread."""
    if not GATE.acquire(settings.EXTRACTION_WAIT_SECONDS):
        raise ExtractionBusy(f'all {settings.EXTRACTIONS} extraction slot(s) are busy')
    try:
        return _process(*args, **kwargs)
    finally:
        GATE.release()


def _ingest_folder_once() -> list[dict]:
    """Pick up documents dropped into the intake folder.

    A file younger than two seconds is skipped: a copy that is still being
    written must not be parsed half-done. Handled files are moved aside so a
    restart does not process them twice.
    """
    handled: list[dict] = []
    now = time.time()
    for path in sorted(settings.INBOX.iterdir()):
        if not path.is_file() or path.suffix.lower() not in settings.ALLOWED:
            continue
        try:
            if now - path.stat().st_mtime < 2:
                continue
            problem = _document_problem(path)
            if problem:
                # Left where it is: the folder is watched, not queued, and a
                # skipped file costs one stat per pass, not a retry that copies it.
                logger.warning('intake skipped: %s', problem)
                continue
            doc_id = uuid.uuid4().hex[:10]
            target = settings.UPLOADS / f'{doc_id}{path.suffix.lower()}'
            shutil.copyfile(path, target)
            _process_guarded(doc_id, path.name, target, source='folder')
            path.replace(settings.INBOX_DONE / f'{path.stem}-{doc_id}{path.suffix.lower()}')
            handled.append({'id': doc_id, 'filename': path.name})
        except Exception:
            # A broken file must not stop the folder from being watched.
            continue
    return handled


async def _folder_watcher() -> None:
    while True:
        # A broken folder must not stop the watch: the next pass tries again.
        with suppress(Exception):
            # Parsing a scan is seconds of CPU: the watch keeps running, the
            # event loop does not wait for it.
            await asyncio.to_thread(_ingest_folder_once)
        await asyncio.sleep(3)


def _mailbox_poll_once() -> dict:
    """Take the attachments of new mail through the same path as an upload.

    A document that arrives by e-mail is not special: it is recognised, put in
    the review queue and routed exactly like a dropped file. The only difference
    is the provenance kept in the meta file.
    """

    def handler(attachment: dict, message: dict):
        suffix = Path(attachment['filename']).suffix.lower()
        if suffix not in settings.ALLOWED:
            return None
        if len(attachment['data']) > settings.MAX_UPLOAD_BYTES:
            # Ignored on purpose, not retried: a message that can never be
            # ingested would otherwise come back on every poll.
            logger.warning('mailbox skipped: attachment over %g MB', settings.MAX_UPLOAD_MB)
            return None
        doc_id = uuid.uuid4().hex[:10]
        target = settings.UPLOADS / f'{doc_id}{suffix}'
        target.write_bytes(attachment['data'])
        problem = _document_problem(target)
        if problem:
            target.unlink(missing_ok=True)
            logger.warning('mailbox skipped: %s', problem)
            return None
        _process(
            doc_id,
            attachment['filename'],
            target,
            source='mailbox',
            extra={
                'email': {
                    'from': message.get('from'),
                    'subject': message.get('subject'),
                    'date': message.get('date'),
                    'message_id': message.get('message_id'),
                }
            },
        )
        return True

    return mailbox.poll(handler)


async def _mailbox_worker() -> None:
    # The IMAP client is blocking; keep it out of the event loop.
    while True:
        with suppress(Exception):
            await asyncio.to_thread(_mailbox_poll_once)
        await asyncio.sleep(mailbox.settings()['interval'])
