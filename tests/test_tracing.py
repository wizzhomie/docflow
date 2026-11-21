"""The step trace is what a bug hunt reads, so it must be complete and safe.

Three properties matter and each has broken in other projects:
  * every stage of one run leaves a step, in order, with what it was given and returned;
  * nothing that looks like a credential reaches a trace file;
  * a trace never changes the document's answer and never blocks intake when it
    cannot be written.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import intake
import settings
import tracing

INVOICE_TEXT = """Рахунок на оплату № 7 від 12 травня 2026 р.
Постачальник: ТОВ «Тест-Постач»
код за ЄДРПОУ 33445566
Покупець: ТОВ «Клієнт»
Всього: 1 200,00 грн
ПДВ: 200,00 грн
"""


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'TRACES', tmp_path / 'traces')
    monkeypatch.setattr(settings, 'UPLOADS', tmp_path / 'uploads')
    monkeypatch.setattr(settings, 'PENDING', tmp_path / 'pending')
    monkeypatch.setattr(settings, 'TRACE', True)
    monkeypatch.setattr(settings, 'MEANING', 'off')
    (tmp_path / 'uploads').mkdir()
    (tmp_path / 'pending').mkdir()


def test_steps_are_recorded_in_order(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    tracer = tracing.trace('aaaa111122')
    tracer.step('accept', inputs={'filename': 'f.pdf'}, outputs={'bytes': 10})
    with tracer.timed('extract', inputs={'path': 'f.pdf'}) as step:
        step['outputs'] = {'chars': 5}
    tracer.close()

    entries = tracing.read('aaaa111122')
    assert [entry['step'] for entry in entries] == ['accept', 'extract']
    assert entries[0]['outputs']['bytes'] == 10
    assert 'duration_ms' in entries[1]
    summary = json.loads((settings.TRACES / 'aaaa111122' / 'summary.json').read_text())
    assert summary['steps'] == ['accept', 'extract']
    assert summary['failed_steps'] == []


def test_trace_redacts_credentials(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    tracer = tracing.trace('bbbb111122')
    tracer.step('meaning_answer', outputs={'raw': 'ключ sk-abcdefghijklmnop и AQ.AbCdEfGhIjKlMnOp'})
    tracer.close()

    dump = (settings.TRACES / 'bbbb111122' / '01-meaning-answer.json').read_text()
    assert 'sk-abcdefghijklmnop' not in dump
    assert 'AQ.AbCdEfGhIjKlMnOp' not in dump
    assert '[redacted]' in dump


def test_trace_off_writes_nothing(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, 'TRACE', False)
    tracer = tracing.trace('cccc111122')
    tracer.step('accept', outputs={'bytes': 1})
    tracer.close()
    assert not settings.TRACES.exists() or not any(settings.TRACES.iterdir())


def test_prune_keeps_the_newest(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    for index in range(5):
        directory = settings.TRACES / f'doc{index}'
        directory.mkdir(parents=True)
        (directory / 'trace.jsonl').write_text('{}\n')
    tracing.prune(keep=2)
    assert sorted(path.name for path in settings.TRACES.iterdir()) == ['doc3', 'doc4']


def test_intake_writes_a_trace(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    upload = settings.UPLOADS / 'dddd111122.txt'
    upload.write_text(INVOICE_TEXT, encoding='utf-8')
    intake._process('dddd111122', 'invoice.txt', upload, persist=False)

    entries = tracing.read('dddd111122')
    steps = [entry['step'] for entry in entries]
    assert steps[:4] == ['accept', 'extract', 'parse_preview', 'parse']
    parse_step = entries[steps.index('parse')]
    assert parse_step['outputs']['values']['supplier'] == 'ТОВ «Тест-Постач»'


def test_unwritable_trace_does_not_break_intake(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    blocker = tmp_path / 'blocked'
    blocker.write_text('not a directory')
    monkeypatch.setattr(settings, 'TRACES', blocker)

    upload = settings.UPLOADS / 'eeee111122.txt'
    upload.write_text(INVOICE_TEXT, encoding='utf-8')
    meta = intake._process('eeee111122', 'invoice.txt', upload, persist=False)
    assert meta['parsed']['fields']['supplier']['value'] == 'ТОВ «Тест-Постач»'
