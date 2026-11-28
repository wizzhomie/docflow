"""Where a confirmed document goes: history, a demo deal, or the live CRM.

No network here. `crm.active_connector` is replaced with a fake that records
every call it receives, so "the connector was not asked" is an assertion and not
a hope; the document history is passed in explicitly.

The product promise these checks defend: the same invoice is confirmed once.
A history match must win without a single call to the CRM, a demo must stay on
the host, and a failed enrichment must be visible in the answer instead of a
card that looks complete.

Run: python3 tests/test_crm_resolve.py
"""

import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import crm  # noqa: E402

FIELDS = {
    'number': '2026-501',
    'date': '2026-01-27',
    'supplier': 'ТОВ «Терра-Буд»',
    'tax_id': '33445566',
    'total': 1234.56,
    'vat': 205.76,
    'currency': 'UAH',
    'contact_person': 'Олена Ткаченко',
    'phone': '380441112233',
    'email': 'billing@terra-bud.ua',
}

ROUTE = {'destination': 'sales', 'reason': 'supplier invoice'}

# Calls that leave the host or alter the CRM. `configured()` is asked once for
# the answer's shape even on the history and demo paths, so it is tracked apart.
NETWORK_CALLS = {'existing_deal', 'ensure_company', 'ensure_contact', 'create_deal'}


def history_row(**overrides):
    row = {
        'id': 'doc-hist-1',
        'filename': 'invoice_2026-501.pdf',
        'fields': dict(FIELDS),
    }
    row.update(overrides)
    return row


class FakeConnector:
    """Records what the answer asked of the CRM; fails only where told to."""

    name = 'fake'

    def __init__(self, configured=True, existing=None, fail=()):
        self._configured = configured
        self._existing = existing
        self.fail = set(fail)
        self.calls = []
        self.company_arg = 'not called'
        self.created = {}

    def configured(self):
        self.calls.append('configured')
        return self._configured

    def existing_deal(self, fields):
        self.calls.append('existing_deal')
        return self._existing

    def ensure_company(self, fields, doc_type=None):
        self.calls.append('ensure_company')
        if 'ensure_company' in self.fail:
            raise RuntimeError('company lookup failed')
        return {'id': 'company-7', 'title': fields.get('supplier')}

    def ensure_contact(self, fields, company):
        self.calls.append('ensure_contact')
        self.company_arg = company
        if 'ensure_contact' in self.fail:
            raise RuntimeError('contact lookup failed')
        return {'id': 'contact-9', 'title': fields.get('contact_person')}

    def create_deal(self, *, title, fields, company, contact, doc_id, route=None, doc_type=None):
        self.calls.append('create_deal')
        self.created = {
            'title': title,
            'company': company,
            'contact': contact,
            'doc_id': doc_id,
            'route': route,
            'doc_type': doc_type,
        }
        if 'create_deal' in self.fail:
            raise RuntimeError('deal creation failed')
        return {'id': 'deal-1', 'title': title}

    def network_calls(self):
        return [name for name in self.calls if name in NETWORK_CALLS]


@contextmanager
def use_connector(connector):
    """The one seam these checks own; `crm.py` keeps its own import binding."""
    original = crm.active_connector
    crm.active_connector = lambda: connector
    try:
        yield connector
    finally:
        crm.active_connector = original


def resolve(
    connector,
    *,
    history=(),
    demo=False,
    doc_id='doc-new-1',
    fields=None,
    doc_title='Рахунок',
    profile_code=None,
    route=ROUTE,
):
    with use_connector(connector):
        return crm.resolve_deal(
            doc_id,
            dict(FIELDS if fields is None else fields),
            doc_title,
            profile_code,
            route,
            list(history),
            demo,
        )


def test_history_match_creates_nothing_and_says_history():
    connector = FakeConnector()
    row = history_row(crm_deal_id='deal-777')

    result = resolve(connector, history=[row])

    assert connector.network_calls() == [], 'a known invoice must not reach the CRM'
    assert result['duplicate'] is True
    assert result['duplicate_source'] == 'history'
    assert result['deal'] == {
        'id': 'deal-777',
        'title': 'Already confirmed: invoice_2026-501.pdf',
    }
    assert 'error' not in result


def test_history_match_without_stored_deal_id_names_the_document():
    # History rows confirmed before the CRM link exist; they still answer.
    connector = FakeConnector()

    result = resolve(connector, history=[history_row()])

    assert connector.network_calls() == []
    assert result['duplicate_source'] == 'history'
    assert result['deal']['id'] == 'HISTORY-doc-hist-1'
    assert result['deal']['title'] == 'Already confirmed: invoice_2026-501.pdf'


