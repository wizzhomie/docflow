"""Mapping of a confirmed document to the CRM deal title, comment and company card.

`_document_title`, `_deal_comment` and `_supplier_details` are pure functions of
the confirmed fields, so these checks need no network, no live CRM and no model.

Run: python3 tests/test_crm_mapping.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import profiles  # noqa: E402
from crm import _deal_comment, _document_title, _supplier_details  # noqa: E402


FIELDS = {
    'number': '42',
    'supplier': 'Acme',
    'tax_id': '12345678',
    'date': '2026-02-03',
    'vat': 20,
    'currency': 'USD',
    'address': '1 Main Street, Kyiv',
    'phone': '380441112233',
    'email': 'billing@acme.example',
    'bank': 'Acme Bank',
    'iban': 'UA123456789012345678901234567',
    'contact_person': 'Jane Doe',
}


def test_document_title_uses_number_and_supplier():
    assert _document_title({'number': '42', 'supplier': 'Acme'}) == 'Document №42 — Acme'


def test_document_title_marks_a_missing_number():
    title = _document_title({'supplier': 'Acme'})
    assert '№—' in title
    assert title == 'Document №— — Acme'


def test_document_title_falls_back_to_document_without_supplier():
    title = _document_title({'number': '42'})
    assert title == 'Document №42 — Document'


def test_deal_comment_lists_every_filled_field():
    comment = _deal_comment(
        FIELDS,
        doc_id='doc-7',
        route={'destination': 'Payments', 'reason': 'invoice'},
        doc_type='invoice_ua',
    )
    assert comment.startswith('Imported by DocFlow.')
    assert 'Supplier: Acme' in comment
    assert 'Tax ID: 12345678' in comment
    assert 'Invoice date: 2026-02-03' in comment
    assert 'VAT: 20 USD' in comment
    assert 'Address: 1 Main Street, Kyiv' in comment
    assert 'Phone: 380441112233' in comment
    assert 'Email: billing@acme.example' in comment
    assert 'Bank: Acme Bank' in comment
    assert 'IBAN: UA123456789012345678901234567' in comment
    assert 'Contact: Jane Doe' in comment
    assert 'Routed to: Payments (invoice)' in comment
    assert 'Source file: /files/doc-7' in comment
    assert comment.endswith('.')


def test_deal_comment_vat_takes_the_currency_of_the_document():
    comment = _deal_comment({'vat': 20, 'currency': 'USD'}, doc_type='invoice_ua')
    assert 'VAT: 20 USD' in comment
    assert 'UAH' not in comment


def test_deal_comment_vat_falls_back_to_the_profile_currency():
    expected = profiles.default_currency('invoice_ua')
    comment = _deal_comment({'vat': 20}, doc_type='invoice_ua')
    assert expected == 'UAH'
    assert f'VAT: 20 {expected}' in comment


def test_deal_comment_skips_empty_fields():
    comment = _deal_comment({'supplier': 'Acme'})
    for label in (
        'Tax ID:',
        'Invoice date:',
        'VAT:',
        'Address:',
        'Phone:',
        'Email:',
        'Bank:',
        'IBAN:',
        'Contact:',
        'Routed to:',
        'Source file:',
    ):
        assert label not in comment
    assert comment == 'Imported by DocFlow. Supplier: Acme.'


def test_deal_comment_of_an_empty_document_is_only_the_origin():
    assert _deal_comment({}) == 'Imported by DocFlow.'


def test_supplier_card_carries_every_filled_requisite():
    card = _supplier_details(FIELDS, 'invoice_ua')
    assert card['tax_id'] == '12345678'
    assert card['address'] == '1 Main Street, Kyiv'
    assert card['phone'] == '380441112233'
    assert card['email'] == 'billing@acme.example'
    assert card['bank'] == 'Acme Bank'
    assert card['iban'] == 'UA123456789012345678901234567'


def test_supplier_card_comment_uses_the_profile_labels():
    card = _supplier_details(FIELDS, 'invoice_ua')
    labels = profiles.comment_labels('invoice_ua')
    assert labels['tax_id'] == 'ЄДРПОУ/ІПН'
    assert labels['bank'] == 'Банк'
    assert f'{labels["tax_id"]}: 12345678' in card['comment_lines']
    assert f'{labels["bank"]}: Acme Bank' in card['comment_lines']


def test_supplier_card_comment_has_the_iban_line():
    card = _supplier_details(FIELDS, 'invoice_ua')
    assert 'IBAN: UA123456789012345678901234567' in card['comment_lines']


def test_supplier_card_skips_empty_requisites():
    card = _supplier_details({'supplier': 'Acme', 'address': None, 'phone': None}, 'invoice_ua')
    assert card['comment_lines'] == []
    for key in ('tax_id', 'address', 'phone', 'email', 'bank', 'iban'):
        assert card[key] is None


def test_supplier_card_of_an_empty_document_has_no_comment():
    card = _supplier_details({})
    assert card['comment_lines'] == []
