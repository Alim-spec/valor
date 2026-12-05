"""Engine behaviour beyond the golden cases."""

from datetime import date

import pytest

from engine.config import VCPEF_TERMS as T, FundTerms
from engine.fees import quarterly_instalment
from engine.irr import preferred_return_outstanding, xirr
from engine.money import D, allocate, fmt
from engine.waterfall import REALISED, LPState, apportion_receipts, distribute


def test_float_rejected():
    with pytest.raises(TypeError):
        D(0.1)


def test_allocate_sums_exactly():
    out = allocate(D('100.00'), {'a': D(1), 'b': D(1), 'c': D(1)})
    assert sum(out.values()) == D('100.00')
    assert sorted(out.values()) == [D('33.33'), D('33.33'), D('33.34')]


def test_fmt_space_grouped_comma_decimal():
    assert fmt(D('1234567.891')) == '1 234 567,89'
    assert fmt(D('-5')) == '-5,00'


def test_pref_one_year_8pct():
    x = preferred_return_outstanding([(date(2026, 1, 1), D(100))], [], D(100), date(2027, 1, 1))
    assert x.quantize(D('0.01')) == D('8.00')


def test_pref_reduced_by_earlier_distribution():
    x = preferred_return_outstanding(
        [(date(2026, 1, 1), D(100))], [(date(2026, 1, 1), D(50))], D(50), date(2027, 1, 1))
    assert x.quantize(D('0.01')) == D('4.00')


def test_xirr_simple():
    assert xirr([(date(2026, 1, 1), D(-100)), (date(2027, 1, 1), D(110))]) == D('0.100000')


def test_receipts_apportioned_by_funding():
    out = apportion_receipts(D('300.00'), {'A': D(200), 'B': D(100)})
    assert out == {'A': D('200.00'), 'B': D('100.00')}


def test_partial_catch_up_rate():
    terms = FundTerms(catch_up_rate=D('0.8'))
    r = distribute(terms, LPState(funding={'D1': D(100)}), D('150'), investment_id='D1',
                   statuses={'D1': REALISED}, pref_accrued=D(8))
    # 80% catch-up: flow X with 0.8X = 0.2(8+X) -> X = 2.6667
    assert r.tier(3).total == D('2.67') and r.tier(3).to_cir == D('2.13')   # 20% of 8 + 2,67
    assert r.to_cir == D('10.00') and r.to_lp == D('140.00')


def test_whole_fund_waterfall_returns_all_capital_first():
    terms = FundTerms(waterfall_type='whole_fund')
    st = LPState(funding={'D1': D(40), 'D2': D(60)}, expenses=D(10))
    r = distribute(terms, st, D('130'), investment_id='D2', statuses={}, pref_accrued=D(12))
    assert r.hurdle == D('110')


def test_terms_round_trip():
    assert FundTerms.from_dict(T.as_dict()) == T
    with pytest.raises(ValueError):
        FundTerms.from_dict({'nonsense': 1})


def test_stub_quarter_and_suspension():
    full = quarterly_instalment(T, D('10000000'), date(2026, 4, 1), date(2026, 6, 30))
    stub = quarterly_instalment(T, D('10000000'), date(2026, 4, 1), date(2026, 6, 30), from_date=date(2026, 5, 16))
    susp = quarterly_instalment(T, D('10000000'), date(2026, 4, 1), date(2026, 6, 30),
                                suspensions=[(date(2026, 4, 1), date(2026, 6, 30))])
    assert full == D('50000.00')
    assert stub == D('25205.48')    # 46 days x 200 000 / 365 (LPA cl. 9.3(c)(iii))
    assert susp == D('0.00')


def test_determinism():
    args = dict(investment_id='D1', statuses={'D1': REALISED}, pref_accrued=D(8))
    a = distribute(T, LPState(funding={'D1': D(100)}), D('150'), **args)
    b = distribute(T, LPState(funding={'D1': D(100)}), D('150'), **args)
    assert a == b


def test_live_acceptance_page_cases_all_pass():
    from funds.golden import run_all
    failed = [r for r in run_all() if not r['passed']]
    assert not failed, failed


def _xirr_reference(flows):
    """The original exhaustive search: 200 bisection steps at full 34-digit precision."""
    from engine.irr import npv
    lo, hi = D('-0.99'), D('10')
    f_lo = npv(lo, flows)
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid, flows)
        if (f_mid > 0) == (f_lo > 0):
            lo, f_lo = mid, f_mid
        else:
            hi = mid
    return ((lo + hi) / 2).quantize(D('0.000001'))


@pytest.mark.parametrize('flows', [
    [(date(2025, 10, 15), D('-1000000')), (date(2026, 1, 15), D('-250000')), (date(2026, 9, 30), D('400000')),
     (date(2026, 11, 7), D('1100000'))],
    [(date(2025, 1, 1), D('-100')), (date(2025, 6, 30), D('-37.5')), (date(2027, 3, 31), D('90')),
     (date(2028, 12, 31), D('120.33'))],
    [(date(2026, 1, 1), D('-500000')), (date(2026, 12, 31), D('350000'))],     # a loss: negative IRR
])
def test_fast_xirr_matches_exhaustive_search(flows):
    assert xirr(flows) == _xirr_reference(flows)


