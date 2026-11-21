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


PAYMENT_FORM = '\n'.join([
    'Постачальник: | ТОВ "ПРОДАВАЙ24 ТЕСТ КОМПАНІ"',
    'ЄДРПОУ 1234567890',
    'Одержувачі        ФОП Волошин Мирон Іванович',
    'Платник:            той самий',
    'Сплатити до:       17.04.2024',
    'Рахунок-фактура Ме171',
    'від 10.04.2024р.',
    'Всього з ПДВ           11800.00',
])


def test_the_invoice_date_is_not_the_payment_deadline():
    parsed = parse(PAYMENT_FORM)
    assert parsed['fields']['date']['value'] == '2024-04-10'


def test_the_payee_is_a_party_of_its_own_and_not_the_supplier():
    parsed = parse(PAYMENT_FORM)
    assert parsed['fields']['supplier']['value'] == 'ТОВ "ПРОДАВАЙ24 ТЕСТ КОМПАНІ"'
    assert parsed['fields']['recipient']['value'] == 'ФОП Волошин Мирон Іванович'


def test_a_same_payer_phrase_means_the_party_named_above():
    parsed = parse(PAYMENT_FORM)
    assert parsed['fields']['payer']['value'] == 'ФОП Волошин Мирон Іванович'


def test_other_document_types_do_not_grow_payment_parties():
    act = '\n'.join([
        'Акт виконаних робіт № 12 від 05.06.2026',
        'Виконавець: ТОВ «Підрядник»',
        'Замовник: ТОВ «Замовник»',
        'Всього: 2 400,00 грн',
    ])
    parsed = extractor.parse_invoice(act, profile=profiles.get_profile('act_ua'))
    assert 'recipient' not in parsed['fields']
    assert 'payer' not in parsed['fields']


def test_the_vat_inclusive_total_is_not_read_as_the_vat():
    text = '\n'.join([
        'Рахунок-фактура Ме171',
        'від 10.04.2024р.',
        'Постачальник: ТОВ «Продавай»',
        'Разом без ПДВ            9833.33',
        'ПДВ             1966.67',
        'Всього з ПДВ           11800.00',
    ])
    parsed = parse(text)
    assert parsed['fields']['total']['value'] == 11800.0
    assert parsed['fields']['vat']['value'] == 1966.67


def test_the_numero_sign_read_as_a_cyrillic_pair_still_gives_the_number():
    text = '\n'.join([
        'Рахунок-фактура Ме171',
        'від 10.04.2024р.',
        'Постачальник: ТОВ «Продавай»',
        'Всього з ПДВ           11800.00',
    ])
    assert parse(text)['fields']['number']['value'] == '171'


def test_a_settlement_account_without_the_ua_prefix_is_kept():
    text = '\n'.join([
        'Рахунок на оплату № 171 від 10.04.2024',
        'Постачальник: ТОВ «Продавай»',
        'p/p 12345678901234567890',
        'Банк МійБанк, МФО 1234567',
        'Всього з ПДВ  11800.00',
    ])
    # OCR prints «р/р» in the Latin alphabet often enough to matter, and the local
    # account is its own field: it is not an IBAN and must not pretend to be one.
    fields = parse(text)['fields']
    assert fields['account']['value'] == '12345678901234567890'
    assert fields['iban']['value'] is None


def test_a_ua_iban_fills_the_iban_field_and_not_the_account():
    text = '\n'.join([
        'Рахунок на оплату № 171 від 10.04.2024',
        'Постачальник: ТОВ «Продавай»',
        'IBAN UA903052992990004149123456789',
        'Всього з ПДВ  11800.00',
    ])
    fields = parse(text)['fields']
    assert fields['iban']['value'] == 'UA903052992990004149123456789'
    assert fields['account']['value'] is None
