import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import settings
from profiles import DEFAULT_PROFILE, detect_profile, ocr_langs, source_labels
from profiles.suppliers import get_supplier_profile
from validation import validate

MONEY = r'([\d\u00a0\s]+[.,]\d{2})'

IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.tif', '.tiff', '.bmp'}

# Evidence labels used when a profile does not name a field; English, no market
# assumptions. The profile's SOURCE_LABELS replace them per document type.
SOURCE_FALLBACKS = {
    'number': 'Document number',
    'date': 'Document date',
    'supplier': 'Supplier block',
    'tax_id': 'Tax ID',
    'total': 'Amount due',
    'vat': 'VAT',
    'currency': 'Detected from text',
    'address': 'Address',
    'phone': 'Phone',
    'email': 'Email',
    'bank': 'Bank',
    'iban': 'IBAN',
    'contact_person': 'Contact person',
    'recipient': 'Payee block',
    'payer': 'Payer block',
    'account': 'Settlement account',
}


def _build_patterns(
    tax_id: str | None,
    supplier_name: str | None,
    document_profile=DEFAULT_PROFILE,
) -> dict:
    """Build regex patterns from document profile + supplier profile."""
    profile = get_supplier_profile(tax_id, supplier_name)
    labels = profile['labels']
    tax_prefixes = profile['tax_prefixes']
    overrides = profile['overrides']

    supplier_labels = '|'.join(labels['supplier'])
    buyer_labels = '|'.join(labels['buyer'])
    tax_prefixes_re = '|'.join(tax_prefixes)
    # Stop words for supplier name extraction: only buyer labels (next block)
    supplier_stop = '|'.join(labels['buyer'])
    # Full stop for block extraction
    block_stop = '|'.join(
        labels['supplier'] + labels['buyer'] + tax_prefixes + labels.get('address', [])
    )
    address_labels = '|'.join(labels.get('address', []))
    phone_labels = '|'.join(labels.get('phone', []))
    email_labels = '|'.join(labels.get('email', []))
    bank_labels = '|'.join(labels.get('bank', []))
    iban_labels = '|'.join(labels.get('iban', []))
    contact_labels = '|'.join(labels.get('contact', []))
    total_re = '|'.join(document_profile.TOTAL_LABELS)
    subtotal_re = '|'.join(document_profile.SUBTOTAL_LABELS)
    vat_re = '|'.join(document_profile.VAT_LABELS)
    # A date is printed either as digits or in words — «від 09 грудня 2025 р.» is
    # ordinary on a Ukrainian invoice — and the profile owns both shapes.
    date_re = (
        r'\d{1,2}\s*[.\-/]\s*\d{1,2}\s*[.\-/]\s*\d{2,4}'
        + r'|' + getattr(document_profile, 'DATE_WORD_RE', '')
    )
    number_re = (
        document_profile.TITLE_RE
        + getattr(document_profile, 'NUMBER_CONTEXT_RE', '')
        + r'\s*(?:'
        + '|'.join(document_profile.NUMBER_MARKERS)
        + r')\s*'
        r'([\w\-/]+)'
        r'(?:\s*(?:' + '|'.join(document_profile.DATE_PREFIXES) + r')\s*'
        r'(' + date_re + r'))?'
    )

    return {
        'supplier_labels': supplier_labels,
        'buyer_labels': buyer_labels,
        'tax_prefixes': tax_prefixes_re,
        'supplier_stop': supplier_stop,
        'block_stop': block_stop,
        'total_re': total_re,
        'subtotal_re': subtotal_re,
        'vat_re': vat_re,
        'number_re': number_re,
        'date_re': date_re,
        'currency': overrides.get('currency', document_profile.DEFAULT_CURRENCY),
        'vat_rate': overrides.get('vat_rate', document_profile.VAT_RATE),
        'vat_zero_re': document_profile.VAT_ZERO_RE,
        'vat_detail_re': document_profile.VAT_DETAIL_RE,
        'address_labels': address_labels,
        'phone_labels': phone_labels,
        'email_labels': email_labels,
        'bank_labels': bank_labels,
        'iban_labels': iban_labels,
        'contact_labels': contact_labels,
    }


