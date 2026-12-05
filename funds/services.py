"""Application services: read the database, call the deterministic engine, write results.

The engine never touches the database; these functions are the only bridge (ARC-01).
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from engine import ENGINE_VERSION
from engine.admin_fees import FAA_SCHEDULE, days_overdue, late_interest, quarterly_invoice
from engine.sla import BusinessCalendar, kz_calendar_holidays
from engine.equalisation import Drawdown, equalise
from engine.fees import (add_years, admission_quarter_fee, apply_offset, fee_basis, quarter_bounds, quarter_fee,
                         quarters_between)
from engine.fx import AcquisitionCost, translate, translate_investment, usd_acquisition_cost
from engine.irr import preferred_return_outstanding, xirr
from engine.money import ZERO, D, allocate, rnd
from engine.waterfall import (
    REALISED, RESOLVED, UNREALISED, WRITTEN_OFF, LPState, clawback_exposure, distribute, roc_hurdle,
)

from .models import (
    AdminFeeIndexation, AdminInvoice, CalendarOverride, Commitment, Contribution, Distribution, Event, Fund,
    InvestorStatement, Investment, LedgerEntry, Partner, Valuation,
)

WATERFALL_KINDS = (Partner.LP, Partner.SPONSOR, Partner.FEEDER)
ENGINE_STATUS = {
    Investment.UNREALISED: UNREALISED, Investment.PARTIAL: UNREALISED,
    Investment.REALISED: REALISED, Investment.WRITTEN_OFF: WRITTEN_OFF,
}


class SegregationOfDuties(PermissionError):
    pass


class FeesSenior(PermissionError):
    """FAA cl. 9.9: Valor's fees rank senior to any distribution and carried interest."""


def log(actor, action, obj, *, fund=None, before=None, after=None, reason=''):
    Event.objects.create(
        fund=fund, actor=actor, action=action, object_type=type(obj).__name__, object_id=str(obj.pk),
        before=before, after=after, reason=reason,
    )


def terms_of(fund: Fund):
    v = fund.current_terms_version
    return fund.terms, (v.version if v else 0)


def waterfall_partners(fund):
    return list(fund.partners.filter(kind__in=WATERFALL_KINDS))


# ---------- Commitments, contributions, investments ----------

def commitments(fund, as_of: date | None = None) -> dict:
    out = defaultdict(lambda: ZERO)
    for p in fund.partners.prefetch_related('commitments'):
        for c in p.commitments.all():
            if c.is_effective(as_of):          # admitted, and any condition precedent satisfied
                out[p.pk] += c.amount
    return dict(out)


def contributions(fund, as_of: date | None = None):
    qs = Contribution.objects.filter(partner__fund=fund, funded_date__isnull=False).select_related('partner')
    if as_of:
        qs = qs.filter(funded_date__lte=as_of)
    return list(qs)


def investment_cost(inv: Investment) -> AcquisitionCost:
    """USD Acquisition Cost frozen at the dealt rates of the funding contributions (FX-01)."""
    tranches = [(c.amount_local, c.fx_rate) for c in inv.contributions.filter(funded_date__isnull=False)]
    if not tranches:
        return AcquisitionCost(ZERO, ZERO, ZERO)
    return usd_acquisition_cost(tranches)


def investment_fair_value_usd(inv: Investment) -> Decimal:
    if inv.status in (Investment.REALISED, Investment.WRITTEN_OFF):
        return ZERO
    return translate_investment(investment_cost(inv), inv.fair_value_local, inv.closing_rate).fair_value_usd


def fair_value_usd_on(inv: Investment, on: date) -> Decimal:
    """Fair value at a past date: the latest approved Valuation on or before it, translated at its
    closing rate. Before any valuation the Investment is carried at cost; an Investment with no
    valuation history at all is carried at its current fair value."""
    if inv.acquired > on or (inv.resolved_on and inv.resolved_on <= on):
        return ZERO
    vals = inv.valuations.filter(state='approved')
    v = vals.filter(as_of__lte=on).order_by('-as_of', '-id').first()
    if v is not None:
        return translate(D(v.fair_value_local), D(v.closing_rate))
    if vals.exists():
        tranches = [(c.amount_local, c.fx_rate) for c in inv.contributions.filter(funded_date__lte=on)]
        return usd_acquisition_cost(tranches).usd if tranches else ZERO
    return investment_fair_value_usd(inv)


def funding_by_partner(inv: Investment, as_of: date | None = None) -> dict:
    out = defaultdict(lambda: ZERO)
    qs = inv.contributions.filter(funded_date__isnull=False)
    if as_of:
        qs = qs.filter(funded_date__lte=as_of)
    for c in qs:
        out[c.partner_id] += c.amount_usd
    return dict(out)


# ---------- Waterfall ----------

def lp_state(partner: Partner, *, exclude: Distribution | None = None, as_of: date | None = None) -> LPState:
    """Rebuild the cumulative waterfall position from approved distributions (replay), optionally
    as at a past date (contributions funded and distributions made on or before it)."""
    funding = defaultdict(lambda: ZERO)
    expenses = ZERO
    contribs = partner.contributions.filter(funded_date__isnull=False)
    if as_of:
        contribs = contribs.filter(funded_date__lte=as_of)
    for c in contribs:
        if c.purpose == Contribution.INVESTMENT and c.investment_id:
            funding[c.investment_id] += c.amount_usd
        else:
            expenses += c.amount_usd
    st = LPState(funding=dict(funding), expenses=expenses)
    qs = Distribution.objects.filter(fund=partner.fund, state=Distribution.APPROVED).order_by('date', 'id')
    if as_of:
        qs = qs.filter(date__lte=as_of)
    if exclude and exclude.pk:
        qs = qs.exclude(pk=exclude.pk)
    for dist in qs:
        r = dist.result['partners'].get(str(partner.pk))
        if not r:
            continue
        st = LPState(
            funding=st.funding, expenses=st.expenses,
            roc_paid=st.roc_paid + D(r['tiers'][0]['lp']),
            pref_paid=st.pref_paid + D(r['tiers'][1]['lp']),
            catch_up_flow=st.catch_up_flow + D(r['tiers'][2]['lp']) + D(r['tiers'][2]['cir']),
            catch_up_cir=st.catch_up_cir + D(r['tiers'][2]['cir']),
            lp_total=st.lp_total + D(r['to_lp']),
            cir_total=st.cir_total + D(r['to_cir']),
        )
    return st


def admission_date(partner: Partner) -> date | None:
    """Date the partner's first commitment became effective (admission, or CP satisfied if later)."""
    dates = []
    for c in partner.commitments.all():
        if not c.is_effective():
            continue
        dates.append(max(c.date, c.cp_satisfied_on) if c.condition_precedent.strip() else c.date)
    return min(dates) if dates else None


# ---------- Investor card: payment controls ----------

def payment_holds(partner: Partner) -> list[str]:
    """Reasons an LP's distribution must be held, not paid (Subscription Agreement cl. 7, 15.9-15.14):
    KYC not approved by the GP, sanctions hit, no call-back verified bank account."""
    reasons = []
    if partner.kyc_status != Partner.KYC_APPROVED:
        reasons.append('KYC not approved by the GP')
    if partner.sanctions_result == Partner.SANCTIONS_HIT:
        reasons.append('Sanctions screening hit')
    if not partner.bank_accounts.filter(active=True, verified_on__isnull=False).exists():
        reasons.append('No verified bank account')
    return reasons


# ---------- Side letters (terms the engine applies) ----------

def side_letters_in_force(partner: Partner):
    """Only side letters whose signed copy the administrator holds change calculations."""
    return [sl for sl in partner.side_letters.all() if sl.received]


def aggregate_commitments(fund: Fund, as_of: date | None = None) -> Decimal:
    """Aggregate effective LP Commitments — the side-letter thresholds test this figure."""
    lps = {p.pk for p in fund.partners.all() if p.kind in WATERFALL_KINDS}
    return sum((v for pk, v in commitments(fund, as_of).items() if pk in lps), ZERO)


def side_letter_fee_discount(partner: Partner, total_commitments: Decimal) -> Decimal:
    """Management Fee discount while aggregate Commitments are below the side-letter threshold
    (e.g. 50% until USD 100m). The highest applicable discount wins."""
    best = ZERO
    for sl in side_letters_in_force(partner):
        if sl.fee_discount and (sl.fee_discount_until is None or total_commitments < sl.fee_discount_until):
            best = max(best, D(sl.fee_discount))
    return best


def investment_call_check(partner: Partner, investment=None, as_of: date | None = None) -> tuple[bool, str]:
    """May the GP issue this LP a Drawdown Notice for an Investment? Side letters may forbid it until
    aggregate Commitments reach a threshold, except for investees in an exempt country."""
    total = aggregate_commitments(partner.fund, as_of)
    for sl in side_letters_in_force(partner):
        if sl.investment_calls_from and total < sl.investment_calls_from:
            exempt = sl.investment_calls_exempt
            if investment is not None and exempt and investment.country.lower() == exempt.lower():
                continue
            why = f'below {sl.investment_calls_from:,.0f}'.replace(',', ' ')
            return False, why + (f' (except {exempt})' if exempt else '')
    return True, ''


def side_letter_effects(partner: Partner, as_of: date) -> list[dict]:
    """What each side letter does to this LP today, for the investor card."""
    total = aggregate_commitments(partner.fund, as_of)
    out = []
    for sl in partner.side_letters.all():
        if not sl.received:
            if sl.fee_discount or sl.investment_calls_from or sl.excuse_right or sl.mfn:
                out.append({'level': 'bad', 'text': 'Signed copy not received: terms are not applied'})
            continue
        if sl.fee_discount:
            active = sl.fee_discount_until is None or total < sl.fee_discount_until
            out.append({'level': 'warn' if active else 'ok', 'kind': 'fee_discount', 'active': active,
                        'pct': sl.fee_discount * 100, 'threshold': sl.fee_discount_until, 'total': total})
        if sl.investment_calls_from:
            blocked = total < sl.investment_calls_from
            out.append({'level': 'warn' if blocked else 'ok', 'kind': 'calls', 'active': blocked,
                        'threshold': sl.investment_calls_from, 'total': total,
                        'exempt': sl.investment_calls_exempt})
        if sl.excuse_right:
            out.append({'level': 'ok', 'kind': 'excuse'})
        if sl.mfn:
            out.append({'level': 'ok', 'kind': 'mfn'})
    return out


def tax_warnings(partner: Partner, on: date) -> list[str]:
    """Missing or expired tax forms expose the LP to withholding allocated to it (cl. 15.4)."""
    out = []
    if not partner.crs_self_cert_signed:
        out.append('CRS self-certification missing')
    if not partner.irs_form:
        out.append('IRS form (W-8/W-9) missing')
    elif partner.irs_form_expires and partner.irs_form_expires < on:
        out.append(f'{partner.irs_form} expired {partner.irs_form_expires:%d.%m.%Y}')
    if 'Financial Institution' in partner.crs_classification and not partner.giin:
        out.append('GIIN missing for a Financial Institution')
    return out


def kyc_checklist(partner: Partner) -> list[dict]:
    from .models import KycDocument
    have = {d.doc_type: d for d in partner.kyc_documents.all()}
    labels = dict(KycDocument.TYPES)
    return [{'type': t, 'label': labels[t], 'doc': have.get(t)}
            for t in KycDocument.REQUIRED.get(partner.category, [])]


def lp_distributions_paid(partner: Partner, before: date | None = None, *, pref_tiers: bool = False):
    """Approved distributions to the LP. pref_tiers=True keeps only tiers (i), (ii) and (iv),
    the receipts that count towards the Preferred Return (LPA cl. 8.1(a)(ii))."""
    out = []
    for dist in Distribution.objects.filter(fund=partner.fund, state=Distribution.APPROVED).order_by('date', 'id'):
        r = dist.result['partners'].get(str(partner.pk))
        if r and (before is None or dist.date <= before):
            if pref_tiers:
                amount = sum((D(r['tiers'][i]['lp']) for i in (0, 1, 3)), ZERO)
            else:
                amount = D(r['to_lp'])
            out.append((dist.date, amount))
    return out


def pref_accrued(partner: Partner, state: LPState, as_of: date, *, investment_id=None,
                 statuses: dict | None = None, extra_distributions=(), terms=None) -> Decimal:
    """Total Preferred Return accrued to as_of (PR-01, LPA cl. 8.1).

    The 8% IRR runs only on the Contributions "in respect of the amounts specified in clause
    8.2(b)(i)" — the return-of-capital hurdle of the distribution being made: (A) the Investment
    distributed, (B) Investments fully realised or fully written off, (C) expenses incl. the fee.
    investment_id=None gives the whole-fund view (every contribution), used for the clawback test.
    Recallable contributions are excluded; equalisation entries count from their deemed dates, so
    an Additional LP accrues as if admitted at the Initial Closing. Interest is capitalised at each
    31 December (cl. 8.1(b)(ii)). extra_distributions: hypothetical earlier tier (i)/(ii)/(iv)
    receipts (hypothetical liquidation in capital accounts)."""
    terms = terms or partner.fund.terms
    statuses = statuses or {}
    flows = []
    admitted = admission_date(partner)
    additional = admitted is not None and admitted > partner.fund.initial_closing
    adm_q = quarter_bounds(admitted) if additional else None
    for c in partner.contributions.filter(funded_date__isnull=False, funded_date__lte=as_of, recallable=False):
        if (investment_id is not None and c.purpose == Contribution.INVESTMENT and c.investment_id
                and c.investment_id != investment_id and statuses.get(c.investment_id) not in RESOLVED):
            continue    # capital in another unresolved Investment: not in this hurdle
        on = c.effective_date
        if (additional and c.purpose == Contribution.FEE and not c.equalisation
                and adm_q[0] <= c.funded_date <= adm_q[1]):
            # cl. 8.1(a) proviso: deemed contributed as if admitted at the Initial Closing, so its
            # own instalment for the admission quarter counts from that quarter's payment date
            on = max(adm_q[0], partner.fund.initial_closing)
        flows.append((on, c.amount_usd))
    in_hurdle = sum((a for _, a in flows), ZERO)
    if investment_id is not None:
        in_hurdle = roc_hurdle(terms, state, investment_id, statuses)[0]
    distributions = lp_distributions_paid(partner, as_of, pref_tiers=True) + list(extra_distributions)
    outstanding = preferred_return_outstanding(
        flows, distributions, max(in_hurdle - state.roc_paid, ZERO), as_of,
        terms.hurdle_rate, terms.day_count, terms.hurdle_compounding,
    )
    return rnd(outstanding + state.pref_paid)


def fund_statuses_on(fund, on: date) -> dict:
    """Engine statuses as they stood on a date: resolved only once resolved_on has passed."""
    return {i.pk: ENGINE_STATUS[i.status] if i.resolved_on and i.resolved_on <= on else UNREALISED
            for i in fund.investments.all()}


def fund_statuses(fund, override: dict | None = None) -> dict:
    st = {i.pk: ENGINE_STATUS[i.status] for i in fund.investments.all()}
    st.update(override or {})
    return st


def compute_distribution(fund: Fund, investment: Investment, on: date, gross: Decimal, status_after: str,
                         *, exclude: Distribution | None = None) -> dict:
    """Apportion an Investment's receipts by funding, then run each LP's slice (WF-01..02)."""
    terms, version = terms_of(fund)
    funding = funding_by_partner(investment)
    lps = {p.pk: p for p in waterfall_partners(fund) if funding.get(p.pk)}
    slices = allocate(D(gross), {pk: funding[pk] for pk in lps})
    statuses = fund_statuses(fund, {investment.pk: ENGINE_STATUS[status_after]})
    rows = {}
    totals = defaultdict(lambda: ZERO)
    for pk, p in lps.items():
        st = lp_state(p, exclude=exclude)
        pref = pref_accrued(p, st, on, investment_id=investment.pk, statuses=statuses, terms=terms)
        r = distribute(terms, st, slices[pk], investment_id=investment.pk, statuses=statuses, pref_accrued=pref)
        exposure = clawback_exposure(terms, r.state, pref_accrued(p, r.state, on, terms=terms))
        rows[str(pk)] = {
            'code': p.code, 'name': p.name, 'slice': str(slices[pk]), 'funding': str(funding[pk]),
            'hurdle': str(r.hurdle), 'hurdle_parts': {k: str(v) for k, v in r.hurdle_parts.items()},
            'roc_paid_before': str(st.roc_paid), 'pref_accrued': str(pref),
            'tiers': [{'tier': t.tier, 'name': t.name, 'clause': t.clause,
                       'lp': str(t.to_lp), 'cir': str(t.to_cir)} for t in r.tiers],
            'to_lp': str(r.to_lp), 'to_cir': str(r.to_cir), 'to_gp': str(r.to_gp),
            'to_vehicle': str(r.to_vehicle), 'clawback_exposure': str(exposure),
            'holds': payment_holds(p), 'tax_warnings': tax_warnings(p, on),
        }
        totals['lp'] += r.to_lp
        totals['cir'] += r.to_cir
        totals['gp'] += r.to_gp
        totals['vehicle'] += r.to_vehicle
        totals['exposure'] += exposure
        for t in r.tiers:
            totals[f't{t.tier}_lp'] += t.to_lp
            totals[f't{t.tier}_cir'] += t.to_cir
    return {
        'partners': rows,
        'totals': {k: str(v) for k, v in totals.items()},
        'terms_version': version, 'engine_version': ENGINE_VERSION,
        'statuses': {str(k): v for k, v in statuses.items()},
    }


@transaction.atomic
def propose_distribution(user, fund, investment, on, gross, status_after, cost_disposed=ZERO) -> Distribution:
    terms, version = terms_of(fund)
    result = compute_distribution(fund, investment, on, gross, status_after)
    if status_after != Investment.PARTIAL:
        cost_disposed = ZERO        # full realisation / write-off drops the whole cost via resolved_on
    dist = Distribution.objects.create(
        fund=fund, investment=investment, date=on, gross_amount=D(gross), investment_status_after=status_after,
        cost_disposed=D(cost_disposed or 0),
        result=result, terms_version=version, engine_version=ENGINE_VERSION, created_by=user,
    )
    log(user, 'distribution.proposed', dist, fund=fund, after={'gross': str(gross), 'investment': investment.code},
        reason='Maker proposal; awaiting four-eyes approval')
    return dist


@transaction.atomic
def approve_distribution(user, dist: Distribution, override_reason: str = '') -> Distribution:
    """Four-eyes (NFR-04): the approver cannot be the maker. Recomputes before posting so the
    approved figures are exactly what the engine gives on approval-time data.
    FAA cl. 9.9: while a Valor invoice is past due, approval needs a written override reason."""
    dist = Distribution.objects.select_for_update().get(pk=dist.pk)
    if dist.state != Distribution.DRAFT:
        raise ValueError('Only a draft distribution can be approved')
    if dist.created_by_id == user.pk:
        raise SegregationOfDuties('The maker of a distribution cannot approve it')
    overdue = overdue_admin_invoices(dist.fund, timezone.localdate())
    if overdue and not override_reason.strip():
        raise FeesSenior('Valor fees rank senior to distributions (FAA cl. 9.9): past-due invoice(s) '
                         + ', '.join(i.number for i in overdue) + '. Record a reason to approve anyway.')
    if overdue:
        log(user, 'distribution.fees_senior_override', dist, fund=dist.fund,
            after={'invoices': [i.number for i in overdue]}, reason=override_reason.strip())
    fresh = compute_distribution(dist.fund, dist.investment, dist.date, dist.gross_amount,
                                 dist.investment_status_after, exclude=dist)
    if fresh['totals'] != dist.result['totals']:
        raise ValueError('Inputs changed since the proposal; reject and propose again')
    dist.result = fresh             # same figures; payment holds as at approval
    dist.state = Distribution.APPROVED
    dist.approved_by = user
    dist.approved_at = timezone.now()
    dist.save()
    inv = dist.investment
    before = inv.status
    inv.status = dist.investment_status_after
    if inv.status in (Investment.REALISED, Investment.WRITTEN_OFF) and not inv.resolved_on:
        inv.resolved_on = dist.date
    inv.save(update_fields=['status', 'resolved_on'])
    journal = f'DIST-{dist.pk}'
    fund = dist.fund
    LedgerEntry.objects.create(fund=fund, journal=journal, date=dist.date, account='Cash — proceeds receivable',
                               debit=dist.gross_amount, memo=f'Proceeds {inv.code}', actor=user)
    for pk, row in dist.result['partners'].items():
        partner = Partner.objects.get(pk=pk)
        held = row.get('holds')
        LedgerEntry.objects.create(fund=fund, partner=partner, journal=journal, date=dist.date,
                                   account='Distributions held — LP' if held else 'Distributions payable — LP',
                                   credit=D(row['to_lp']),
                                   memo=f'{inv.code} tiers 1-4 LP share' + (f'; held: {"; ".join(held)}' if held else ''),
                                   actor=user)
    totals = dist.result['totals']
    if D(totals.get('gp', '0')):
        LedgerEntry.objects.create(fund=fund, journal=journal, date=dist.date, account='Carried interest payable — GP',
                                   credit=D(totals['gp']), memo='Carry 60%', actor=user)
    if D(totals.get('vehicle', '0')):
        LedgerEntry.objects.create(fund=fund, journal=journal, date=dist.date,
                                   account='Carried interest payable — Carry Vehicle',
                                   credit=D(totals['vehicle']), memo='Carry 40%', actor=user)
    log(user, 'distribution.approved', dist, fund=fund, before={'state': 'draft'}, after={'state': 'approved'},
        reason='Four-eyes approval; ledger posted')
    if before != inv.status:
        log(user, 'investment.status', inv, fund=fund, before={'status': before}, after={'status': inv.status},
            reason=f'Distribution {dist.pk}')
    return dist


@transaction.atomic
def reject_distribution(user, dist: Distribution, reason: str):
    dist.state = Distribution.REJECTED
    dist.save(update_fields=['state'])
    log(user, 'distribution.rejected', dist, fund=dist.fund, after={'state': 'rejected'}, reason=reason)


# ---------- Valuations (four-eyes) ----------

def propose_valuation(user, inv: Investment, as_of: date, kind: str, fair_value_local, closing_rate,
                      basis: str) -> Valuation:
    """Maker step. Nothing changes in NAV until another user approves (NFR-04)."""
    fv, rate = D(fair_value_local), D(closing_rate)
    if inv.status in (Investment.REALISED, Investment.WRITTEN_OFF):
        raise ValueError('The investment is already realised or written off')
    if inv.valuations.filter(state=Valuation.DRAFT).exists():
        raise ValueError('A valuation of this investment is already awaiting approval')
    if not basis.strip():
        raise ValueError('State the valuation basis (method and evidence)')
    if rate <= 0:
        raise ValueError('The closing rate must be positive')
    if kind == Valuation.FULL:
        fv = ZERO
    elif fv < 0:
        raise ValueError('Fair value cannot be negative')
    elif kind == Valuation.PARTIAL and not (ZERO < fv < D(inv.fair_value_local)):
        raise ValueError('A partial write-down must be above zero and below the current fair value')
    val = Valuation.objects.create(investment=inv, as_of=as_of, kind=kind, fair_value_local=fv, closing_rate=rate,
                                   basis=basis.strip(), created_by=user)
    log(user, 'valuation.proposed', val, fund=inv.fund,
        after={'investment': inv.code, 'kind': kind, 'fair_value_local': str(fv), 'closing_rate': str(rate),
               'as_of': as_of.isoformat()}, reason=basis.strip())
    return val


