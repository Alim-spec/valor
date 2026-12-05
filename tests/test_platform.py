"""Platform controls (TST-03): maker-checker, append-only ledger and audit, access, pages, waterfall wiring."""

from datetime import date, timedelta

import pytest
from django.core.management import call_command
from django.urls import reverse

from engine.money import D
from funds import services
from funds.models import Distribution, Event, Fund, Investment, LedgerEntry

pytestmark = pytest.mark.django_db

PAGES = ['dashboard', 'register', 'capital_accounts', 'investments', 'distributions', 'fees', 'equalisation',
         'service_levels', 'billing', 'acceptance', 'terms', 'audit', 'statements']


@pytest.fixture
def demo(monkeypatch):
    monkeypatch.setenv('DEMO_PASSWORD', 'test-password-123')
    call_command('seed_demo', verbosity=0, no_statements=True)
    return Fund.objects.get()


@pytest.fixture
def users(demo, django_user_model):
    return {u.username: u for u in django_user_model.objects.all()}


def test_pages_require_login(client, demo):
    for name in PAGES:
        r = client.get(reverse(name))
        assert r.status_code == 302 and reverse('login') in r['Location'], name
    assert client.get(reverse('healthz')).status_code == 200


@pytest.mark.parametrize('lang', ['en', 'ru'])
def test_all_pages_render(client, users, lang):
    client.force_login(users['operator'])
    for name in PAGES:
        r = client.get(reverse(name), {'lang': lang})
        assert r.status_code == 200, name
    assert 'Обзор' in client.get(reverse('dashboard'), {'lang': 'ru'}).content.decode()


def test_seeded_distribution_follows_waterfall(demo):
    dist = Distribution.objects.get(state=Distribution.APPROVED)
    t = dist.result['totals']
    assert D(t['lp']) + D(t['cir']) == dist.gross_amount
    assert D(t['gp']) + D(t['vehicle']) == D(t['cir'])
    # hurdle for each LP includes the written-off INV2 cost (limb B) and fees/expenses (limb C)
    for row in dist.result['partners'].values():
        assert D(row['hurdle_parts']['B']) > 0 and D(row['hurdle_parts']['C']) > 0
    lines = LedgerEntry.objects.filter(journal=f'DIST-{dist.pk}')
    assert sum(e.debit for e in lines) == sum(e.credit for e in lines)


def test_maker_cannot_approve(demo, users):
    dist = Distribution.objects.get(state=Distribution.DRAFT)
    with pytest.raises(services.SegregationOfDuties):
        services.approve_distribution(users['operator'], dist)
    services.approve_distribution(users['checker'], dist, override_reason='GP confirmed payment in transit')
    dist.refresh_from_db()
    assert dist.state == Distribution.APPROVED
    assert dist.investment.status == Investment.PARTIAL


def test_operator_cannot_reach_approval_endpoint(client, demo, users):
    dist = Distribution.objects.get(state=Distribution.DRAFT)
    client.force_login(users['operator'])
    r = client.post(reverse('distribution_decide', args=[dist.pk]), {'action': 'approve'})
    assert r.status_code == 403


def test_ledger_and_events_are_append_only(demo):
    entry = LedgerEntry.objects.first()
    entry.memo = 'changed'
    with pytest.raises(PermissionError):
        entry.save()
    with pytest.raises(PermissionError):
        entry.delete()
    with pytest.raises(PermissionError):
        Event.objects.first().delete()


def test_distribution_preview_and_submit(client, demo, users):
    client.force_login(users['operator'])
    inv = Investment.objects.get(code='INV3')
    data = {'investment': inv.pk, 'date': '2026-11-01', 'gross': '15000000', 'status': Investment.REALISED}
    r = client.post(reverse('distributions'), {**data, 'action': 'preview'})
    assert r.status_code == 200 and Distribution.objects.filter(investment=inv).count() == 0
    r = client.post(reverse('distributions'), {**data, 'action': 'submit'})
    assert r.status_code == 302
    assert Distribution.objects.get(investment=inv).state == Distribution.DRAFT


def test_capital_accounts_tie_out(demo):
    s = services.fund_summary(demo, date(2026, 11, 7))
    t = s['totals']
    assert t['commitment'] == D('150000000')
    assert t['paid_in'] == D('120000000')
    assert t['commitment'] - t['paid_in'] == t['unfunded']
    for a in s['accounts']:
        assert a.pnl == a.nav + a.distributed - a.paid_in