def _ocr_image(path: Path) -> str:
    if not shutil.which('tesseract'):
        return ''
    try:
        out = subprocess.run(
            [
                'tesseract',
                str(path),
                'stdout',
                '-l',
                ocr_langs(),
                '--psm',
                '4',
                '-c',
                'preserve_interword_spaces=1',
            ],
            capture_output=True,
            timeout=120,
        )
        return out.stdout.decode('utf-8', errors='ignore')
    except Exception:
        return ''


def _ocr_pdf(path: Path) -> str:
    """Text of the first pages of a scan, within a time budget.

    The upload limit bounds the PDF, not the OCR: rendering every page of a
    200-page scan at 300 dpi fills the temporary folder, and Tesseract needs
    around three seconds a page — a document that would occupy the process for
    ten minutes and fails the request anyway. The fields an invoice or an act
    carries are on the first pages, so only those are read, and the budget stops
    a pathological scan even before the page count would.
    """
    if not shutil.which('tesseract') or not shutil.which('pdftoppm'):
        return ''
    limit = max(1, settings.MAX_OCR_PAGES)
    deadline = time.monotonic() + settings.MAX_OCR_SECONDS
    with tempfile.TemporaryDirectory() as tmp:
        prefix = str(Path(tmp) / 'page')
        try:
            subprocess.run(
                [
                    'pdftoppm', '-r', '300', '-f', '1', '-l', str(limit),
                    '-png', str(path), prefix,
                ],
                capture_output=True,
                check=True,
                timeout=180,
            )
        except Exception:
            return ''
        pages = sorted(Path(tmp).glob('page*.png'))[:limit]
        text: list[str] = []
        for page in pages:
            # A budget of zero is "spend nothing", stated rather than left to the
            # clock: `time.monotonic()` on Windows ticks in milliseconds, two reads
            # can return the same value, and the comparison below would then pass
            # for every page — the opposite of what a zero budget asks for.
            if settings.MAX_OCR_SECONDS <= 0 or time.monotonic() > deadline:
                break
            text.append(_ocr_image(page))
        return '\n'.join(text)


def extract_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {'.txt', '.md'}:
        return path.read_text(encoding='utf-8', errors='ignore')
    if suffix in {'.html', '.htm'}:
        raw = path.read_text(encoding='utf-8', errors='ignore')
        raw = re.sub(r'<style.*?</style>', ' ', raw, flags=re.S | re.I)
        raw = re.sub(r'<script.*?</script>', ' ', raw, flags=re.S | re.I)
        raw = re.sub(r'<br\s*/?>', '\n', raw, flags=re.I)
        raw = re.sub(r'</(p|div|tr|h\d|li)>', '\n', raw, flags=re.I)
        raw = re.sub(r'</t[dh]>', '  ', raw, flags=re.I)
        raw = re.sub(r'<[^>]+>', '', raw)
        raw = raw.replace('&nbsp;', ' ').replace('&laquo;', '«').replace('&raquo;', '»')
        raw = raw.replace('&', '&').replace('&mdash;', '—')
        return raw
    if suffix in IMAGE_SUFFIXES:
        return _ocr_image(path)
    try:
        out = subprocess.run(
            ['pdftotext', '-layout', '-enc', 'UTF-8', str(path), '-'],
            capture_output=True,
            check=True,
            timeout=30,
        )
        text = out.stdout.decode('utf-8', errors='ignore')
    except Exception:
        text = ''
    if not text.strip() and suffix == '.pdf':
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            text = '\n'.join((page.extract_text() or '') for page in reader.pages)
        except Exception:
            text = ''
    if not text.strip() and suffix == '.pdf':
        text = _ocr_pdf(path)
    return text


def _clean(text: str) -> str:
    return text.replace('\u00a0', ' ').replace('\r', '')


def _num(raw: str | None) -> float | None:
    if not raw:
        return None
    value = raw.replace('\u00a0', '').replace(' ', '').replace(',', '.')
    try:
        return float(value)
    except ValueError:
        return None


def _money(raw: str | None) -> float | None:
    value = _num(raw)
    return round(value, 2) if value is not None else None


