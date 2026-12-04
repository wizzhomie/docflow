"""The fine-tuning tools are run by hand; the suite keeps them from drifting.

The chain in `finetune/` has one failure mode that no model run exposes: the training
record stops matching what the runtime asks. The prompt lives in `meaning.PROMPT` and the
generator imports it instead of copying it, but the corpus, the line numbering and the
pointer labels can still come apart quietly — and a model trained on drifted labels
points at the wrong line with full confidence.

These tests generate a small corpus, build the training set from it, and check what the
training actually depends on: the prompt is the runtime's own, every pointer quotes the
line it names, every answer carries every field, and no document sits in two splits.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import meaning

PYTHON = sys.executable
ROOT = Path(__file__).resolve().parents[1]
FIELDS = ('number', 'date', 'supplier', 'tax_id', 'total', 'vat', 'currency')
SPLITS = ('train', 'val', 'test')
sys.path.insert(0, str(ROOT / 'finetune'))
import distill  # noqa: E402 - the tool, not the product, and it puts this repo on the path itself


def run(script: str, *args: str) -> None:
    done = subprocess.run([PYTHON, str(ROOT / script), *args], cwd=ROOT,
                          capture_output=True, text=True, encoding='utf-8',
                          errors='replace', timeout=180)
    assert done.returncode == 0, f'{script} failed:\n{done.stderr[-2000:]}'


def records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line]


@pytest.fixture(scope='module')
def corpus(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp('corpus')
    run('finetune/corpus/make_text_corpus.py', '--count', '12', '--out', str(out))
    return out


@pytest.fixture(scope='module')
def training(tmp_path_factory, corpus) -> Path:
    out = tmp_path_factory.mktemp('training')
    run('finetune/corpus/make_training_data.py', '--corpus', str(corpus), '--out', str(out))
    return out


def test_a_generated_document_looks_like_a_document(corpus):
    """A corpus that lost its encoding still trains: it just trains on nonsense."""
    text = sorted(corpus.glob('*.txt'))[0].read_text(encoding='utf-8')
    assert 'ТОВ' in text or 'ФОП' in text
    assert 'ПДВ' in text


def test_the_prompt_is_the_one_the_runtime_sends(corpus, training):
    prompts = set()
    for name in SPLITS:
        prompts.update(record['messages'][0]['content']
                       for record in records(training / f'{name}.jsonl'))
    for path in sorted(corpus.glob('*.txt')):
        text = path.read_text(encoding='utf-8')
        # build_prompt is what `meaning._ask` sends, line budget included; asserting
        # against it is the strongest form of "the training set asks what production asks".
        assert meaning.build_prompt(text) in prompts, f'{path.name} is in no training split'


def test_every_answer_carries_every_field(training):
    for record in records(training / 'train.jsonl'):
        answer = json.loads(record['messages'][1]['content'])
        assert list(answer) == ['fields']
        assert set(answer['fields']) == set(FIELDS)


def test_every_pointer_quotes_the_line_it_names(corpus, training):
    """The label is the whole supervision: a pointer that quotes another line teaches
    the model to point at the wrong place, and the loss says the model is learning."""
    entries = json.loads((training / 'test_manifest.json').read_text(encoding='utf-8'))
    checked = 0
    for entry in entries:
        lines = (corpus / entry['file']).read_text(encoding='utf-8').splitlines()
        for name, pointer in entry['pointers'].items():
            if not pointer:
                continue
            line = lines[int(pointer['line']) - 1]
            assert pointer['text'] in line, f'{entry["file"]} {name}: {pointer!r}'
            checked += 1
    assert checked >= len(entries) * 3, f'only {checked} pointers to check'


def test_no_document_is_in_two_splits(corpus, training):
    split = json.loads((training / 'split.json').read_text(encoding='utf-8'))
    every = [name for part in SPLITS for name in split[part]]
    assert len(every) == len(set(every)) == len(list(corpus.glob('*.txt')))
    assert all(split[part] for part in SPLITS)


INVOICE = '\n'.join([
    'Рахунок на оплату № 104038 від 09 грудня 2025 р.',
    'Постачальник: ТОВ «НОВА БУДІВЕЛЬНА ЛОГІСТИКА»',
    'р/р UA743003350000000260082173222, Банк АТ «РАЙФФАЙЗЕН БАНК», МФО 300335',
    "03148, м. Київ, вул. Стешенка Сім'ї 1, оф.7А",
    'код за ЄДРПОУ 45328723, ІПН 453287226574',
])


def test_the_suppliers_own_tax_id_survives_the_block_guard():
    """Production drops a tax pointer more than two lines below the supplier, because in a
    buyer-first layout the first number is the buyer's. A ProZorro form prints the
    supplier's own number under the bank details, four lines down — and the hand label,
    not the guard, says whose number it is."""
    plan = {'fields': {'tax_id': {'line': 5, 'text': '453287226574'}}}
    assert distill.recover_tax_id(plan, INVOICE, '453287226574', '45328723') == {
        'line': 5, 'text': '453287226574'}
    # A number that is not the supplier's label is still refused, and so is a pointer
    # that quotes a line it is not printed on.
    assert distill.recover_tax_id(plan, INVOICE, '999999999999', None) is None
    moved = {'fields': {'tax_id': {'line': 3, 'text': '453287226574'}}}
    assert distill.recover_tax_id(moved, INVOICE, '453287226574', '45328723') is None


def test_the_teacher_must_agree_with_what_the_label_says():
    assert distill.agrees('total', 487776.0, 487776.0)
    assert not distill.agrees('total', 406480.0, 487776.0)
    # Both tax-id forms identify the party; a third number identifies neither.
    assert distill.agrees('tax_id', '45328723', '453287226574', ['45328723'])
    assert not distill.agrees('tax_id', '11111111', '453287226574', ['45328723'])
    assert distill.agrees('currency', 'UAH', 'uah')


def test_a_distilled_record_asks_what_production_asks():
    text = 'Рахунок № 7\nВсього: 1 200,00 грн'
    row = distill.record(text, {})
    assert row['messages'][0]['content'] == meaning.build_prompt(text)
    answer = json.loads(row['messages'][1]['content'])
    assert set(answer['fields']) == set(FIELDS)
    assert all(value is None for value in answer['fields'].values())