@transaction.atomic
def approve_valuation(user, val: Valuation) -> Valuation:
    """Checker step: the approver cannot be the maker. Applies the value; a full write-off resolves
    the Investment (hurdle limb B, cl. 8.2(b)(i)(B); out of net invested cost, cl. 9.3(a)(ii))."""
    val = Valuation.objects.select_for_update().select_related('investment').get(pk=val.pk)
    if val.state != Valuation.DRAFT:
        raise ValueError('Only a valuation awaiting approval can be approved')
    if val.created_by_id == user.pk:
        raise SegregationOfDuties('The maker of a valuation cannot approve it')
    inv = val.investment
    before = {'fair_value_local': str(inv.fair_value_local), 'closing_rate': str(inv.closing_rate),
              'status': inv.status}
    val.previous_fair_value_local, val.previous_closing_rate = inv.fair_value_local, inv.closing_rate
    inv.fair_value_local, inv.closing_rate = val.fair_value_local, val.closing_rate
    if val.kind == Valuation.FULL:
        inv.status = Investment.WRITTEN_OFF
        inv.resolved_on = val.as_of
    inv.save()
    val.state, val.approved_by, val.decided_at = Valuation.APPROVED, user, timezone.now()
    val.save()
    log(user, 'valuation.approved', val, fund=inv.fund, before=before,
        after={'fair_value_local': str(inv.fair_value_local), 'closing_rate': str(inv.closing_rate),
               'status': inv.status}, reason=val.basis)
    return val


def reject_valuation(user, val: Valuation, reason: str) -> Valuation:
    if val.state != Valuation.DRAFT:
        raise ValueError('Only a valuation awaiting approval can be rejected')
    if val.created_by_id == user.pk:
        raise SegregationOfDuties('The maker of a valuation cannot reject it; ask the checker')
    val.state, val.approved_by, val.decided_at = Valuation.REJECTED, user, timezone.now()
    val.decision_reason = reason
    val.save()
    log(user, 'valuation.rejected', val, fund=val.investment.fund, after={'state': 'rejected'}, reason=reason)
    return val


# ---------- Capital accounts and performance ----------

@dataclass
class CapitalAccount:
    partner: Partner
    commitment: Decimal = ZERO
    paid_in: Decimal = ZERO
    paid_in_investments: Decimal = ZERO
    paid_in_fees: Decimal = ZERO
    unfunded: Decimal = ZERO
    distributed: Decimal = ZERO
    tiers: list = field(default_factory=lambda: [ZERO] * 4)
    nav: Decimal = ZERO
    accrued_carry: Decimal = ZERO
    pnl: Decimal = ZERO
    pref_accrued: Decimal = ZERO
    clawback_exposure: Decimal = ZERO
    dpi: Decimal | None = None
    rvpi: Decimal | None = None
    tvpi: Decimal | None = None
    irr: Decimal | None = None
    share: Decimal = ZERO


def capital_accounts(fund: Fund, as_of: date) -> list[CapitalAccount]:
    """Per-partner capital account (ACC-01/02). NAV per partner is a hypothetical liquidation:
    every unrealised Investment is run through the waterfall at fair value, so P&L reflects
    waterfall entitlements (cl. 9.2) and the CIR share shows as accrued carry (CI-01)."""
    terms, _ = terms_of(fund)
    comm = commitments(fund, as_of)
    total_comm = sum((comm.get(p.pk, ZERO) for p in waterfall_partners(fund)), ZERO)
    unrealised = [i for i in fund.investments.all()
                  if i.acquired <= as_of and not (i.resolved_on and i.resolved_on <= as_of)]
    fv = {i.pk: fair_value_usd_on(i, as_of) for i in unrealised}
    funding = {i.pk: funding_by_partner(i, as_of) for i in unrealised}
    statuses = fund_statuses_on(fund, as_of)
    out = []
    for p in waterfall_partners(fund):
        ca = CapitalAccount(partner=p, commitment=comm.get(p.pk, ZERO))
        flows = []
        for c in p.contributions.filter(funded_date__isnull=False, funded_date__lte=as_of):
            ca.paid_in += c.amount_usd
            if c.purpose == Contribution.INVESTMENT:
                ca.paid_in_investments += c.amount_usd
            else:
                ca.paid_in_fees += c.amount_usd
            flows.append((c.funded_date, -c.amount_usd))
        ca.unfunded = ca.commitment - ca.paid_in + _recallable_returned(p)
        for dist in Distribution.objects.filter(fund=fund, state=Distribution.APPROVED, date__lte=as_of):
            r = dist.result['partners'].get(str(p.pk))
            if r:
                ca.distributed += D(r['to_lp'])
                for i in range(4):
                    ca.tiers[i] += D(r['tiers'][i]['lp'])
                flows.append((dist.date, D(r['to_lp'])))
        st = lp_state(p, as_of=as_of)
        ca.pref_accrued = pref_accrued(p, st, as_of, terms=terms)
        ca.clawback_exposure = clawback_exposure(terms, st, ca.pref_accrued)
        hypothetical = []
        for inv in unrealised:
            share = funding[inv.pk].get(p.pk, ZERO)
            total = sum(funding[inv.pk].values(), ZERO)
            if not share or not fv[inv.pk]:
                continue
            slice_ = rnd(fv[inv.pk] * share / total)
            sts = {**statuses, inv.pk: REALISED}
            pref = pref_accrued(p, st, as_of, investment_id=inv.pk, statuses=sts,
                                extra_distributions=hypothetical, terms=terms)
            r = distribute(terms, st, slice_, investment_id=inv.pk, statuses=sts, pref_accrued=pref)
            hypothetical.append((as_of, r.tier(1).to_lp + r.tier(2).to_lp + r.tier(4).to_lp))
            ca.nav += r.to_lp
            ca.accrued_carry += r.to_cir
            st = r.state
        ca.pnl = ca.nav + ca.distributed - ca.paid_in
        ca.share = (ca.commitment / total_comm) if total_comm else ZERO
        if ca.paid_in:
            ca.dpi = (ca.distributed / ca.paid_in).quantize(D('0.01'))
            ca.rvpi = (ca.nav / ca.paid_in).quantize(D('0.01'))
            ca.tvpi = ca.dpi + ca.rvpi
            if ca.nav:
                flows.append((as_of, ca.nav))
            ca.irr = xirr(flows)
        out.append(ca)
    return out


def _recallable_returned(partner) -> Decimal:
    return ZERO   # recycling (CAL-02) is tracked when recallable distributions are configured