def _date(raw: str | None, months: dict | None = None,
          word_re: str | None = None) -> str | None:
    """A printed date as ISO, from digits or from words.

    «09.12.2025» and «9 грудня 2025 р.» must become the same shape: the date
    invariant accepts nothing else, and a date left in its printed form was the
    defect behind every `date: invariant failed` on a real invoice. Both shapes
    come from the profile — the core is handed a pattern and a month table, never
    a language.
    """
    if not raw:
        return None
    text = str(raw).strip()
    if word_re and months:
        worded = re.fullmatch(word_re, text, re.I)
        if worded:
            month = months.get(worded.group('month').lower())
            if not month:
                return None
            return (f"{int(worded.group('year'))}-{month:02d}-"
                    f"{int(worded.group('day')):02d}")
    parts = re.split(r'[.\-/]', text.replace(' ', ''))
    if len(parts) != 3:
        return raw
    day, month, year = parts
    if len(year) == 2:
        year = '20' + year
    return f'{year}-{month.zfill(2)}-{day.zfill(2)}'



def _tidy_supplier(value: str | None, tax_prefixes: str) -> str | None:
    """Cut a trailing tax identifier from the supplier name.

    Supplier labels run to the end of the line, so ``ТОВ «Чистий дім», ЄДРПОУ
    23456789`` arrives as one string. The tax id is a separate field and must
    not leak into the name, otherwise a confident wrong supplier reaches CRM.
    """
    if not value:
        return None
    cut = re.split(rf'[,;]?\s*(?:{tax_prefixes})\b', value, maxsplit=1, flags=re.I)[0]
    cleaned = re.sub(r'\s{2,}', ' ', cut).strip(' .,;:-|')
    # A column border in front of the name is not part of it.
    cleaned = re.sub(r'^[^\w\u0410-\u044f\u0406\u0456\u0407\u0457\u0404\u0454\u0490\u0491]+', '', cleaned).strip()
    # An opening quote without its pair is OCR noise, not part of the name.
    if cleaned.count('"') % 2:
        cleaned = cleaned.replace('"', '').strip()
    if cleaned.count('«') != cleaned.count('»'):
        cleaned = cleaned.replace('«', '').replace('»', '').strip()
    return cleaned or None


def _field(value, source, confidence):
    # The base weight is kept apart from the current one: `revise` may run more
    # than once (the meaning layer changes fields after the first parse) and a
    # penalty applied twice would quietly halve a confidence that was already
    # halved.
    return {'value': value, 'source': source, 'confidence': confidence,
            'base_confidence': confidence}


def _last_money(line: str) -> float | None:
    matches = re.findall(MONEY, line)
    return _money(matches[-1]) if matches else None


# OCR drops the decimal separator often enough to matter: «5 550,00» comes back as
# «555000», «5550.00» as «555000», and a money pattern that insists on the separator
# then finds nothing on the one line that carries the total. The repair is applied
# only on a line that a total label already selected, and the value keeps a low
# weight so a wrong reading cannot outrank a clean number.
GLUED = re.compile(r'(?<![\d.,])(\d{5,7})(?![\d.,])')


def _glued_money(line: str) -> float | None:
    """A separator-less digit run read as kopecks: «555000» -> 5550.00."""
    flat = re.sub(r'[\s\u00a0]', '', line)
    matches = GLUED.findall(flat)
    if not matches:
        return None
    value = round(int(matches[-1]) / 100, 2)
    return value if value >= 1 else None



EMAIL_RE = re.compile(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}')


def _digits(raw: str) -> str:
    return re.sub(r'\D', '', raw or '')


def _label_value(text: str, labels: str) -> str | None:
    """Value that follows an explicit label on the same line, or None."""
    match = re.search(rf'(?:{labels})\s*[:\-]?\s*([^\n]+)', text, re.I)
    if not match:
        return None
    value = match.group(1).strip(' .,;:-')
    return value or None


def _party_name(text: str, labels: str | None, status_prefixes=()) -> str | None:
    """The name printed after a party label, on the same line.

    A scanned payment form puts the label and the value in two columns, and OCR
    leaves the column border behind («Одержувачі   | ФОП Волошин»), so leading
    separators are dropped and a run of spaces ends the value: what follows the
    gap is another column (address, tax id), not part of the name.
    """
    if not labels:
        return None
    for line in text.splitlines():
        # A party value is separated by a colon or by a column gap. A single space
        # after the label starts a phrase, not a name: «Платник податку на прибуток
        # на загальних підставах» is the taxpayer status line, not the payer.
        # The label must open the line: «Банк отримувача» and «отримувач послуг» are
        # other people's headings, and «КРЕДИТ рах Ме» is a bank column, not a party.
        match = re.search(rf'^\W*(?:{labels})\s*(?:[:\-]\s*|\s{{2,}})(.+)$', line, re.I)
        if not match:
            continue
        value = re.split(r'\s{3,}|\t|[;|]', match.group(1))[0]
        value = value.strip(' .,;:-|\u00ab\u00bb"')
        if any(re.match(prefix, value, re.I) for prefix in status_prefixes):
            # The label opened the line, but what follows is a status phrase
            # («платник податку…»), not a party name.
            continue
        if re.search(r'[A-Za-z\u0410-\u044f\u0406\u0456\u0407\u0457\u0404\u0454\u0490\u0491]', value):
            return value
    return None


