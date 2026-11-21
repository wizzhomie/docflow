"""Step-by-step snapshots of one pipeline run, kept for diagnosis.

A wrong field is cheap to fix when the run can be replayed stage by stage: what the
gateway gave intake, what OCR made of it, what the rules parsed, what the model was
asked, what it answered, which pointers the code kept and which it dropped, and what
the invariants said afterwards. `data/traces/<doc_id>/trace.jsonl` holds that chain —
one JSON object per step — and `NN-<step>.json` keeps the bulky payloads (prompt,
raw model answer, document text) next to it.

Tracing is a diagnostic side channel, never part of the answer: a failing write is
logged and swallowed, and a document must never be rejected because its trace could
not be written. Set `DOCFLOW_TRACE=off` to disable it.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import settings

logger = logging.getLogger(__name__)

# Anything that looks like a credential must not land in a diagnostic file: a trace
# directory is meant to be handed around when a bug is discussed.
_SECRETS = (
    re.compile(r'sk-[A-Za-z0-9_-]{12,}'),
    re.compile(r'AQ\.[A-Za-z0-9_-]{12,}'),
    re.compile(r'AIza[A-Za-z0-9_-]{10,}'),
    re.compile(r'gh[pousr]_[A-Za-z0-9]{16,}'),
    re.compile(r'(?i)(authorization:\s*bearer\s+)\S+'),
    re.compile(r'(?i)(api[_-]?key["\'\s:=]+)[A-Za-z0-9_\-.]{12,}'),
)


def _redact(text: str) -> str:
    for pattern in _SECRETS:
        text = pattern.sub('[redacted]', text)
    return text


def _clip(text: str) -> str:
    limit = max(200, settings.TRACE_MAX_CHARS)
    if len(text) <= limit:
        return _redact(text)
    return _redact(text[:limit]) + f' …[+{len(text) - limit} chars]'


def _jsonable(value: Any, depth: int = 0) -> Any:
    """JSON-safe, size-bounded copy of whatever a stage wants to record."""
    if depth > 6:
        return '…[too deep]'
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _clip(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        out = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 40:
                out['…'] = f'[{len(value) - 40} more keys]'
                break
            out[str(key)] = _jsonable(item, depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        out = [_jsonable(item, depth + 1) for item in items[:40]]
        if len(items) > 40:
            out.append(f'…[{len(items) - 40} more items]')
        return out
    return _clip(str(value))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class Trace:
    """The chain of one document's pipeline run.

    `step()` is the plain form: name the stage and hand it what came in and what went
    out. `timed()` measures a block and fills its outputs from the dict it yields.
    """

    def __init__(self, doc_id: str, directory: Path | None = None, enabled: bool = True) -> None:
        self.doc_id = doc_id
        self.enabled = enabled
        self.directory = directory or (settings.TRACES / doc_id)
        self.entries: list[dict] = []
        self._seq = 0
        self._started = time.monotonic()
        if not enabled:
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:  # noqa: BLE001 - diagnostics must not block intake
            logger.warning('trace disabled for %s: %s', doc_id, error)
            self.enabled = False

    # -- recording -----------------------------------------------------------
    def step(
        self,
        name: str,
        inputs: Any = None,
        outputs: Any = None,
        extra: Any = None,
        duration_ms: float | None = None,
        error: str | None = None,
    ) -> dict:
        self._seq += 1
        entry = {
            'seq': self._seq,
            'step': name,
            'at': _now(),
            'since_start_ms': round((time.monotonic() - self._started) * 1000, 1),
        }
        if duration_ms is not None:
            entry['duration_ms'] = round(duration_ms, 1)
        if inputs is not None:
            entry['inputs'] = _jsonable(inputs)
        if outputs is not None:
            entry['outputs'] = _jsonable(outputs)
        if extra is not None:
            entry['extra'] = _jsonable(extra)
        if error:
            entry['error'] = _clip(str(error))
        self.entries.append(entry)
        if self.enabled:
            self._write(entry)
        return entry

    @contextmanager
    def timed(self, name: str, inputs: Any = None):
        """Measure a block; the handler fills `outputs` and may set `error`."""
        box: dict[str, Any] = {'outputs': None, 'extra': None, 'error': None}
        started = time.monotonic()
        try:
            yield box
        finally:
            self.step(
                name,
                inputs=inputs,
                outputs=box.get('outputs'),
                extra=box.get('extra'),
                duration_ms=(time.monotonic() - started) * 1000,
                error=box.get('error'),
            )

    # -- storage -------------------------------------------------------------
    def _write(self, entry: dict) -> None:
        try:
            index = self.directory / 'trace.jsonl'
            with index.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
            payload = {key: entry[key] for key in ('inputs', 'outputs', 'extra') if key in entry}
            if payload:
                name = f'{entry["seq"]:02d}-{_slug(entry["step"])}.json'
                (self.directory / name).write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8'
                )
        except OSError as error:  # noqa: BLE001
            logger.warning('trace write failed for %s: %s', self.doc_id, error)

    def summary(self) -> dict:
        """Small header written next to the chain, useful when browsing traces."""
        failed = [entry['step'] for entry in self.entries if entry.get('error')]
        return {
            'doc_id': self.doc_id,
            'steps': [entry['step'] for entry in self.entries],
            'failed_steps': failed,
            'total_ms': round((time.monotonic() - self._started) * 1000, 1),
            'finished_at': _now(),
        }

    def close(self) -> None:
        if not self.enabled:
            return
        try:
            (self.directory / 'summary.json').write_text(
                json.dumps(self.summary(), ensure_ascii=False, indent=2), encoding='utf-8'
            )
        except OSError as error:  # noqa: BLE001
            logger.warning('trace summary failed for %s: %s', self.doc_id, error)
        prune()


def _slug(name: str) -> str:
    return re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or 'step'


def trace(doc_id: str) -> Trace:
    """Open a trace for one document; a no-op tracer when tracing is off."""
    return Trace(doc_id, enabled=bool(settings.TRACE))


def prune(keep: int | None = None) -> None:
    """Keep the newest `keep` trace directories; traces are diagnostics, not history."""
    limit = keep or settings.TRACE_DOCS_KEPT
    try:
        directories = sorted(
            (path for path in settings.TRACES.iterdir() if path.is_dir()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for stale in directories[limit:]:
        try:
            shutil.rmtree(stale)
        except OSError as error:  # noqa: BLE001
            logger.warning('trace prune failed for %s: %s', stale, error)


def read(doc_id: str) -> list[dict]:
    """Every recorded step of one document, in order (empty when there is no trace)."""
    index = settings.TRACES / doc_id / 'trace.jsonl'
    if not index.is_file():
        return []
    entries = []
    for line in index.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries
