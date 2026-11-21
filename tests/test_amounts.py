"""Amounts: an invoice total must never be guessed from whatever number came last.

Two defects of the same class are pinned here:

  * OCR drops the decimal separator («5 550,00» -> «555000») and the money pattern
    then finds nothing on the one line that carries the total;
  * without a labelled total the old code fell back to the last money in the whole
    document, which on a Ukrainian invoice is the VAT line — a confident wrong
    amount, the one thing this product must never do.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import extractor
import profiles


def parse(text: str) -> dict:
    profile = profiles.get_profile('invoice_ua')
    items = extractor.parse_items(text)
    return extractor.parse_invoice(text, items=items)


def test_a_total_without_its_decimal_separator_is_still_read():
    text = '\n'.join([
        'Рахунок на оплату № 1 від 01 березня 2024 р.',
        'Постачальник: ТОВ «Добро»',
        'код за ЄДРПОУ 34567820',
        'Всього: || 555000',
        'У тому числі ПДВ: 925,00',
    ])
    parsed = parse(text)
    assert parsed['fields']['total']['value'] == 5550.0


def test_the_vat_line_never_becomes_the_total():
    text = '\n'.join([
        'Рахунок на оплату № 1 від 01 березня 2024 р.',
        'Постачальник: ТОВ «Добро»',
        'код за ЄДРПОУ 34567820',
        'Послуги з обслуговування',
        'У тому числі ПДВ: 925,00',
    ])
    parsed = parse(text)
    assert parsed['fields']['total']['value'] is None


def test_a_clean_total_still_wins_over_the_glued_reading():
    text = '\n'.join([
        'Рахунок на оплату № 7 від 12 травня 2026 р.',
        'Постачальник: ТОВ «Тест-Постач»',
        'Всього: 1 200,00 грн',
        'ПДВ: 200,00 грн',
    ])
    parsed = parse(text)
    assert parsed['fields']['total']['value'] == 1200.0


def test_a_registry_code_is_not_read_as_money():
    text = '\n'.join([
        'Рахунок на оплату № 7 від 12 травня 2026 р.',
        'Постачальник: ТОВ «Тест-Постач»',
        'код за ЄДРПОУ 33445566',
        'ПДВ: 200,00 грн',
    ])
    parsed = parse(text)
    assert parsed['fields']['total']['value'] is None


def test_glued_money_ignores_short_and_decorated_runs():
    assert extractor._glued_money('Всього: 555000') == 5550.0
    assert extractor._glued_money('Всього: 1234') is None
    assert extractor._glued_money('Всього: 1 200,00 грн') is None
    assert extractor._glued_money('код 33445566') is None