def fund_summary(fund: Fund, as_of: date) -> dict:
    accounts = capital_accounts(fund, as_of)
    keys = ('commitment', 'paid_in', 'unfunded', 'distributed', 'nav', 'accrued_carry', 'clawback_exposure')
    tot = {k: sum((getattr(a, k) for a in accounts), ZERO) for k in keys}
    flows = []
    for a in accounts:
        for c in a.partner.contributions.filter(funded_date__isnull=False, funded_date__lte=as_of):
            flows.append((c.funded_date, -c.amount_usd))
    for d in Distribution.objects.filter(fund=fund, state=Distribution.APPROVED, date__lte=as_of):
        flows.append((d.date, D(d.result['totals']['lp'])))
    if tot['nav']:
        flows.append((as_of, tot['nav']))
    paid = tot['paid_in']
    tot['dpi'] = (tot['distributed'] / paid).quantize(D('0.01')) if paid else None
    tot['rvpi'] = (tot['nav'] / paid).quantize(D('0.01')) if paid else None
    tot['tvpi'] = (tot['dpi'] + tot['rvpi']) if paid else None
    tot['irr'] = xirr(flows)
    tot['gross_nav'] = sum((investment_fair_value_usd(i) for i in fund.investments.all()), ZERO)
    tot['called_pct'] = (paid / tot['commitment'] * 100).quantize(D('0.1')) if tot['commitment'] else ZERO
    return {'accounts': accounts, 'totals': tot}


# ---------- Management fee schedule ----------

def fee_schedule(fund: Fund, upto: date, fee_income: dict | None = None) -> list[dict]:
    """Quarterly-in-advance fee per LP with basis switch and Fee Income offset (FEE-01..03).
    fee_income: {quarter_start: amount received since previous payment date}."""
    terms, _ = terms_of(fund)
    fee_income = fee_income or {}
    lps = waterfall_partners(fund)
    rows = []
    carried = {p.pk: ZERO for p in lps}
    # Organisational Expenses above the cap reduce future Management Fee (cl. 6.4(c)): credited
    # pro rata to Commitments as an offset balance from the first instalment, never below zero.
    excess = org_expenses_excess(fund, terms)
    if excess:
        comm0 = commitments(fund)
        for pk, amt in allocate(excess, {p.pk: comm0.get(p.pk, ZERO) for p in lps}).items():
            carried[pk] += amt
    for q_start, q_end in quarters_between(fund.initial_closing, upto):
        comm = commitments(fund, q_end)
        total_at_start = aggregate_commitments(fund, max(q_start, fund.initial_closing))
        shares = allocate(D(fee_income.get(q_start, 0)), {p.pk: comm.get(p.pk, ZERO) for p in lps})
        for p in lps:
            c = comm.get(p.pk, ZERO)
            if not c:
                continue
            admitted = admission_date(p)
            net_cost = _net_invested_cost(p, q_start - timedelta(days=1))
            # Fee before an Additional LP's admission is collected as fee equalisation (EQL-02);
            # from admission it pays the regular instalments.
            if admitted > max(q_start, fund.initial_closing) and admitted <= q_end:
                # admission quarter: the full quarter less the part collected as fee equalisation
                gross = admission_quarter_fee(terms, c, q_start, q_end, fund.initial_closing, admitted)
                basis = fee_basis(terms, q_start, fund.initial_closing, c, net_cost)
            else:
                gross, basis = quarter_fee(terms, q_start, q_end, fund.initial_closing, c, net_cost,
                                           from_date=max(fund.initial_closing, admitted))
            discount = rnd(gross * side_letter_fee_discount(p, total_at_start)) if gross else ZERO
            gross -= discount
            off = apply_offset(terms, gross, shares.get(p.pk, ZERO), carried[p.pk])
            carried[p.pk] = off.carried_forward
            rows.append({'quarter': q_start, 'quarter_end': q_end, 'partner': p, 'basis': basis,
                         'gross': gross, 'discount': discount, 'offset': off.offset_used, 'net': off.net_fee,
                         'carried_forward': off.carried_forward, 'fee_income_share': shares.get(p.pk, ZERO)})
    return rows


def org_expenses_excess(fund: Fund, terms) -> Decimal:
    """Organisational Expenses above the cap: higher of 0,5% of aggregate Commitments and USD 2m."""
    total_comm = sum(commitments(fund).values(), ZERO)
    cap = max(rnd(total_comm * terms.org_expenses_cap_pct), terms.org_expenses_cap_floor)
    return max(D(fund.organisational_expenses) - cap, ZERO)


def _net_invested_cost(partner, as_of) -> Decimal:
    """Contributions funding Acquisition Costs less the cost of Investments disposed of (in whole
    or in part) or fully written off, as at `as_of` — the end of the most recent quarter
    (cl. 9.3(a)(ii)). Uses the history (resolution dates, partial disposals), not today's status."""
    by_inv = defaultdict(lambda: ZERO)
    for c in partner.contributions.filter(purpose=Contribution.INVESTMENT, funded_date__isnull=False,
                                          funded_date__lte=as_of, investment__isnull=False):
        by_inv[c.investment_id] += c.amount_usd
    total = ZERO
    for inv in Investment.objects.filter(pk__in=list(by_inv)):
        cost = by_inv[inv.pk]
        if inv.resolved_on and inv.resolved_on <= as_of:
            continue
        disposed = ZERO
        all_funding = funding_by_partner(inv)
        inv_total = sum(all_funding.values(), ZERO)
        for d in inv.distributions.filter(state=Distribution.APPROVED, date__lte=as_of):
            disposed += D(d.cost_disposed)
        if disposed and inv_total:
            cost -= rnd(disposed * by_inv[inv.pk] / inv_total)
        total += max(cost, ZERO)
    return total


# ---------- Equalisation preview ----------