def _extract_phone(text: str, profile) -> str | None:
    """Only a labelled phone or an explicit country-code number; never a random digit run."""
    labels = '|'.join(profile.LABELS.get('phone', []))
    patterns = [re.compile(profile.PHONE_RE), re.compile(profile.PHONE_LOCAL_RE)]
    for line in text.splitlines():
        if labels and re.search(labels, line, re.I):
            for pattern in patterns:
                match = pattern.search(line)
                if match:
                    phone = _normalise_phone(match.group(0), profile)
                    if phone:
                        return phone
    match = re.search(profile.PHONE_RE, text)
    return _normalise_phone(match.group(0), profile) if match else None


def _normalise_phone(raw: str, profile) -> str | None:
    digits = _digits(raw)
    trunk = profile.PHONE_TRUNK_PREFIX
    if trunk and digits.startswith(trunk) and len(digits) == len(trunk) + 10:
        digits = profile.PHONE_COUNTRY_CODE[0] + digits
    elif digits.startswith('0'):
        digits = profile.PHONE_COUNTRY_CODE + digits
    return digits if 11 <= len(digits) <= 13 else None


def _extract_account(text: str, profile) -> str | None:
    """A «р/р» account printed without the UA prefix is the same requisite as an IBAN."""
    pattern = getattr(profile, 'ACCOUNT_RE', None)
    if not pattern:
        return None
    labels = '|'.join(profile.LABELS.get('iban', []))
    if not labels:
        return None
    for line in text.splitlines():
        if not re.search(labels, line, re.I):
            continue
        if re.search(profile.IBAN_RE, re.sub(r'\s', '', line).upper()):
            continue
        for match in re.finditer(r'\d[\d\s]{17,}', line):
            candidate = re.sub(r'\s', '', match.group(0))
            if re.fullmatch(pattern, candidate):
                return candidate
    return None


def _extract_iban(text: str, profile) -> str | None:
    # Grouping spaces differ per document, so whitespace is stripped before the
    # profile's format check; the canonical form is what reaches CRM.
    for match in re.finditer(profile.IBAN_CANDIDATE_RE, text.upper()):
        candidate = re.sub(r'\s', '', match.group(0))
        if re.fullmatch(profile.IBAN_RE, candidate):
            return candidate
    return None


def _extract_email(text: str) -> str | None:
    match = EMAIL_RE.search(text)
    return match.group(0).strip('.,;') if match else None


def _find_supplier_and_tax_id(
    text: str, flat: str, patterns: dict
) -> tuple[str | None, str | None]:
    """The supplier and its tax id, found with one set of anchors.

    Called twice on purpose: the first pass uses the market's generic labels to
    learn who the supplier is, the second uses the labels of that supplier. It is
    one function because two copies of this search drift apart, and the copy
    nobody re-reads is the one that keeps a wrong value.
    """
    supplier = None
    match = re.search(rf'(?:{patterns["supplier_labels"]})\s*[:\s]\s*(.+)', flat, re.I)
    if match:
        supplier = re.split(
            rf'\s{{2,}}|\s+(?:{patterns["supplier_stop"]})\b',
            match.group(1).strip(),
            flags=re.I,
        )[0].strip(' .,;')
        supplier = _tidy_supplier(supplier, patterns['tax_prefixes'])

    # Anchor at the supplier label, not at the first line. A buyer-first layout
    # prints the buyer's tax id before the supplier's; slicing from the supplier
    # anchor makes the supplier's tax id the first one the search can meet.
    supplier_at = re.search(rf'(?:{patterns["supplier_labels"]})', text, re.I)
    block = text[supplier_at.start():] if supplier_at else text
    tax_match = re.search(
        rf'(?:{patterns["tax_prefixes"]})[^\d\n]{{0,15}}(\d{{8,12}})', block, re.I
    )
    return supplier, (tax_match.group(1) if tax_match else None)


