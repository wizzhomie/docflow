#!/usr/bin/env python3
"""Read a document's pipeline trace: what each step was given and what it returned.

    python3 tools/trace.py --list              # newest traces first
    python3 tools/trace.py <doc_id>            # readable chain of steps
    python3 tools/trace.py <doc_id> --json     # the same chain as JSON
    python3 tools/trace.py <doc_id> --step meaning_answer   # one step in full

Traces are written by `tracing.py` during intake into `data/traces/<doc_id>/`.
A trace is a diagnostic artefact, not part of the document record: deleting one
changes nothing about the document.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import settings  # noqa: E402
import tracing  # noqa: E402


def _short(value, limit: int = 300) -> str:
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    text = text.replace('\n', ' ⏎ ')
    return text if len(text) <= limit else text[:limit] + ' …'


def _overview(entry: dict) -> list[str]:
    """One line per step, in the words of whoever reads it during a bug hunt."""
    step = entry['step']
    out = entry.get('outputs') or {}
    inp = entry.get('inputs') or {}
    timing = f" [{entry['duration_ms']:.0f} ms]" if 'duration_ms' in entry else ''
    if entry.get('error'):
        return [f"✗ {step}{timing}: {entry['error']}"]
    if step == 'accept':
        return [f"· accept: {inp.get('filename')} ({inp.get('source')}), {out.get('bytes')} bytes"]
    if step == 'extract':
        return [f"· extract: {out.get('chars')} chars, {out.get('lines')} lines{timing}",
                f"    «{(out.get('head') or '').splitlines()[0][:120] if out.get('head') else ''}»"]
    if step in ('parse_preview', 'parse'):
        values = out.get('values') or {}
        line = f"· {step}: " + ', '.join(f"{k}={v}" for k, v in values.items() if v is not None)
        extra = []
        if out.get('items_count') is not None:
            extra.append(f"позиций: {out.get('items_count')}")
        if out.get('issues'):
            extra.append(f"проверки: {len(out['issues'])}")
        return [line + timing, ('    ' + '; '.join(extra)) if extra else '']
    if step == 'meaning_request':
        return [f"· модель: {inp.get('model')} · строк {inp.get('lines_shown')}/{inp.get('lines_total')}{timing}"]
    if step == 'meaning_answer':
        raw = (out.get('raw') or '')
        return [f"· ответ модели: {_short(raw, 200)}"]
    if step == 'meaning_pointers':
        kept = out.get('kept') or {}
        dropped = out.get('dropped') or []
        lines = [f"· поинтеры: принято {len(kept)}, отброшено {len(dropped)}"]
        for name, item in kept.items():
            lines.append(f"    ✓ {name} = {item.get('value')!r} ← строка {item.get('line')}: {_short(item.get('text'), 80)}")
        for item in dropped:
            if item.get('reason') == 'not returned by the model':
                lines.append(f"    – {item['field']}: модель не вернула")
            else:
                lines.append(f"    ✗ {item['field']}: {item['reason']} ({_short(item.get('pointer'), 80)})")
        return lines
    if step == 'meaning_merged':
        lines = [f"· слияние с правилами{' (shadow)' if out.get('shadow') else ''}"]
        for item in out.get('fields') or []:
            mark = 'совпало' if item.get('agreement') else 'РАСХОЖДЕНИЕ'
            lines.append(f"    {item['field']}: правила={item.get('parser')!r} модель={item.get('pointer')!r} — {mark}")
        return lines
    if step == 'invariants':
        issues = out.get('issues') or []
        lines = [f"· проверки после слияния: {len(issues)} замечаний, уверенность {out.get('confidence')}"]
        for issue in issues[:8]:
            lines.append(f"    ! {issue}")
        values = out.get('values') or {}
        lines.append('    итог: ' + ', '.join(f"{k}={v}" for k, v in values.items() if v is not None))
        return lines
    if step == 'persist':
        return [f"· записано: {out.get('path')}"]
    return [f"· {step}{timing}: {_short(out or inp, 200)}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Read a DocFlow pipeline trace')
    parser.add_argument('doc_id', nargs='?', help='document id (the upload file stem)')
    parser.add_argument('--list', action='store_true', help='list traces, newest first')
    parser.add_argument('--json', action='store_true', help='print the chain as JSON')
    parser.add_argument('--step', help='print only this step, in full')
    parser.add_argument('--limit', type=int, default=20, help='how many traces to list')
    args = parser.parse_args(argv)

    if args.list:
        if not settings.TRACES.is_dir():
            print('no traces yet')
            return 0
        directories = sorted(
            (path for path in settings.TRACES.iterdir() if path.is_dir()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )[: args.limit]
        for directory in directories:
            summary = {}
            summary_path = directory / 'summary.json'
            if summary_path.is_file():
                try:
                    summary = json.loads(summary_path.read_text(encoding='utf-8'))
                except json.JSONDecodeError:
                    summary = {}
            steps = ', '.join(summary.get('steps') or []) or '?'
            failed = summary.get('failed_steps') or []
            print(f"{directory.name}\t{summary.get('finished_at', '')[:19]}\t{steps}"
                  + (f"\tОШИБКИ: {', '.join(failed)}" if failed else ''))
        return 0

    if not args.doc_id:
        parser.print_help()
        return 2

    entries = tracing.read(args.doc_id)
    if not entries:
        print(f'no trace for {args.doc_id} (data/traces/{args.doc_id})')
        return 1

    if args.json:
        print(json.dumps(entries, ensure_ascii=False, indent=2))
        return 0

    if args.step:
        chosen = [entry for entry in entries if entry['step'] == args.step]
        if not chosen:
            print(f'no step {args.step} in this trace; steps: '
                  + ', '.join(entry['step'] for entry in entries))
            return 1
        for entry in chosen:
            print(json.dumps(entry, ensure_ascii=False, indent=2))
        return 0

    print(f'trace {args.doc_id}: {len(entries)} steps')
    for entry in entries:
        for line in _overview(entry):
            if line:
                print(line)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