def test_equalisation_preview(demo):
    st = services.equalisation_preview(demo, 'LP07', D('10000000'), date(2026, 11, 7))
    assert st.catch_up > 0 and st.fee_equalisation > 0
    assert st.drawn_after['LP07'] == st.catch_up == sum(st.refunds.values())
    # after rebalancing every LP is drawn pro rata to Commitment (3 x 50m existing + 10m new)
    assert abs(st.drawn_after['LP01'] / D(50) - st.drawn_after['LP07'] / D(10)) < D('0.01')


def _csrf(client, url):
    client.get(url)
    return client.cookies['valor_csrf'].value


def test_double_submitted_login_lands_in_dashboard(demo):
    """Login form sent twice (double click): the second POST carries a rotated-out token.
    The user must end up in the workbench, not on a bare 403 page."""
    from django.test import Client
    c = Client(enforce_csrf_checks=True)
    url = reverse('login') + '?next=' + reverse('dashboard')
    token = _csrf(c, url)
    form = {'csrfmiddlewaretoken': token, 'username': 'operator', 'password': 'test-password-123'}
    assert c.post(url, form).status_code == 302
    r = c.post(url, form)                      # same, now stale, token
    assert r.status_code == 302 and r['Location'] == reverse('dashboard')
    assert c.get(r['Location']).status_code == 200


def test_stale_form_when_signed_out_returns_to_login(demo):
    from django.test import Client
    c = Client(enforce_csrf_checks=True)
    url = reverse('login')
    _csrf(c, url)
    r = c.post(url, {'csrfmiddlewaretoken': 'x' * 64, 'username': 'operator', 'password': 'test-password-123'})
    assert r.status_code == 302 and r['Location'].startswith(url)
    page = c.get(r['Location']).content.decode()
    assert 'out of date' in page


def test_vcpef_demo_shape(demo):
    """Valor's brief: VCPEF, 3 LPs x USD 50m, two at the start, one a year later, USD 120m contributed
    by the second anniversary, USD only."""
    from funds.models import Contribution, Partner
    assert demo.code == 'VCPEF'
    lps = [p for p in demo.partners.filter(kind=Partner.LP).order_by('code') if p.code != 'LP04']
    assert [p.code for p in lps] == ['LP01', 'LP02', 'LP03']     # LP04 signed, awaiting its condition
    admitted = [p.commitments.get().date for p in lps]
    assert admitted == [date(2024, 11, 1), date(2024, 11, 1), date(2025, 11, 1)]
    assert all(p.commitments.get().amount == D('50000000') for p in lps)
    contributed = Contribution.objects.filter(partner__fund=demo, funded_date__lte=date(2026, 11, 1))
    assert sum(c.amount_usd for c in contributed) == D('120000000')
    # USD, plus one tenge investment (INV3) at Valor's request (review F5)
    assert set(Contribution.objects.values_list('currency', flat=True)) == {'USD', 'KZT'}


def test_late_lp_is_equalised_as_if_admitted_at_initial_closing(demo):
    """After equalisation all three LPs hold the same position, and LP03's catch-up counts
    from the original drawdown dates (deemed), so its preferred return is in line with the others."""
    from funds.models import LedgerEntry
    accounts = {a.partner.code: a for a in services.capital_accounts(demo, date(2026, 11, 14))}
    assert accounts['LP01'].paid_in_investments - accounts['LP03'].paid_in_investments in (D('-0.01'), 0, D('0.01'))
    assert accounts['LP03'].unfunded == accounts['LP01'].unfunded == D('10000000.00')
    assert abs(accounts['LP03'].pref_accrued - accounts['LP01'].pref_accrued) < D('5000')
    lp03 = demo.partners.get(code='LP03')
    eq = lp03.contributions.filter(equalisation=True)
    assert eq.exists() and all(c.deemed_date < c.funded_date for c in eq)
    lines = LedgerEntry.objects.filter(journal='EQL-LP03')
    assert sum(e.debit for e in lines) == sum(e.credit for e in lines) > 0


# ---------- LPA review 03.12.2026 ----------

def test_pref_runs_only_on_capital_in_the_hurdle(demo):
    """LPA cl. 8.1(a)(i): the 8% runs on the contributions behind the cl. 8.2(b)(i) amounts only —
    capital sitting in other unresolved Investments earns no preferred return in this distribution."""
    lp = demo.partners.get(code='LP01')
    first = Distribution.objects.get(state=Distribution.APPROVED)      # INV1 exit, 30.09.2026
    st = services.lp_state(lp, exclude=first)
    on = date(2026, 9, 29)
    statuses = services.fund_statuses(demo, {first.investment_id: 'realised'})
    deal = services.pref_accrued(lp, st, on, investment_id=first.investment_id, statuses=statuses)
    whole = services.pref_accrued(lp, st, on)
    assert 0 < deal < whole


def test_partial_disposal_and_history_drive_the_fee_basis(demo, users):
    """LPA cl. 9.3(a)(ii): net invested cost drops disposed cost — written-off INV2 from its
    write-off date, a partial sale by the cost disposed — as at the end of the previous quarter."""
    lp = demo.partners.get(code='LP01')
    before = services._net_invested_cost(lp, date(2026, 6, 29))
    after_writeoff = services._net_invested_cost(lp, date(2026, 6, 30))
    inv2_share = sum(c.amount_usd for c in lp.contributions.filter(investment__code='INV2'))
    assert before - after_writeoff == inv2_share > 0
    draft = Distribution.objects.get(state=Distribution.DRAFT)
    assert draft.cost_disposed == D('4500000')
    services.approve_distribution(users['checker'], draft, override_reason='test')
    inv4 = demo.investments.get(code='INV4')
    share = services.funding_by_partner(inv4)[lp.pk] / sum(services.funding_by_partner(inv4).values())
    drop = services._net_invested_cost(lp, date(2026, 10, 29)) - services._net_invested_cost(lp, date(2026, 10, 31))
    assert abs(drop - D('4500000') * share) <= D('0.01')


def test_org_expenses_above_cap_reduce_future_fee(demo):
    """Organisational Expenses Cap = max(0,5% of Commitments, USD 2m); the excess offsets the fee."""
    base = services.fee_schedule(demo, date(2026, 3, 31))
    demo.organisational_expenses = D('2300000')          # cap here is USD 2m: excess 300 000
    demo.save()
    rows = services.fee_schedule(demo, date(2026, 3, 31))
    assert sum(r['net'] for r in base) - sum(r['net'] for r in rows) == D('300000.00')
    assert all(r['net'] >= 0 for r in rows)


# ---------- FAA review 03.12.2026 ----------

def test_valor_fees_rank_senior_to_distributions(demo, users):
    """FAA cl. 9.9: with a Valor invoice past due, approval needs a reason, which is logged."""
    from funds.models import AdminInvoice
    dist = Distribution.objects.get(state=Distribution.DRAFT)
    assert services.overdue_admin_invoices(demo, date(2026, 12, 3))
    with pytest.raises(services.FeesSenior):
        services.approve_distribution(users['checker'], dist)
    services.approve_distribution(users['checker'], dist, override_reason='GP instruction 03.12')
    assert Event.objects.filter(action='distribution.fees_senior_override', reason='GP instruction 03.12').exists()
    AdminInvoice.objects.update(paid=date(2026, 11, 1))
    assert services.overdue_admin_invoices(demo, date(2026, 12, 3)) == []


def test_capital_activity_fee_counts_actual_notices(demo):
    """Annex B 3.1-3.2: USD 250 per investor per notice actually issued, not per LP every quarter."""
    from funds.models import Contribution
    q = (date(2025, 1, 1), date(2025, 3, 31))
    expected = len(set(Contribution.objects.filter(partner__fund=demo, notice_date__range=q, equalisation=False)
                       .values_list('partner_id', 'drawdown_no')))
    assert services.notices_in_period(demo, *q) == expected > 0
    assert services.notices_in_period(demo, date(2026, 9, 30), date(2026, 9, 30)) >= 3   # INV1 distribution
    nxt = services.next_admin_invoice(demo, date(2026, 12, 3))
    assert nxt['start'] == date(2027, 1, 1) and nxt['arrears_start'] == date(2026, 10, 1)