def parse_invoice(
    text: str,
    items: list[dict] | None = None,
    tax_id: str | None = None,
    supplier_name: str | None = None,
    profile=None,
) -> dict:
    profile = profile or detect_profile(text)
    labels = {**SOURCE_FALLBACKS, **source_labels(profile.CODE)}
    t = _clean(text)
    flat = re.sub(r'[ \t]+', ' ', t)

    # First pass: the market's generic labels are enough to learn who the supplier
    # is; the second pass below uses that supplier's own labels.
    temp_patterns = _build_patterns(None, None, profile)
    supplier, tax_id = _find_supplier_and_tax_id(t, flat, temp_patterns)

    patterns = _build_patterns(tax_id, supplier, profile)

    number = date = None
    months = getattr(profile, 'MONTHS', None)
    word_re = getattr(profile, 'DATE_WORD_RE', None)
    m = re.search(patterns['number_re'], flat, re.I)
    if m:
        number = m.group(1)
        date = _date(m.group(2), months, word_re)

    if date is None:
        # «Сплатити до 17.04.2024» sits above the invoice date on a payment form, so
        # a deadline line is skipped instead of winning the first match.
        deadlines = getattr(profile, 'PAYMENT_DEADLINE_LABELS', ())
        deadline_re = re.compile('|'.join(deadlines), re.I) if deadlines else None
        pattern = re.compile(rf'(?<!\d)(?:{patterns["date_re"]})(?!\d)', re.I)
        for line in flat.splitlines():
            if deadline_re is not None and deadline_re.search(line):
                continue
            dm = pattern.search(line)
            if dm:
                date = _date(dm.group(0), months, word_re)
                break

    supplier, tax_id = _find_supplier_and_tax_id(t, flat, patterns)

    total = vat = None
    vat_found = False
    for line in t.splitlines():
        low = line.lower()
        is_total_line = bool(
            re.search(rf'(?:{patterns["total_re"]})', low)
            or total is None
            and re.match(rf'\s*(?:{patterns["subtotal_re"]})\b', low)
        )
        if is_total_line:
            value = _last_money(line)
            if value is None:
                value = _glued_money(line)
            if value is not None:
                total = value
        # «Всього з ПДВ» carries the VAT label and the total: reading it as a VAT
        # line makes the total its own VAT, so a total line is never a VAT line.
        if not is_total_line and re.search(rf'(?:{patterns["vat_re"]})', low) and not vat_found:
            if re.search(patterns['vat_zero_re'], low):
                vat = 0.0
                vat_found = True
            else:
                # OCR routinely turns «20%» into «2090», so an amount on a VAT
                # line counts even without the detail marker.
                value = _last_money(line)
                if value is not None:
                    vat = value
                    vat_found = True

    # No «last money in the document» fallback on purpose: on an invoice that ends
    # with «У тому числі ПДВ: 925,00» the last number is the VAT, and a confident
    # wrong total is worse than a missing one. Without a labelled line the field
    # stays empty and review sees it. (`items_sum`/`vat` invariants then say so.)

    currency = patterns['currency']
    for code, markers in profile.CURRENCY.items():
        if any(re.search(marker, flat, re.I) for marker in markers):
            currency = code
            break

    status_prefixes = tuple(getattr(profile, 'PARTY_STATUS_PREFIXES', ()))
    recipient = _party_name(
        t, '|'.join(getattr(profile, 'RECIPIENT_LABELS', [])), status_prefixes
    )
    payer = _party_name(t, '|'.join(getattr(profile, 'PAYER_LABELS', [])), status_prefixes)
    same_party = getattr(profile, 'SAME_PARTY_RE', None)
    if payer and same_party and re.fullmatch(same_party, payer.strip()):
        # «Платник: той самий» means the payer is the party named above, not a
        # party called «той самий»: copy the recipient rather than a phrase.
        payer = recipient
    phone = _extract_phone(t, profile)
    email = _extract_email(t)
    iban = _extract_iban(t, profile)
    account = _extract_account(t, profile) if hasattr(profile, 'ACCOUNT_RE') else None
    bank = _label_value(t, patterns['bank_labels'])
    address = _label_value(t, patterns['address_labels'])
    contact_person = _label_value(t, patterns['contact_labels'])

    fields = {
        'number': _field(number, labels['number'], 0.95 if number else 0.0),
        'date': _field(date, labels['date'], 0.9 if date else 0.0),
        'supplier': _field(supplier, labels['supplier'], 0.85 if supplier else 0.0),
        'tax_id': _field(tax_id, labels['tax_id'], 0.85 if tax_id else 0.0),
        'total': _field(total, labels['total'], 0.9 if total is not None else 0.0),
        'vat': _field(vat, labels['vat'], 0.75 if vat is not None else 0.0),
        'currency': _field(currency, labels['currency'], 0.6),
        **(
            {
                'recipient': _field(recipient, labels.get('recipient', 'Payee'), 0.75 if recipient else 0.0),
                'payer': _field(payer, labels.get('payer', 'Payer'), 0.7 if payer else 0.0),
            }
            if hasattr(profile, 'RECIPIENT_LABELS')
            else {}
        ),
        'address': _field(address, labels['address'], 0.7 if address else 0.0),
        'phone': _field(phone, labels['phone'], 0.8 if phone else 0.0),
        'email': _field(email, labels['email'], 0.8 if email else 0.0),
        'bank': _field(bank, labels['bank'], 0.65 if bank else 0.0),
        'iban': _field(iban, labels['iban'], 0.8 if iban else 0.0),
        **(
            {'account': _field(
                account,
                labels.get('account') or SOURCE_FALLBACKS.get('account', 'Account'),
                0.8 if account else 0.0,
            )}
            if hasattr(profile, 'ACCOUNT_RE')
            else {}
        ),
        'contact_person': _field(contact_person, labels['contact_person'], 0.65 if contact_person else 0.0),
    }

    return revise({
        'fields': fields,
        'type': profile.CODE,
        'type_label': profile.NAME,
        'doc_title': profile.DOC_TITLE,
        'field_labels': dict(getattr(profile, 'UI_LABELS', {})),
        'default_currency': profile.DEFAULT_CURRENCY,
    }, items, profile)