def equalisation_preview(fund: Fund, new_lp: str, new_commitment: Decimal, admission: date,
                         interest_rate: Decimal | None = None):
    terms, _ = terms_of(fund)
    lps = waterfall_partners(fund)
    comm = commitments(fund, admission)
    by_dd = defaultdict(dict)
    dates = {}
    for c in contributions(fund, admission):
        # capital drawn for investments and expenses; the fee is equalised separately (leg 3)
        if c.partner.kind in WATERFALL_KINDS and c.purpose != Contribution.FEE:
            by_dd[c.drawdown_no][c.partner.code] = by_dd[c.drawdown_no].get(c.partner.code, ZERO) + c.amount_usd
            # interest runs from the due date in the existing LPs' Drawdown Notice (cl. 5.2(b)(ii))
            dates.setdefault(c.drawdown_no, c.deemed_date or c.due_date)
    drawdowns = [Drawdown(dates[n], by_dd[n]) for n in sorted(by_dd)]
    return equalise(terms, commitments={p.code: comm.get(p.pk, ZERO) for p in lps if comm.get(p.pk)},
                    drawdowns=drawdowns, new_lp=new_lp, new_commitment=D(new_commitment),
                    admission_date=admission, initial_closing=fund.initial_closing, interest_rate=interest_rate)


# ---------- FAA billing ----------

def business_calendar() -> BusinessCalendar:
    """Business Day = banks open in Astana (FAA cl. 1.1): RK holidays by rule + decree overrides."""
    today_ = timezone.localdate()
    holidays = set(kz_calendar_holidays(range(today_.year - 3, today_.year + 3)))
    workdays = set()
    for o in CalendarOverride.objects.all():
        if o.kind == CalendarOverride.HOLIDAY:
            holidays.add(o.date)
        else:
            workdays.add(o.date)
            holidays.discard(o.date)
    return BusinessCalendar(frozenset(holidays), frozenset(workdays))


def faa_effective(fund: Fund) -> date:
    return fund.faa_effective_date or fund.initial_closing


def overdue_admin_invoices(fund: Fund, as_of: date) -> list:
    return [i for i in fund.admin_invoices.filter(paid__isnull=True)
            if days_overdue(FAA_SCHEDULE, i.issued, as_of) > 0]


def notices_in_period(fund: Fund, start: date, end: date) -> int:
    """Investors receiving a drawdown or distribution notice in [start, end] (Annex B 3.1-3.2):
    USD 250 per investor per notice, billed in arrears."""
    calls = set(Contribution.objects.filter(partner__fund=fund, notice_date__range=(start, end), equalisation=False)
                .values_list('partner_id', 'drawdown_no'))
    dists = sum(len(d.result['partners']) for d in
                Distribution.objects.filter(fund=fund, state=Distribution.APPROVED, date__range=(start, end)))
    return len(calls) + dists


def onboardings_in_period(fund: Fund, start: date, end: date) -> int:
    """New Limited Partners admitted in [start, end] (Annex B 4.1)."""
    first = {p.pk: admission_date(p) for p in fund.partners.filter(kind=Partner.LP)}
    return sum(1 for d in first.values() if d and start <= d <= end)


def cpi_changes_for(fund: Fund, on: date) -> list:
    return [i.cpi_change for i in fund.fee_indexations.filter(anniversary__lte=on)]


def next_cpi_anniversary(fund: Fund, as_of: date) -> dict:
    eff = faa_effective(fund)
    n = 1
    while add_years(eff, n) <= as_of:
        n += 1
    ann = add_years(eff, n)
    idx = fund.fee_indexations.filter(anniversary=ann).first()
    return {'anniversary': ann, 'notice_by': ann - timedelta(days=30), 'indexation': idx}


def establishment_due(fund: Fund, period_start: date) -> bool:
    """One-time establishment fee (FAA Annex B 2.1): billed once, on the first invoice for a period
    from the Initial Closing — in practice paid after the Initial Closing (Valor, 05.12.2026)."""
    if not fund.initial_closing or period_start < fund.initial_closing:
        return False
    return not any(line.get('code') == 'ESTAB' for inv in fund.admin_invoices.all() for line in inv.lines)


def next_admin_invoice(fund: Fund, as_of: date) -> dict:
    """Draft of the next quarterly invoice: admin fee for the next period in advance on the last
    approved NAV; activity lines for the period just ended, in arrears."""
    eff = faa_effective(fund)
    last = fund.admin_invoices.order_by('-period_end').first()
    start = last.period_end + timedelta(days=1) if last else eff
    end = quarter_bounds(start)[1]
    arrears_end = start - timedelta(days=1)
    arrears_start = max(quarter_bounds(arrears_end)[0], eff) if arrears_end >= eff else None
    q = approved_nav_on(fund, max(start, as_of))
    nav = q.nav if q else D(0)
    notices = notices_in_period(fund, arrears_start, arrears_end) if arrears_start else 0
    onboard = onboardings_in_period(fund, arrears_start, arrears_end) if arrears_start else 0
    draft = quarterly_invoice(FAA_SCHEDULE, approved_nav=nav, notices=notices, onboardings=onboard,
                              include_establishment=establishment_due(fund, start),
                              period_start=start, period_end=end,
                              cpi_changes=cpi_changes_for(fund, start))
    return {'draft': draft, 'start': start, 'end': end, 'arrears_start': arrears_start,
            'arrears_end': arrears_end, 'nav': nav, 'nav_quarter': q}


def approved_nav_on(fund: Fund, on: date):
    """The most recently approved NAV on a date (FAA Annex B 1.2): the quarter whose NAV the GP had
    approved by then. An invoice issued before a quarter's approval uses the previous quarter."""
    return fund.quarters.filter(nav__isnull=False, gp_approved__isnull=False,
                                gp_approved__lte=on).order_by('-quarter_end').first()


def invoice_view(inv, as_of: date) -> dict:
    overdue = days_overdue(FAA_SCHEDULE, inv.issued, inv.paid or as_of)
    return {'invoice': inv, 'overdue_days': overdue, 'nav_quarter': approved_nav_on(inv.fund, inv.issued),
            'late_interest': late_interest(FAA_SCHEDULE, inv.total, overdue)}


def draft_admin_invoice(fund, approved_nav, notices, onboardings=0, include_establishment=False,
                        period_start=None, period_end=None):
    return quarterly_invoice(FAA_SCHEDULE, approved_nav=approved_nav, notices=notices, onboardings=onboardings,
                             include_establishment=include_establishment, period_start=period_start,
                             period_end=period_end, cpi_changes=cpi_changes_for(fund, period_start or date.max))