def test_calendar_overrides_from_the_database(demo):
    """Government decrees move days off / working days; the calendar picks them up."""
    from funds.models import CalendarOverride
    cal = services.business_calendar()
    assert not cal.is_business_day(date(2026, 5, 27))     # Kurban Ait
    assert not cal.is_business_day(date(2027, 1, 4))      # 2 Jan 2027 (Saturday) moved to Monday
    CalendarOverride.objects.create(date=date(2027, 1, 9), kind='workday', name='Decree: working Saturday')
    CalendarOverride.objects.create(date=date(2027, 1, 8), kind='holiday', name='Decree: day off')
    cal = services.business_calendar()
    assert cal.is_business_day(date(2027, 1, 9)) and not cal.is_business_day(date(2027, 1, 8))


# ---------- Investor card 04.12.2026 ----------

def test_commitment_with_pending_condition_is_not_counted(demo):
    """A subscription signed subject to a condition precedent stays out of commitments, shares and fees."""
    lp04 = demo.partners.get(code='LP04')
    assert lp04.pk not in services.commitments(demo, date(2026, 12, 4))
    assert sum(services.commitments(demo, date(2026, 12, 4)).values()) == D('150000000')
    assert all(r['partner'].code != 'LP04' for r in services.fee_schedule(demo, date(2027, 3, 31)))
    c = lp04.commitments.get()
    c.cp_satisfied_on = date(2026, 12, 15)
    c.save()
    assert services.commitments(demo, date(2026, 12, 20))[lp04.pk] == D('50000000')
    assert lp04.pk not in services.commitments(demo, date(2026, 12, 10))
    assert services.admission_date(lp04) == date(2026, 12, 15)


def test_payment_holds_and_tax_warnings(demo):
    lp01, lp02, lp04 = (demo.partners.get(code=c) for c in ('LP01', 'LP02', 'LP04'))
    assert services.payment_holds(lp01) == []
    assert set(services.payment_holds(lp04)) == {'KYC not approved by the GP', 'No verified bank account'}
    assert services.tax_warnings(lp02, date(2026, 12, 4)) == ['W-8BEN-E expired 31.12.2025']
    assert 'GIIN missing for a Financial Institution' in services.tax_warnings(lp04, date(2026, 12, 4))
    missing = [c['type'] for c in services.kyc_checklist(lp02) if not c['doc']]
    assert missing == ['ubo']


def test_held_distribution_posts_to_a_held_account(demo, users):
    from funds.models import BankAccount
    lp03 = demo.partners.get(code='LP03')
    BankAccount.objects.filter(partner=lp03).update(verified_on=None)
    draft = Distribution.objects.get(state=Distribution.DRAFT)
    services.approve_distribution(users['checker'], draft, override_reason='test')
    line = LedgerEntry.objects.get(journal=f'DIST-{draft.pk}', partner=lp03)
    assert line.account == 'Distributions held — LP' and 'No verified bank account' in line.memo
    other = LedgerEntry.objects.get(journal=f'DIST-{draft.pk}', partner__code='LP01')
    assert other.account == 'Distributions payable — LP'


@pytest.mark.parametrize('lang', ['en', 'ru'])
def test_partner_card_renders_without_personal_ids(client, users, demo, lang):
    client.force_login(users['gp'])
    for p in demo.partners.all():
        r = client.get(reverse('partner', args=[p.pk]) + f'?lang={lang}')
        assert r.status_code == 200
        assert b'DEMO0000123' not in r.content            # ID number masked


def test_admin_edits_are_logged_without_values(client, users, demo):
    from funds.models import PersonalData
    client.force_login(users['operator'])
    person = PersonalData.objects.first()
    url = reverse('admin:funds_personaldata_change', args=[person.pk])
    assert client.get(url).status_code == 200
    r = client.post(url, {'partner': person.partner_id, 'role': person.role, 'full_name': 'Changed Name',
                          'nationality': person.nationality, 'id_document': 'Passport', 'id_number': 'SECRET999',
                          'address': '', 'ownership_pct': ''})
    assert r.status_code == 302
    ev = Event.objects.filter(action='register.changed', object_type='PersonalData').latest('id')
    assert ev.after == {'fields': ['full_name', 'id_number']}
    assert 'SECRET999' not in str(ev.after) + str(ev.before) + ev.reason
    client.force_login(users['checker'])                    # Approver cannot open personal data
    assert client.get(url).status_code == 403