def revise(parsed: dict, items: list | None, profile) -> dict:
    """Run the invariants over a parse and fold the verdict back into it.

    Any step that changes a field after the first parse — the meaning layer is
    the one that does — has to come back through here. Otherwise a pointer that
    names a real line but the wrong line (the VAT line as the total) would be
    copied into the record with no invariant seeing it, which is the exact class
    of confident error this pipeline exists to stop.
    """
    fields = parsed['fields']
    validation = validate(fields, items, profile)
    for key, passed in validation['ok'].items():
        if key in fields:
            base = fields[key].get('base_confidence', fields[key]['confidence'])
            fields[key]['confidence'] = round(base * 0.5, 2) if passed is False else base
        elif key == 'items_sum' and passed is False:
            for field_key in ('total', 'vat'):
                base = fields[field_key].get('base_confidence', fields[field_key]['confidence'])
                fields[field_key]['confidence'] = round(base * 0.5, 2)

    core_confidences = [fields[key]['confidence'] for key in profile.CORE_FIELD_KEYS]
    parsed['confidence'] = round(sum(core_confidences) / len(core_confidences), 2)
    parsed['issues'] = validation['issues']
    return parsed


def parse_items(text: str) -> list[dict]:
    items = []
    for line in _clean(text).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = re.split(r'\s{2,}', stripped)
        if len(parts) >= 5 and re.fullmatch(r'\d+[.)]?', parts[0]):
            qty = _num(parts[-3])
            price = _money(parts[-2])
            amount = _money(parts[-1])
            name = ' '.join(parts[1:-3]).strip()
            if name and qty is not None and price is not None and amount is not None:
                items.append(
                    {
                        'name': name,
                        'qty': qty,
                        'price': price,
                        'amount': amount,
                    }
                )
                continue
        m = re.match(
            r'\s*\d+[.)]?\s+(?P<name>.+?)\s{2,}'
            r'(?P<qty>\d+(?:[.,]\d+)?)\s{2,}'
            r'(?P<price>[\d\s\u00a0]+[.,]\d{2})\s{2,}'
            r'(?P<amount>[\d\s\u00a0]+[.,]\d{2})\s*$',
            line,
        )
        if m:
            items.append(
                {
                    'name': m.group('name').strip(),
                    'qty': _num(m.group('qty')),
                    'price': _money(m.group('price')),
                    'amount': _money(m.group('amount')),
                }
            )
    return items
