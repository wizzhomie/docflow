"""Deterministic checks for the Uspacy connector.

No network: the `uspacy` module functions are replaced with recorders, so every
test sees exactly what the adapter passed on. What the product decides — the
deal comment, the supplier card, the profile's default currency — is computed
by the real functions, not by a fake.

Run: python3 tests/test_uspacy_connector.py
"""

import contextlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import crm  # noqa: E402
import profiles  # noqa: E402
import uspacy  # noqa: E402
from connectors.uspacy_connector import UspacyConnector  # noqa: E402

DOC_TYPE = 'invoice_ua'

FIELDS = {
    'number': '2026-14',
    'supplier': 'ТОВ «Клін-Сервіс»',
    'tax_id': '33456789',
    'total': 8600.0,
    'currency': 'UAH',
    'date': '2026-11-11',
    'phone': '380442223344',
    'email': 'office@klin-service.ua',
    'address': 'м. Київ, вул. Клінінгова, 5',
    'iban': 'UA881111222233334444555566669',
    'bank': 'АТ «ОТП Банк»',
    'contact_person': 'Наталія Гриб',
}

USPACY_CALLS = (
    'configured',
    'find_deal_by_invoice',
    'find_or_create_company',
    'find_or_create_contact',
    'create_deal',
)


@contextlib.contextmanager
def fake_uspacy(**answers):
    """Replace the `uspacy` calls the adapter may make and record each one.

    Yields a list of `(name, args, kwargs)`; the answer for a name comes from
    `answers`, so a test controls what the CRM returns.
    """
    calls = []

    def recorder(name, answer):
        def call(*args, **kwargs):
            calls.append((name, args, kwargs))
            return answer

        return call

    original = {name: getattr(uspacy, name) for name in USPACY_CALLS}
    try:
        for name in USPACY_CALLS:
            setattr(uspacy, name, recorder(name, answers.get(name)))
        yield calls
    finally:
        for name, value in original.items():
            setattr(uspacy, name, value)


def named(calls, name):
    return [call for call in calls if call[0] == name]


def without(fields, *keys):
    return {key: value for key, value in fields.items() if key not in keys}


def test_configured_returns_what_uspacy_decides():
    for flag in (True, False):
        with fake_uspacy(configured=flag) as calls:
            assert UspacyConnector().configured() is flag
            assert calls == [('configured', (), {})]


def test_existing_deal_without_number_is_none_and_does_not_call_the_client():
    with fake_uspacy(find_deal_by_invoice={'id': 9}) as calls:
        assert UspacyConnector().existing_deal(without(FIELDS, 'number')) is None
        assert calls == []


def test_existing_deal_passes_number_and_tax_id():
    deal = {'id': 9, 'title': 'Рахунок №2026-14 — ТОВ «Клін-Сервіс»'}
    with fake_uspacy(find_deal_by_invoice=deal) as calls:
        found = UspacyConnector().existing_deal(FIELDS)
    assert found is deal
    assert calls == [('find_deal_by_invoice', ('2026-14', '33456789'), {})]


def test_ensure_company_without_supplier_is_none_and_does_not_call_the_client():
    with fake_uspacy(find_or_create_company={'id': 55}) as calls:
        fields = without(FIELDS, 'supplier')
        assert UspacyConnector().ensure_company(fields, DOC_TYPE) is None
        assert calls == []


def test_ensure_company_passes_the_product_supplier_details():
    company = {'id': 55, 'title': 'ТОВ «Клін-Сервіс»'}
    with fake_uspacy(find_or_create_company=company) as calls:
        result = UspacyConnector().ensure_company(FIELDS, DOC_TYPE)
    assert result is company
    assert calls == [
        (
            'find_or_create_company',
            (FIELDS['supplier'], crm._supplier_details(FIELDS, DOC_TYPE)),
            {},
        )
    ]


def test_ensure_contact_without_person_is_none_and_does_not_call_the_client():
    with fake_uspacy(find_or_create_contact={'id': 77}) as calls:
        fields = without(FIELDS, 'contact_person')
        assert UspacyConnector().ensure_contact(fields, {'id': 55}) is None
        assert calls == []


def test_ensure_contact_passes_company_phone_and_email():
    contact = {'id': 77, 'title': 'Наталія Гриб'}
    with fake_uspacy(find_or_create_contact=contact) as calls:
        result = UspacyConnector().ensure_contact(FIELDS, {'id': 55})
        assert result is contact
        assert calls == [
            (
                'find_or_create_contact',
                ('Наталія Гриб', 55),
                {'phone': '380442223344', 'email': 'office@klin-service.ua'},
            )
        ]
    # Without a company the contact is still created, just not linked.
    with fake_uspacy(find_or_create_contact=contact) as calls:
        UspacyConnector().ensure_contact(FIELDS, None)
    assert calls == [
        (
            'find_or_create_contact',
            ('Наталія Гриб', None),
            {'phone': '380442223344', 'email': 'office@klin-service.ua'},
        )
    ]


def test_create_deal_sends_what_the_product_decided():
    title = 'Рахунок №2026-14 — ТОВ «Клін-Сервіс»'
    answer = {'id': 900, 'title': title, 'ignored': 'not part of the deal'}
    route = {'destination': 'Approval', 'reason': 'amount above the limit'}
    with fake_uspacy(create_deal=answer) as calls:
        deal = UspacyConnector().create_deal(
            title=title,
            fields=FIELDS,
            company={'id': 55},
            contact={'id': 77},
            doc_id='abc123',
            route=route,
            doc_type=DOC_TYPE,
        )
    assert deal == {'id': 900, 'title': title}
    assert calls == [
        (
            'create_deal',
            (),
            {
                'title': title,
                'amount': 8600.0,
                'currency': 'UAH',
                'comments': crm._deal_comment(FIELDS, 'abc123', route, DOC_TYPE),
                'company_id': 55,
                'contact_ids': [77],
            },
        )
    ]


def test_create_deal_without_contact_sends_no_contact_ids():
    with fake_uspacy(create_deal={'id': 901, 'title': 'Рахунок №2026-14'}) as calls:
        deal = UspacyConnector().create_deal(
            title='Рахунок №2026-14',
            fields=FIELDS,
            company={'id': 55},
            contact=None,
            doc_id=None,
            doc_type=DOC_TYPE,
        )
    assert deal == {'id': 901, 'title': 'Рахунок №2026-14'}
    payload = named(calls, 'create_deal')[0][2]
    assert payload['company_id'] == 55
    assert payload['contact_ids'] is None


def test_create_deal_falls_back_to_the_profile_currency():
    fields = without(FIELDS, 'currency')
    assert 'currency' not in fields
    assert profiles.default_currency('invoice_ua') == 'UAH'
    with fake_uspacy(create_deal={'id': 902, 'title': 'Рахунок №2026-14'}) as calls:
        UspacyConnector().create_deal(
            title='Рахунок №2026-14',
            fields=fields,
            company={'id': 55},
            contact={'id': 77},
            doc_id='abc123',
            route={'destination': 'Approval', 'reason': 'amount above the limit'},
            doc_type='invoice_ua',
        )
    payload = named(calls, 'create_deal')[0][2]
    assert payload['currency'] == 'UAH'


def main():
    for name, case in sorted(globals().items()):
        if name.startswith('test_') and callable(case):
            case()
            print(f'ok  {name}')
    print('uspacy connector checks passed')


if __name__ == '__main__':
    main()