def test_additional_lp_pref_and_fee_match_original_lps(demo):
    """Valor review F2 / LPA cl. 8.1(a), 9.3(c)(ii): LP03 (admitted 01.11.2025) is deemed admitted at the
    Initial Closing — same Preferred Return and the same total fee as LP01 for the admission quarter."""
    from datetime import date

    from funds.models import Contribution, Distribution, Partner
    d1 = Distribution.objects.order_by('id').first()
    prefs = {v['code']: D(v['pref_accrued']) for v in d1.result['partners'].values()}
    assert abs(prefs['LP03'] - prefs['LP01']) <= D('0.05'), prefs

    def q4_2025(code):
        p = Partner.objects.get(code=code)
        own = sum(c.amount_usd for c in p.contributions.filter(purpose=Contribution.FEE,
                  funded_date__range=(date(2025, 10, 1), date(2025, 12, 31)), equalisation=False))
        eq = sum(c.amount_usd for c in p.contributions.filter(purpose=Contribution.FEE, equalisation=True,
                 deemed_date__range=(date(2025, 10, 1), date(2025, 12, 31))))
        return own + eq
    assert q4_2025('LP03') == q4_2025('LP01') == D('250000.00')


def test_establishment_fee_billed_once_after_initial_closing(demo):
    from datetime import date

    from funds.services import establishment_due
    assert not establishment_due(demo, date(2027, 1, 1))     # already billed on VAL-2024-001
    assert not establishment_due(demo, demo.initial_closing - timedelta(days=1))


def test_side_letter_fee_discount_applies_only_below_threshold_and_when_received(demo):
    """Executed EPFIL / UzDIF side letters: 50% Management Fee discount until aggregate Commitments
    reach USD 100m. Demo aggregate is 150m, so we raise the threshold to see it bite."""
    from datetime import date

    from funds.models import Partner
    from funds.services import fee_schedule
    lp01 = Partner.objects.get(code='LP01')
    sl = lp01.side_letters.get()

    def q1_2026(code):
        return next(r for r in fee_schedule(demo, date(2026, 3, 31))
                    if r['partner'].code == code and r['quarter'] == date(2026, 1, 1))

    assert q1_2026('LP01')['discount'] == 0 and q1_2026('LP01')['gross'] == D('250000.00')
    sl.fee_discount_until = D('200000000')
    sl.save()
    r = q1_2026('LP01')
    assert r['discount'] == D('125000.00') and r['gross'] == D('125000.00')
    assert q1_2026('LP02')['discount'] == 0               # LP02's letter has no discount
    sl.received = False
    sl.save()
    assert q1_2026('LP01')['discount'] == 0               # not applied until the signed copy is held


def test_side_letter_blocks_investment_calls_except_exempt_country(demo):
    from funds.models import Investment, Partner
    from funds.services import investment_call_check, side_letter_effects
    lp04 = Partner.objects.get(code='LP04')
    kz = Investment.objects.get(code='INV1')
    uz = Investment(fund=demo, code='UZ1', name='Tashkent demo', country='Uzbekistan', acquired=kz.acquired)
    assert investment_call_check(lp04, kz)[0]             # 150m reached
    sl = lp04.side_letters.get()
    sl.investment_calls_from = D('200000000')
    sl.save()
    ok, why = investment_call_check(lp04, kz)
    assert not ok and 'Uzbekistan' in why
    assert investment_call_check(lp04, uz)[0]
    kinds = {e.get('kind'): e for e in side_letter_effects(lp04, kz.acquired.replace(year=2026, month=12))}
    assert kinds['calls']['active'] and not kinds['fee_discount']['active']


def test_invoice_tier_uses_nav_approved_by_issue_date(demo):
    """Valor review F1: VAL-2026-004 is issued 01.10.2026, before the Q3 NAV (79,85m) is approved on
    06.11.2026, so FAA Annex B 1.2 puts it on the Q2 NAV (112,6m, approved 30.07.2026): 199 000 tier."""
    from datetime import date

    from funds.models import AdminInvoice
    from funds.services import approved_nav_on, next_admin_invoice
    inv = AdminInvoice.objects.get(number='VAL-2026-004')
    q = approved_nav_on(demo, inv.issued)
    assert q.quarter_end == date(2026, 6, 30) and inv.approved_nav == q.nav == D('112600000')
    assert 'AUM tier 100m – 500m' in inv.lines[0]['description']
    nxt = next_admin_invoice(demo, date(2026, 12, 5))
    assert nxt['nav_quarter'].quarter_end == date(2026, 9, 30) and nxt['draft'].tier.label == '50m – 100m'