def test_different_period_is_not_a_history_match():
    other = history_row(fields={**FIELDS, 'date': '2026-02-27'})

    result = resolve(FakeConnector(), history=[other])

    assert 'duplicate_source' not in result
    assert result['deal']['id'] == 'deal-1'


def test_demo_deal_is_simulated_and_stays_offline():
    connector = FakeConnector()

    result = resolve(connector, demo=True, doc_id='doc-demo-3')

    assert connector.network_calls() == [], 'a demo must not touch the CRM'
    assert result['demo'] is True
    assert result['simulated'] is True
    assert result['configured'] is False
    assert result['deal']['id'] == 'DEMO-doc-demo-3'
    assert result['deal']['title'] == 'Рахунок №2026-501 — ТОВ «Терра-Буд»'


def test_demo_wins_over_an_available_crm():
    # A configured CRM must not turn a demonstration into a real deal.
    connector = FakeConnector(configured=True)

    result = resolve(connector, demo=True)

    assert result['configured'] is False
    assert result['simulated'] is True
    assert connector.network_calls() == []


def test_unconfigured_crm_answers_without_a_deal():
    connector = FakeConnector(configured=False)

    result = resolve(connector)

    assert result['configured'] is False
    assert 'deal' not in result
    assert 'error' not in result
    assert connector.network_calls() == []


def test_company_failure_is_visible_and_the_deal_is_still_created():
    connector = FakeConnector(fail={'ensure_company'})

    result = resolve(connector)

    assert result['company_error'] == 'company lookup failed'
    assert 'error' not in result, 'a failed company is not a failed deal'
    assert 'deal' in result
    assert connector.company_arg is None, 'the contact must not point at a company that failed'
    assert result['company'] == {'id': None, 'title': None}
    assert result['contact'] == {'id': 'contact-9', 'title': 'Олена Ткаченко'}


def test_contact_failure_is_visible_and_the_deal_is_still_created():
    connector = FakeConnector(fail={'ensure_contact'})

    result = resolve(connector)

    assert result['contact_error'] == 'contact lookup failed'
    assert 'error' not in result
    assert 'deal' in result
    assert result['contact'] == {'id': None, 'title': None}


def test_deal_failure_is_reported_not_raised():
    connector = FakeConnector(fail={'create_deal'})

    result = resolve(connector)

    assert result['error'] == 'deal creation failed'
    assert 'deal' not in result


def test_successful_path_returns_deal_company_and_contact():
    connector = FakeConnector()

    result = resolve(connector, doc_id='doc-42', profile_code='invoice')

    assert result['configured'] is True
    assert result['provider'] == 'fake'
    assert result['deal'] == {
        'id': 'deal-1',
        'title': 'Рахунок №2026-501 — ТОВ «Терра-Буд»',
    }
    assert result['company'] == {'id': 'company-7', 'title': 'ТОВ «Терра-Буд»'}
    assert result['contact'] == {'id': 'contact-9', 'title': 'Олена Ткаченко'}
    assert result['route'] == ROUTE
    assert connector.created['doc_id'] == 'doc-42'
    assert connector.created['doc_type'] == 'invoice'
    assert connector.created['contact'] == {
        'id': 'contact-9',
        'title': 'Олена Ткаченко',
    }
    assert 'error' not in result and 'company_error' not in result and 'contact_error' not in result


def test_existing_crm_deal_is_reported_as_a_crm_duplicate():
    connector = FakeConnector(existing={'id': 'deal-crm-5', 'title': 'Invoice 2026-501'})

    result = resolve(connector)

    assert result['duplicate'] is True
    assert result['duplicate_source'] == 'crm'
    assert result['deal'] == {'id': 'deal-crm-5', 'title': 'Invoice 2026-501'}
    assert 'create_deal' not in connector.calls, 'a second deal must not be created'


def test_callable_active_connector_is_restored():
    # These checks replace a module binding; leaving it behind would leak into
    # every suite that runs after this file in one pytest process.
    with use_connector(FakeConnector()):
        assert crm.active_connector() is not None
    assert crm.active_connector.__name__ == 'active'


def main():
    for name, case in sorted(globals().items()):
        if name.startswith('test_') and callable(case):
            case()
            print(f'ok  {name}')
    print('crm resolve checks passed')


if __name__ == '__main__':
    main()