# ---------- Investor reporting: quarterly capital account statement ----------

class StatementsLocked(ValueError):
    pass


def capital_statement(partner: Partner, start: date, end: date) -> dict:
    """One LP's capital account for a period (FAA Annex D 2.4): opening balance, contributions,
    distributions, allocation of profit/loss, management fee and carried interest impact, closing
    balance, unfunded commitment, ownership. Balances are the LP's share of partners' capital on a
    hypothetical liquidation at fair value (the same basis as the Capital accounts page)."""
    fund = partner.fund
    before = start - timedelta(days=1)
    open_ca = next(a for a in capital_accounts(fund, before) if a.partner.pk == partner.pk)
    close_ca = next(a for a in capital_accounts(fund, end) if a.partner.pk == partner.pk)
    contribs = partner.contributions.filter(funded_date__range=(start, end))
    by_purpose = defaultdict(lambda: ZERO)
    for c in contribs:
        by_purpose[c.purpose] += c.amount_usd
    contributed = sum(by_purpose.values(), ZERO)
    distributed, carry_paid = ZERO, ZERO
    tiers = [ZERO] * 4
    dist_rows = []
    for dist in Distribution.objects.filter(fund=fund, state=Distribution.APPROVED, date__range=(start, end)):
        r = dist.result['partners'].get(str(partner.pk))
        if not r:
            continue
        distributed += D(r['to_lp'])
        carry_paid += D(r['to_cir'])
        for i in range(4):
            tiers[i] += D(r['tiers'][i]['lp'])
        dist_rows.append({'date': dist.date.isoformat(), 'investment': dist.investment.code, 'to_lp': str(r['to_lp'])})
    carry_impact = carry_paid + close_ca.accrued_carry - open_ca.accrued_carry
    net_pnl = close_ca.nav - open_ca.nav - contributed + distributed
    fee = by_purpose.get(Contribution.FEE, ZERO)
    s = lambda v: str(rnd(D(v)))    # noqa: E731
    return {
        'partner': {'code': partner.code, 'name': partner.name, 'jurisdiction': partner.jurisdiction},
        'fund': {'code': fund.code, 'name': fund.name, 'currency': 'USD'},
        'period_start': start.isoformat(), 'period_end': end.isoformat(),
        'opening': s(open_ca.nav),
        'contributions': s(contributed),
        'contributions_investments': s(by_purpose.get(Contribution.INVESTMENT, ZERO)),
        'contributions_fee': s(fee),
        'contributions_expenses': s(contributed - by_purpose.get(Contribution.INVESTMENT, ZERO) - fee),
        'distributions': s(distributed),
        'distribution_tiers': [s(t) for t in tiers],
        'distribution_rows': dist_rows,
        'pnl_before_carry': s(net_pnl + carry_impact),
        'management_fee': s(fee),
        'carry_impact': s(carry_impact),
        'carry_paid': s(carry_paid),
        'carry_accrued_change': s(close_ca.accrued_carry - open_ca.accrued_carry),
        'closing': s(close_ca.nav),
        'commitment': s(close_ca.commitment),
        'paid_in_to_date': s(close_ca.paid_in),
        'distributed_to_date': s(close_ca.distributed),
        'unfunded': s(close_ca.unfunded),
        'ownership': str(close_ca.share.quantize(D('0.000001'))),
        'pref_accrued': s(close_ca.pref_accrued),
        'dpi': str(close_ca.dpi) if close_ca.dpi is not None else None,
        'tvpi': str(close_ca.tvpi) if close_ca.tvpi is not None else None,
        'irr': str(close_ca.irr) if close_ca.irr is not None else None,
    }


def statement_partners(fund: Fund, end: date):
    """LPs with an effective Commitment at the period end (an LP awaiting its condition gets none)."""
    comm = commitments(fund, end)
    return [p for p in waterfall_partners(fund) if comm.get(p.pk)]


@transaction.atomic
def prepare_statements(user, fund: Fund, end: date) -> list[InvestorStatement]:
    """Administrator step: compute (or recompute) the drafts for the quarter ending `end`."""
    start = quarter_bounds(end)[0]
    if end != quarter_bounds(end)[1]:
        raise ValueError('Choose a quarter-end date')
    if fund.statements.filter(period_end=end, state=InvestorStatement.APPROVED).exists():
        raise StatementsLocked('Statements for this quarter are already approved by the GP')
    out = []
    for p in statement_partners(fund, end):
        st, _ = InvestorStatement.objects.update_or_create(
            partner=p, period_end=end,
            defaults={'fund': fund, 'period_start': start, 'data': capital_statement(p, start, end),
                      'prepared_by': user, 'state': InvestorStatement.DRAFT})
        out.append(st)
    log(user, 'statements.prepared', fund, fund=fund, after={'period_end': end.isoformat(),
                                                            'partners': [st.partner.code for st in out]})
    return out


@transaction.atomic
def approve_statements(user, fund: Fund, end: date) -> list[InvestorStatement]:
    """GP step (FAA Annex D 4.1): written approval before release. The approver cannot be the person
    who prepared them. Freezes figures and both PDFs with their SHA-256."""
    import hashlib

    from .reports import statement_pdf
    drafts = list(fund.statements.select_for_update().filter(period_end=end, state=InvestorStatement.DRAFT))
    if not drafts:
        raise ValueError('No draft statements for this quarter')
    if any(st.prepared_by_id == user.pk for st in drafts):
        raise SegregationOfDuties('The person who prepared the statements cannot approve them')
    now = timezone.now()
    for st in drafts:
        st.state, st.approved_by, st.approved_at = InvestorStatement.APPROVED, user, now
        st.pdf_en, st.pdf_ru = statement_pdf(st, 'en'), statement_pdf(st, 'ru')
        st.sha256_en = hashlib.sha256(st.pdf_en).hexdigest()
        st.sha256_ru = hashlib.sha256(st.pdf_ru).hexdigest()
        st.save()
    log(user, 'statements.approved', fund, fund=fund,
        after={'period_end': end.isoformat(), 'statements': {st.partner.code: st.sha256_en[:12] for st in drafts}},
        reason='GP written approval (FAA Annex D 4.1)')
    return drafts