def test_xirr_nets_same_day_flows():
    a = [(date(2026, 1, 1), D(-60)), (date(2026, 1, 1), D(-40)), (date(2027, 1, 1), D(110))]
    assert xirr(a) == xirr([(date(2026, 1, 1), D(-100)), (date(2027, 1, 1), D(110))]) == D('0.100000')


# ---------- LPA review 03.12.2026 ----------

def test_pref_compounds_at_each_calendar_year_end():
    """LPA cl. 8.1(b)(ii): simple within the calendar year, capitalised at 31 December."""
    from engine.irr import CALENDAR_YEAR, growth
    g = growth(D('0.08'), date(2026, 7, 1), date(2027, 7, 1), 365, CALENDAR_YEAR)
    assert g == (1 + D('0.08') * 184 / 365) * (1 + D('0.08') * 181 / 365)
    # a whole calendar year grows by exactly 8%
    assert growth(D('0.08'), date(2027, 1, 1), date(2028, 1, 1), 365, CALENDAR_YEAR) == D('1.08')


def test_equalisation_interest_compounds_annually_and_gp_can_waive():
    """LPA cl. 5.2(b)(ii): 8% p.a. compounded annually; the GP may waive or raise the rate."""
    from engine.config import VCPEF_TERMS as T
    from engine.equalisation import Drawdown, equalise
    kw = dict(commitments={'A': D('10000000')}, drawdowns=[Drawdown(date(2026, 1, 15), {'A': D('2000000')})],
              new_lp='B', new_commitment=D('10000000'), admission_date=date(2028, 1, 15),
              initial_closing=date(2026, 1, 15))
    st = equalise(T, **kw)
    # 730 days = 2 x 365: 1 000 000 x (1,08^2 - 1) = 166 400, not 160 000 simple
    assert st.interest == {'A': D('166400.00')}
    assert equalise(T, interest_rate=D(0), **kw).interest == {'A': D('0.00')}
    assert equalise(T, interest_rate=D('0.10'), **kw).interest == {'A': D('210000.00')}


def test_fee_quarter_containing_5th_anniversary_is_split_by_day():
    """LPA cl. 9.3(a): Commitment basis up to the anniversary, net invested cost from it."""
    from engine.config import VCPEF_TERMS as T
    from engine.fees import quarter_fee
    fee, basis = quarter_fee(T, date(2031, 1, 1), date(2031, 3, 31), date(2026, 2, 15),
                             D('10000000'), D('6000000'))
    # split quarter accrues daily (cl. 9.3(c)(iii)): 45 days at 200 000 p.a. + 45 days at 120 000 p.a., /365
    assert fee == D('24657.53') + D('14794.52')
    assert basis.kind == 'switch' and basis.switch_date == date(2031, 2, 15)
    fee, basis = quarter_fee(T, date(2031, 4, 1), date(2031, 6, 30), date(2026, 2, 15),
                             D('10000000'), D('6000000'))
    assert fee == D('30000.00') and basis.kind == 'net_invested_cost'


# ---------- FAA review 03.12.2026 ----------

def test_kz_holidays_follow_labour_code_transfers():
    from engine.sla import kz_holidays
    h26, h27 = kz_holidays(2026), kz_holidays(2027)
    assert {date(2026, 3, 9), date(2026, 3, 24), date(2026, 3, 25), date(2026, 5, 11), date(2026, 8, 31),
            date(2026, 10, 26), date(2026, 5, 27)} <= h26
    assert {date(2027, 1, 4), date(2027, 5, 3), date(2027, 5, 10), date(2027, 3, 24)} <= h27
    # religious holidays are not moved: Kurban Ait 2027 falls on a Sunday
    assert date(2027, 5, 17) not in h27


def test_admin_fee_accrues_daily_for_a_short_first_period():
    """Annex B 1.2: daily accrual; the first period from the Effective Date (24.08.2026) is a stub."""
    from engine.admin_fees import FAA_SCHEDULE, quarterly_invoice
    inv = quarterly_invoice(FAA_SCHEDULE, approved_nav=D('60000000'), period_start=date(2026, 8, 24),
                            period_end=date(2026, 9, 30))
    assert inv.lines[0].amount == D('15512.33')            # 149 000 x 38 / 365
    full = quarterly_invoice(FAA_SCHEDULE, approved_nav=D('60000000'), period_start=date(2026, 10, 1),
                             period_end=date(2026, 12, 31))
    assert full.lines[0].amount == D('37250.00')


def test_admin_fee_cpi_indexation_compounds_and_caps():
    from engine.admin_fees import FAA_SCHEDULE, quarterly_invoice
    inv = quarterly_invoice(FAA_SCHEDULE, approved_nav=D('60000000'), cpi_changes=[D('0.03'), D('0.07')])
    assert inv.tier.annual == D('161143.50')               # 149 000 x 1,03 = 153 470; then x 1,05 (7% capped)
    assert inv.lines[0].amount == D('40285.88')            # quarter in advance
