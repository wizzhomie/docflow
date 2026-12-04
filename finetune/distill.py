"""Distil the meaning layer: a large teacher labels real documents, the 1.7B student copies it.

The synthetic corpus can teach the pointer *format* — line number plus the printed
substring — but it cannot teach what a ProZorro invoice looks like: two tax ids side by
side, a VAT line that is empty on an invoice that prints 20 %, a total above a subtotal.
The hand-labelled real corpora are twelve and nine documents: enough to measure, far too
few to train on. The teacher closes that gap by reading the real text and saying where
each value is printed.

What is kept. The teacher's answer goes through `meaning.resolve`, the function that also
guards production: a pointer that does not land on text that is really on the line is
dropped, not repaired. Where the document has a hand label, a pointer that contradicts it
is dropped as well, for the fields where agreement can be decided by a rule — the student
must not learn the teacher's mistakes where we are able to see them.

What is written. Chat JSONL in the format `make_training_data.py` produces, so
`train_qlora.py` trains on it unchanged. The prompts carry the text of real invoices, so
the output belongs in `finetune/data/` (git-ignored) and never in the repository; the
report that is safe to keep holds file names and counts, not text.

    python finetune/distill.py --corpus ../docflow-ft/real-corpus/docs \
        --manifest ../docflow-ft/real-corpus/manifest.json \
        --out finetune/data/training/real-distilled.jsonl
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import httpx

FT = Path(__file__).resolve().parent
REPO = FT.parent
sys.path.insert(0, str(REPO))

import meaning  # noqa: E402

FIELDS = ('number', 'date', 'supplier', 'tax_id', 'total', 'vat', 'currency')
# Where "the teacher and the label agree" is a question a rule can answer. `number` and
# `supplier` are printed in too many forms for a mismatch to prove an error, so they keep
# whatever `resolve` accepted and the report says how often the teacher agreed.
COMPARABLE = ('date', 'tax_id', 'total', 'vat', 'currency')


def agrees(name: str, got, expected, alternatives=()) -> bool:
    """Whether a resolved value says the same thing as the hand label."""
    if name in ('total', 'vat'):
        try:
            return abs(float(got) - float(expected)) <= 0.05
        except (TypeError, ValueError):
            return False
    if name == 'tax_id':
        # An invoice prints the eight-digit ЄДРПОУ and the twelve-digit ІПН side by side,
        # and the manifest may label either one; both identify the supplier.
        digits = re.sub(r'\D', '', str(got))
        return any(re.sub(r'\D', '', str(value)) == digits for value in (expected, *alternatives) if value)
    return str(got).strip().casefold() == str(expected).strip().casefold()


def ask(text: str, model: str, sleep: float = 1.0) -> dict:
    """Production's payload without the answer schema, retried through a 429.

    The endpoint refuses the schema for this model, and every refusal costs a second
    request — on a rate-limited key that is the difference between twelve documents and
    four. The plain request is the same one production falls back to, and its answer is
    parsed by the same function.
    """
    payload = meaning.build_request(text, model=model)
    payload.pop('response_format', None)
    headers = {'Authorization': f'Bearer {meaning._api_key()}'}
    for attempt in range(4):
        try:
            response = httpx.post(meaning.GROQ_URL, headers=headers, json=payload, timeout=120)
        except Exception as error:  # noqa: BLE001 - a network hiccup is a retry, not a loss
            print(f'  request failed: {error}', flush=True)
            response = None
        if response is not None and response.status_code < 400:
            return meaning.parse_plan(response.json()['choices'][0]['message']['content'])
        if response is not None and response.status_code != 429:
            print(f'  teacher answered {response.status_code}: {response.text[:120]}', flush=True)
            return {}
        wait = sleep * 2 ** (attempt + 3)
        print(f'  throttled, waiting {wait:.0f}s', flush=True)
        time.sleep(wait)
    return {}


def recover_tax_id(plan: dict, text: str, expected, alternative) -> dict | None:
    """Keep the supplier's tax id where the production guard drops its own number.

    `meaning.resolve` refuses a tax pointer that sits further than two lines below the
    supplier name, because in a buyer-first layout the first number on the page is the
    buyer's. A ProZorro form prints the supplier's own ЄДРПОУ and ІПН four lines down,
    under the bank details, so that guard drops a correct pointer on every one of these
    invoices. The guard answers "whose number is this", and here the hand label already
    answers it: the pointer is kept only when its digits are the labelled ones.
    """
    pointer = (plan.get('fields') or {}).get('tax_id')
    if not isinstance(pointer, dict):
        return None
    try:
        number = int(pointer.get('line'))
    except (TypeError, ValueError):
        return None
    span = str(pointer.get('text') or '').strip()
    lines = text.splitlines()
    if not span or not (1 <= number <= len(lines)):
        return None
    if span.casefold() not in lines[number - 1].casefold():
        return None
    value = meaning.parse_tax(span)
    if value and agrees('tax_id', value, expected, [alternative]):
        return {'line': number, 'text': span}
    return None


def record(text: str, pointers: dict) -> dict:
    """One training row: the prompt production sends, the pointer JSON as the target."""
    prompt = meaning.build_prompt(text)
    body = {}
    for name in FIELDS:
        pointer = pointers.get(name)
        if pointer:
            body[name] = {'line': int(pointer['line']), 'text': str(pointer['text'])}
        else:
            body[name] = None
    return {'messages': [
        {'role': 'user', 'content': prompt},
        {'role': 'assistant', 'content': json.dumps({'fields': body}, ensure_ascii=False,
                                                    separators=(',', ':'))},
    ]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', type=Path, required=True,
                        help='directory that holds the documents named in the manifest')
    parser.add_argument('--manifest', type=Path, default=None,
                        help='defaults to manifest.json inside --corpus')
    parser.add_argument('--out', type=Path, required=True, help='chat JSONL to write')
    parser.add_argument('--report', type=Path, default=None,
                        help='counts per document, no text; defaults to --out with .report.json')
    parser.add_argument('--prepend', type=Path, nargs='*', default=[],
                        help='JSONL files copied into --out before the distilled rows')
    parser.add_argument('--model', default=meaning.GROQ_MODEL)
    parser.add_argument('--limit', type=int, default=0, help='label only the first N documents')
    parser.add_argument('--sleep', type=float, default=1.0, help='pause between requests, seconds')
    parser.add_argument('--no-agree', action='store_true',
                        help='keep every resolved pointer even where it contradicts the label')
    args = parser.parse_args()

    manifest = args.manifest or args.corpus / 'manifest.json'
    entries = json.loads(manifest.read_text(encoding='utf-8'))
    if args.limit:
        entries = entries[:args.limit]
    key = meaning._api_key()
    if not key:
        raise SystemExit('no teacher key: set DOCFLOW_MEANING_KEY or ~/.config/docflow/models.env')

    report: dict = {
        'corpus': args.corpus.name,
        'manifest': manifest.name,
        'model': args.model,
        'documents': [],
        'fields': {name: {'kept': 0, 'disagreed': 0, 'absent': 0, 'notlabelled': 0}
                   for name in FIELDS},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    # Imported here, not at the top: `extractor` pulls the PDF and OCR stack, and a test
    # that wants `agrees` or `recover_tax_id` should not need Tesseract to be installed.
    import extractor
    with args.out.open('w', encoding='utf-8') as handle:
        for path in args.prepend:
            handle.write(path.read_text(encoding='utf-8'))
        for entry in entries:
            name = entry['file']
            document = args.corpus / name
            try:
                text = extractor.extract_text(document)
            except Exception as error:  # noqa: BLE001 - one unreadable page is not the run
                print(f'{name}: no text ({error})', flush=True)
                report['documents'].append({'file': name, 'error': str(error)})
                continue
            plan = ask(text, args.model, sleep=args.sleep)
            resolved = meaning.resolve(plan, text)
            expected = entry.get('expected') or {}
            pointers = {field: {'line': item.line, 'text': item.text}
                        for field, item in resolved.items()}
            disagreed = []
            if not args.no_agree:
                for field in COMPARABLE:
                    item = resolved.get(field)
                    if item is None or expected.get(field) in (None, ''):
                        continue
                    alternative = expected.get(f'{field}_alt')
                    if not agrees(field, item.value, expected[field], [alternative]):
                        disagreed.append(field)
                        pointers.pop(field, None)
            if 'tax_id' not in pointers and not args.no_agree and expected.get('tax_id'):
                recovered = recover_tax_id(plan, text, expected['tax_id'],
                                           expected.get('tax_id_alt'))
                if recovered:
                    pointers['tax_id'] = recovered
            for field in FIELDS:
                counts = report['fields'][field]
                if field in disagreed:
                    counts['disagreed'] += 1
                elif field in pointers:
                    counts['kept'] += 1
                elif expected.get(field) in (None, ''):
                    counts['notlabelled'] += 1
                else:
                    counts['absent'] += 1
            handle.write(json.dumps(record(text, pointers), ensure_ascii=False) + '\n')
            report['documents'].append({
                'file': name,
                'lines': len(text.splitlines()),
                'kept': len(pointers),
                'disagreed': disagreed,
                'missing': [field for field in FIELDS if field not in pointers],
            })
            print(f'{name}: {len(pointers)}/{len(FIELDS)} pointers, '
                  f'{len(text.splitlines())} lines'
                  + (f', disagreed {",".join(disagreed)}' if disagreed else ''), flush=True)
            time.sleep(args.sleep)

    report_path = args.report or args.out.with_suffix('.report.json')
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=1) + '\n',
                           encoding='utf-8')
    kept = sum(counts['kept'] for counts in report['fields'].values())
    # A document that could not be read is reported but not counted: a denominator that
    # includes it would make the run look worse than the teacher was.
    labelled = sum(1 for document in report['documents'] if 'kept' in document)
    print(f'pointers kept: {kept}/{labelled * len(FIELDS)}; report: {report_path}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
