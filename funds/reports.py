"""PDF rendering of investor documents (FAA Annex D 1.3: secure electronic format, PDF)."""

from decimal import Decimal

from django.template.loader import render_to_string
from django.utils import timezone


def _dec(data: dict) -> dict:
    out = {}
    for k, v in data.items():
        if isinstance(v, str):
            try:
                out[k] = Decimal(v) if k not in ('period_start', 'period_end') else v
            except Exception:
                out[k] = v
        elif isinstance(v, list):
            out[k] = [Decimal(x) if isinstance(x, str) else x for x in v]
        else:
            out[k] = v
    return out


def statement_html(st, lang: str) -> str:
    from datetime import date
    d = _dec(st.data)
    d['period_start'] = date.fromisoformat(st.data['period_start'])
    d['period_end'] = date.fromisoformat(st.data['period_end'])
    return render_to_string('funds/pdf/capital_statement.html', {
        'lang': lang, 'st': st, 'd': d, 'draft': st.state != st.APPROVED,
        'generated': timezone.localtime(),
    })


def statement_pdf(st, lang: str) -> bytes:
    from weasyprint import HTML     # imported lazily: needs the Pango system library
    return HTML(string=statement_html(st, lang)).write_pdf()