def test_register_shows_commitment_and_paid_in(client, users):
    client.force_login(users['operator'])
    html = client.get(reverse('register')).content.decode()
    assert '50 000 000' in html or '50 000 000' in html


def test_kzt_investment_cost_frozen_fair_value_at_closing_rate(demo):
    """Valor review F5 / FX-01: INV3 in tenge — USD cost at the dealt rate 480, fair value at 520."""
    from funds.models import Investment
    from funds.services import investment_cost, investment_fair_value_usd
    inv = Investment.objects.get(code='INV3')
    cost = investment_cost(inv)
    assert inv.currency == 'KZT' and cost.usd == D('35000000.00') and cost.weighted_rate == D('480')
    assert investment_fair_value_usd(inv) == D('41000000.00')


def test_valuation_four_eyes_partial_and_full_write_off(demo, users):
    """Valor review F4: valuations go through maker-checker; a partial write-down lowers NAV only,
    a full write-off resolves the Investment (hurdle limb B, out of net invested cost)."""
    from datetime import date

    import pytest as _pytest

    from funds import services
    from funds.models import Event, Investment, Partner, Valuation
    op, ck = users['operator'], users['checker']
    inv3 = Investment.objects.get(code='INV3')
    fv_before = services.investment_fair_value_usd(inv3)
    v = services.propose_valuation(op, inv3, date(2026, 9, 30), Valuation.PARTIAL, D('15600000000'), D('520'),
                                   'DCF, Q3 management accounts')
    inv3.refresh_from_db()
    assert services.investment_fair_value_usd(inv3) == fv_before        # nothing changes before approval
    with _pytest.raises(services.SegregationOfDuties):
        services.approve_valuation(op, v)
    with _pytest.raises(ValueError):                                     # one open valuation per investment
        services.propose_valuation(op, inv3, date(2026, 9, 30), Valuation.REVALUATION, D('1'), D('520'), 'x')
    services.approve_valuation(ck, v)
    inv3.refresh_from_db()
    assert services.investment_fair_value_usd(inv3) == D('30000000.00') and inv3.status == Investment.UNREALISED
    lp01 = Partner.objects.get(code='LP01')
    nic_before = services._net_invested_cost(lp01, date(2026, 12, 31))
    inv1 = Investment.objects.get(code='INV4')
    full = services.propose_valuation(op, inv1, date(2026, 12, 31), Valuation.FULL, D('999'), D('1'), 'Insolvency')
    assert full.fair_value_local == 0
    services.approve_valuation(ck, full)
    inv1.refresh_from_db()
    assert inv1.status == Investment.WRITTEN_OFF and inv1.resolved_on == date(2026, 12, 31)
    assert services._net_invested_cost(lp01, date(2026, 12, 31)) < nic_before
    assert Event.objects.filter(action='valuation.approved').count() == 2


def test_valuation_validation_and_rejection(demo, users):
    from datetime import date

    import pytest as _pytest

    from funds import services
    from funds.models import Investment, Valuation
    op, ck = users['operator'], users['checker']
    inv = Investment.objects.get(code='INV3')
    with _pytest.raises(ValueError):          # a write-down must be below the current value
        services.propose_valuation(op, inv, date(2026, 9, 30), Valuation.PARTIAL, inv.fair_value_local * 2,
                                   D('520'), 'x')
    with _pytest.raises(ValueError):          # basis is required
        services.propose_valuation(op, inv, date(2026, 9, 30), Valuation.REVALUATION, D('1'), D('520'), ' ')
    v = services.propose_valuation(op, inv, date(2026, 9, 30), Valuation.REVALUATION, D('1'), D('520'), 'x')
    services.reject_valuation(ck, v, 'Wrong multiple')
    v.refresh_from_db()
    inv.refresh_from_db()
    assert v.state == Valuation.REJECTED and inv.fair_value_local != D('1')


def test_valuation_screens(client, users):
    from funds.models import Investment, Valuation
    client.force_login(users['operator'])
    inv = Investment.objects.get(code='INV3')
    r = client.post(reverse('investments'), {'investment': inv.pk, 'as_of': '2026-09-30', 'kind': 'revaluation',
                                             'fair_value': '22 000 000 000', 'rate': '', 'basis': 'EV/EBITDA'})
    assert r.status_code == 302
    v = Valuation.objects.get(state=Valuation.DRAFT)
    assert v.fair_value_local == D('22000000000') and v.closing_rate == inv.closing_rate
    html = client.get(reverse('investments')).content.decode()
    assert 'valuation_decide' not in html and f'/valuations/{v.pk}/decide/' not in html   # maker sees no buttons
    client.force_login(users['checker'])
    assert f'/valuations/{v.pk}/decide/' in client.get(reverse('investments')).content.decode()
    client.post(reverse('valuation_decide', args=[v.pk]), {'action': 'approve'})
    inv.refresh_from_db()
    assert inv.fair_value_local == D('22000000000')


def test_capital_statement_reconciles_and_matches_capital_accounts(demo):
    """FAA Annex D 2.4: opening + contributions − distributions + P&L − carry = closing; the closing
    balance equals the Capital accounts page at the quarter end; past dates use past valuations."""
    from datetime import date

    from funds.models import Partner
    from funds.services import capital_accounts, capital_statement
    lp01 = Partner.objects.get(code='LP01')
    d = capital_statement(lp01, date(2026, 7, 1), date(2026, 9, 30))
    total = (D(d['opening']) + D(d['contributions']) - D(d['distributions']) + D(d['pnl_before_carry'])
             - D(d['carry_impact']))
    assert total == D(d['closing'])
    ca = {a.partner.code: a for a in capital_accounts(demo, date(2026, 9, 30))}
    assert D(d['closing']) == ca['LP01'].nav and D(d['unfunded']) == ca['LP01'].unfunded
    assert D(d['distributions']) == D('23266666.67')         # Distribution #1 (30.09.2026)
    assert D(d['opening']) > D(d['closing'])                 # INV1 at 60m on 30.06 before the exit


def test_statements_prepare_then_gp_approves_and_freezes(demo, users):
    import hashlib
    from datetime import date

    import pytest as _pytest

    from funds import services
    from funds.models import Event, InvestorStatement
    op, gp = users['operator'], users['gp']
    end = date(2026, 9, 30)
    drafts = services.prepare_statements(op, demo, end)
    assert sorted(s.partner.code for s in drafts) == ['LP01', 'LP02', 'LP03']   # LP04 awaits its condition
    with _pytest.raises(services.SegregationOfDuties):
        services.approve_statements(op, demo, end)
    services.approve_statements(gp, demo, end)
    st = InvestorStatement.objects.get(partner__code='LP01', period_end=end)
    assert st.state == InvestorStatement.APPROVED and bytes(st.pdf_ru).startswith(b'%PDF')
    assert hashlib.sha256(bytes(st.pdf_en)).hexdigest() == st.sha256_en
    with _pytest.raises(services.StatementsLocked):
        services.prepare_statements(op, demo, end)
    assert Event.objects.filter(action='statements.approved').exists()


def test_statements_screens_and_pdf_download(client, users):
    from funds.models import InvestorStatement
    client.force_login(users['operator'])
    url = reverse('statements')
    assert client.get(url).status_code == 200
    client.post(url, {'q': '2026-09-30', 'action': 'prepare'})
    st = InvestorStatement.objects.get(partner__code='LP02', period_end='2026-09-30')
    r = client.get(reverse('statement_pdf', args=[st.pk, 'ru']))
    assert r.status_code == 200 and r['Content-Type'] == 'application/pdf' and r.content.startswith(b'%PDF')
    assert client.post(url, {'q': '2026-09-30', 'action': 'approve'}).status_code == 403   # not the GP
    client.force_login(users['gp'])
    client.post(url, {'q': '2026-09-30', 'action': 'approve'})
    st.refresh_from_db()
    assert st.state == InvestorStatement.APPROVED


def test_seed_ships_approved_q2_statements(monkeypatch):
    from funds.models import InvestorStatement
    monkeypatch.setenv('DEMO_PASSWORD', 'test-password-123')
    call_command('seed_demo', verbosity=0)
    q2 = InvestorStatement.objects.filter(period_end='2026-06-30')
    assert q2.count() == 3 and all(st.state == InvestorStatement.APPROVED for st in q2)
    assert not InvestorStatement.objects.filter(period_end='2026-09-30').exists()
