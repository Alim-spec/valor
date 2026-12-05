from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.views.decorators.http import require_POST

from engine import ENGINE_VERSION
from engine.money import D
from engine.sla import FAA_SLA, assess_nav_error, quarter_timeline

from . import golden, services
from .i18n import translate
from .models import AdminInvoice, Distribution, Event, Fund, Investment, LedgerEntry, Partner, Valuation
from .models import InvestorStatement

ADMINISTRATOR, APPROVER, GP = 'Administrator', 'Approver', 'GP'


def today():
    return timezone.localdate()


def fund_or_404():
    fund = Fund.objects.order_by('id').first()
    if not fund:
        raise Fund.DoesNotExist('Run: python manage.py seed_demo')
    return fund


def in_group(user, name):
    return user.is_superuser or user.groups.filter(name=name).exists()


def csrf_failure(request, reason=''):
    """Instead of a bare 403 page: a form sent twice or from a stale page.
    Signed in — go on to the page; otherwise back to the form with a short note."""
    lang = getattr(request, 'lang', 'en')
    if request.user.is_authenticated:
        target = request.GET.get('next') if request.resolver_match and request.resolver_match.url_name == 'login' \
            else request.get_full_path()
        if not target or not url_has_allowed_host_and_scheme(target, {request.get_host()}, request.is_secure()):
            target = reverse('dashboard')
        if request.resolver_match and request.resolver_match.url_name != 'login':
            messages.warning(request, translate('The page was out of date — please repeat the action', lang))
        return redirect(target)
    messages.warning(request, translate('The page was out of date — please sign in again', lang))
    return redirect(request.get_full_path())


def healthz(request):
    return HttpResponse('ok')


class LoginView(auth_views.LoginView):
    template_name = 'funds/login.html'
    redirect_authenticated_user = True


def dashboard(request):
    fund = fund_or_404()
    as_of = today()
    summary = services.fund_summary(fund, as_of)
    pending = Distribution.objects.filter(fund=fund, state=Distribution.DRAFT)
    q = fund.quarters.first()
    timeline = None
    if q and q.inputs_received:
        timeline = quarter_timeline(services.business_calendar(), FAA_SLA, quarter_end=q.quarter_end, inputs_received=q.inputs_received,
                                    draft_issued=q.draft_issued, gp_approved=q.gp_approved)
    return render(request, 'funds/dashboard.html', {
        'summary': summary, 't': summary['totals'], 'as_of': as_of, 'pending': pending,
        'quarter': q, 'timeline': timeline,
        'events': Event.objects.filter(fund=fund).select_related('actor')[:8],
        'invoices_open': AdminInvoice.objects.filter(fund=fund, paid__isnull=True),
    })


def register(request):
    fund = fund_or_404()
    accounts = {str(a.partner.pk): a for a in services.capital_accounts(fund, today())}   # |get looks up by str
    partners = fund.partners.prefetch_related('commitments', 'side_letters')
    return render(request, 'funds/register.html', {'partners': partners, 'accounts': accounts})


def partner(request, pk):
    fund = fund_or_404()
    p = get_object_or_404(Partner, pk=pk, fund=fund)
    as_of = today()
    account = next((a for a in services.capital_accounts(fund, as_of) if a.partner.pk == p.pk), None)
    checklist = services.kyc_checklist(p)
    return render(request, 'funds/partner.html', {
        'p': p, 'a': account, 'as_of': as_of,
        'commitments': p.commitments.all(), 'banks': p.bank_accounts.all(), 'contacts': p.contacts.all(),
        'checklist': checklist, 'kyc_done': sum(1 for c in checklist if c['doc']),
        'side_letters': p.side_letters.all(), 'persons': p.persons.all(),
        'effects': services.side_letter_effects(p, as_of),
        'statements': p.statements.all(),
        'holds': services.payment_holds(p) if p.kind in services.WATERFALL_KINDS else [],
        'tax_warnings': services.tax_warnings(p, as_of) if p.kind in services.WATERFALL_KINDS else [],
        'can_edit': in_group(request.user, ADMINISTRATOR),
    })


def capital_accounts(request):
    fund = fund_or_404()
    as_of = today()
    summary = services.fund_summary(fund, as_of)
    return render(request, 'funds/capital_accounts.html', {'summary': summary, 'as_of': as_of})


def _amount(text):
    return D((text or '').replace('\u00a0', '').replace(' ', '').replace(',', '.'))


def investments(request):
    fund = fund_or_404()
    last_q_end = services.quarter_bounds(today())[0] - timedelta(days=1)
    form = {'as_of': last_q_end.isoformat(), 'kind': Valuation.REVALUATION}
    if request.method == 'POST':
        if not in_group(request.user, ADMINISTRATOR):
            return HttpResponseForbidden('Administrator role required')
        form = {k: request.POST.get(k, '') for k in ('investment', 'as_of', 'kind', 'fair_value', 'rate', 'basis')}
        try:
            inv = fund.investments.get(pk=form['investment'])
            on = datetime.strptime(form['as_of'], '%Y-%m-%d').date()
            if form['kind'] not in dict(Valuation.KINDS):
                raise ValueError('Choose the kind of valuation')
            fv = _amount(form['fair_value'] or '0')
            rate = _amount(form['rate']) if form['rate'].strip() else inv.closing_rate
            val = services.propose_valuation(request.user, inv, on, form['kind'], fv, rate, form['basis'])
            messages.success(request, translate('Valuation submitted for four-eyes approval',
                                                getattr(request, 'lang', 'en')) + f' #{val.pk}')
            return redirect('investments')
        except Investment.DoesNotExist:
            messages.error(request, 'Choose an investment')
        except (InvalidOperation, ValueError) as e:
            messages.error(request, translate(str(e) or 'Enter a valid amount', getattr(request, 'lang', 'en')))
    rows = []
    for inv in fund.investments.all():
        cost = services.investment_cost(inv)
        rows.append({'inv': inv, 'cost': cost, 'fv_usd': services.investment_fair_value_usd(inv)})
    return render(request, 'funds/investments.html', {
        'rows': rows, 'form': form, 'kinds': Valuation.KINDS,
        'open_investments': fund.investments.exclude(status__in=[Investment.REALISED, Investment.WRITTEN_OFF]),
        'valuations': Valuation.objects.filter(investment__fund=fund).select_related(
            'investment', 'created_by', 'approved_by'),
        'can_make': in_group(request.user, ADMINISTRATOR), 'can_check': in_group(request.user, APPROVER),
    })


@require_POST
def valuation_decide(request, pk):
    fund = fund_or_404()
    val = get_object_or_404(Valuation, pk=pk, investment__fund=fund)
    if not in_group(request.user, APPROVER):
        return HttpResponseForbidden('Approver role required')
    lang = getattr(request, 'lang', 'en')
    try:
        if request.POST.get('action') == 'approve':
            services.approve_valuation(request.user, val)
            messages.success(request, translate('Valuation approved: NAV updated', lang))
        else:
            services.reject_valuation(request.user, val, request.POST.get('reason') or 'Rejected by checker')
            messages.info(request, translate('Rejected', lang))
    except (services.SegregationOfDuties, ValueError) as e:
        messages.error(request, translate(str(e), lang))
    return redirect('investments')


def _parse_distribution_form(request, fund):
    errors = []
    try:
        inv = fund.investments.get(pk=request.POST.get('investment'))
    except (Investment.DoesNotExist, ValueError):
        inv = None
        errors.append('Choose an investment')
    try:
        on = datetime.strptime(request.POST.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        on = None
        errors.append('Enter a valid date')
    try:
        gross = D(request.POST.get('gross', ''))
        if gross <= 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        gross = None
        errors.append('Enter a positive amount')
    status = request.POST.get('status')
    if status not in dict(Investment.STATUSES):
        errors.append('Choose the status after distribution')
    try:
        cost_disposed = D(request.POST.get('cost_disposed') or '0')
        if cost_disposed < 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        cost_disposed = D(0)
        errors.append('Cost disposed must be zero or positive')
    return inv, on, gross, status, cost_disposed, errors


def distributions(request):
    fund = fund_or_404()
    preview = None
    form = {'date': today().isoformat(), 'status': Investment.REALISED}
    if request.method == 'POST':
        if not in_group(request.user, ADMINISTRATOR):
            return HttpResponseForbidden('Administrator role required')
        inv, on, gross, status, cost_disposed, errors = _parse_distribution_form(request, fund)
        form = {'investment': request.POST.get('investment'), 'date': request.POST.get('date'),
                'gross': request.POST.get('gross'), 'status': status,
                'cost_disposed': request.POST.get('cost_disposed')}
        for e in errors:
            messages.error(request, e)
        if not errors:
            if request.POST.get('action') == 'submit':
                dist = services.propose_distribution(request.user, fund, inv, on, gross, status, cost_disposed)
                messages.success(request, f'Distribution #{dist.pk} submitted for four-eyes approval')
                return redirect('distribution', pk=dist.pk)
            preview = services.compute_distribution(fund, inv, on, gross, status)
    return render(request, 'funds/distributions.html', {
        'items': Distribution.objects.filter(fund=fund).select_related('investment', 'created_by', 'approved_by')
        .order_by('-date', '-id'),
        'investments': fund.investments.exclude(status__in=[Investment.REALISED, Investment.WRITTEN_OFF]),
        'statuses': Investment.STATUSES, 'preview': preview, 'form': form,
        'can_make': in_group(request.user, ADMINISTRATOR),
    })


def distribution(request, pk):
    fund = fund_or_404()
    dist = get_object_or_404(Distribution, pk=pk, fund=fund)
    return render(request, 'funds/distribution.html', {
        'dist': dist, 'r': dist.result,
        'can_approve': in_group(request.user, APPROVER) and dist.created_by_id != request.user.pk
        and dist.state == Distribution.DRAFT,
        'ledger': LedgerEntry.objects.filter(journal=f'DIST-{dist.pk}').select_related('partner'),
        'overdue': services.overdue_admin_invoices(fund, today()) if dist.state == Distribution.DRAFT else [],
    })


@require_POST
def distribution_decide(request, pk):
    fund = fund_or_404()
    dist = get_object_or_404(Distribution, pk=pk, fund=fund)
    if not in_group(request.user, APPROVER):
        return HttpResponseForbidden('Approver role required')
    try:
        if request.POST.get('action') == 'approve':
            services.approve_distribution(request.user, dist, override_reason=request.POST.get('reason', ''))
            messages.success(request, 'Approved and posted to the ledger')
        else:
            services.reject_distribution(request.user, dist, request.POST.get('reason') or 'Rejected by checker')
            messages.info(request, 'Rejected')
    except services.FeesSenior:
        messages.error(request, translate('Past-due Valor invoice: write the reason in the field to approve anyway '
                                          '(FAA cl. 9.9)', getattr(request, 'lang', 'en')))
    except (services.SegregationOfDuties, ValueError) as e:
        messages.error(request, str(e))
    return redirect('distribution', pk=pk)


def fees(request):
    fund = fund_or_404()
    fee_income = {date(2026, 4, 1): D('60000')}   # demo: transaction fee received in Q1 2026
    rows = services.fee_schedule(fund, today(), fee_income)
    quarters = []
    for r in rows:
        if not quarters or quarters[-1]['start'] != r['quarter']:
            quarters.append({'start': r['quarter'], 'end': r['quarter_end'], 'rows': [], 'gross': D(0),
                             'net': D(0), 'offset': D(0)})
        q = quarters[-1]
        q['rows'].append(r)
        q['gross'] += r['gross']
        q['net'] += r['net']
        q['offset'] += r['offset']
    quarters.reverse()
    return render(request, 'funds/fees.html', {'quarters': quarters, 'fee_income': fee_income})


def equalisation(request):
    fund = fund_or_404()
    form = {'name': request.GET.get('name', 'LP04'), 'commitment': request.GET.get('commitment', '50000000'),
            'admission': request.GET.get('admission', today().isoformat()),
            'rate': request.GET.get('rate', '')}
    statement = error = None
    try:
        rate = D(form['rate']) / 100 if form['rate'].strip() else None
        statement = services.equalisation_preview(
            fund, form['name'], D(form['commitment']),
            datetime.strptime(form['admission'], '%Y-%m-%d').date(), interest_rate=rate)
    except (InvalidOperation, ValueError, ZeroDivisionError) as e:
        error = str(e)
    return render(request, 'funds/equalisation.html', {'form': form, 's': statement, 'error': error})


def service_levels(request):
    fund = fund_or_404()
    rows = []
    cal = services.business_calendar()
    for q in fund.quarters.all():
        tl = None
        if q.inputs_received:
            tl = quarter_timeline(cal, FAA_SLA, quarter_end=q.quarter_end, inputs_received=q.inputs_received,
                                  draft_issued=q.draft_issued, gp_approved=q.gp_approved)
        errors = []
        for e in q.nav_errors.all():
            errors.append({'e': e, 'a': assess_nav_error(
                cal, FAA_SLA, published=e.published_nav_per_unit, recomputed=e.recomputed_nav_per_unit,
                threshold=fund.terms.nav_materiality, discovered=e.discovered, notified=e.gp_notified)})
        rows.append({'q': q, 'tl': tl, 'errors': errors})
    return render(request, 'funds/service_levels.html', {'rows': rows, 'sla': FAA_SLA, 'today': today()})


def billing(request):
    fund = fund_or_404()
    as_of = today()
    invoices = [services.invoice_view(i, as_of) for i in fund.admin_invoices.all()]
    nxt = services.next_admin_invoice(fund, as_of)
    return render(request, 'funds/billing.html', {
        'invoices': invoices, 'draft': nxt['draft'], 'nav': nxt['nav'], 'last': nxt['nav_quarter'], 'next': nxt,
        'cpi': services.next_cpi_anniversary(fund, as_of), 'indexations': fund.fee_indexations.all(),
        'effective': services.faa_effective(fund)})


def acceptance(request):
    results = golden.run_all()
    return render(request, 'funds/acceptance.html', {
        'results': results, 'passed': sum(r['passed'] for r in results), 'engine_version': ENGINE_VERSION})


def terms(request):
    fund = fund_or_404()
    return render(request, 'funds/terms.html', {
        'versions': fund.terms_versions.select_related('created_by', 'approved_by').order_by('-version'),
        'current': fund.terms.as_dict()})


def audit(request):
    fund = fund_or_404()
    return render(request, 'funds/audit.html', {
        'events': Event.objects.filter(fund=fund).select_related('actor')[:200],
        'ledger': LedgerEntry.objects.filter(fund=fund).select_related('partner', 'actor').order_by('-id')[:100],
    })


def _last_quarter_end(on: date) -> date:
    return services.quarter_bounds(on)[0] - timedelta(days=1)


def statements(request):
    fund = fund_or_404()
    lang = getattr(request, 'lang', 'en')
    try:
        end = datetime.strptime(request.GET.get('q') or request.POST.get('q') or '', '%Y-%m-%d').date()
    except ValueError:
        end = _last_quarter_end(today())
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            if action == 'prepare':
                if not in_group(request.user, ADMINISTRATOR):
                    return HttpResponseForbidden('Administrator role required')
                services.prepare_statements(request.user, fund, end)
                messages.success(request, translate('Statements prepared — awaiting GP approval', lang))
            elif action == 'approve':
                if not in_group(request.user, GP):
                    return HttpResponseForbidden('GP role required')
                services.approve_statements(request.user, fund, end)
                messages.success(request, translate('Statements approved by the GP and frozen', lang))
        except (services.SegregationOfDuties, ValueError) as e:
            messages.error(request, translate(str(e), lang))
        return redirect(f"{reverse('statements')}?q={end.isoformat()}")
    items = list(fund.statements.filter(period_end=end).select_related('partner', 'prepared_by', 'approved_by'))
    for st in items:
        st.closing = D(st.data['closing'])
    quarters = sorted({q for q in fund.statements.values_list('period_end', flat=True)} | {end}, reverse=True)
    return render(request, 'funds/statements.html', {
        'end': end, 'items': items, 'quarters': quarters,
        'has_draft': any(st.state == InvestorStatement.DRAFT for st in items),
        'all_approved': bool(items) and all(st.state == InvestorStatement.APPROVED for st in items),
        'can_prepare': in_group(request.user, ADMINISTRATOR),
        'can_approve': in_group(request.user, GP),
    })


def statement_pdf(request, pk, lang):
    from .reports import statement_pdf as render_pdf
    fund = fund_or_404()
    st = get_object_or_404(InvestorStatement, pk=pk, fund=fund)
    if lang not in ('en', 'ru'):
        lang = 'en'
    if st.state == InvestorStatement.APPROVED:
        body = bytes(st.pdf_ru if lang == 'ru' else st.pdf_en)
    else:
        body = render_pdf(st, lang)      # draft: rendered on the fly, watermarked
    name = f'{fund.code}_{st.partner.code}_capital_statement_{st.period_end:%Y-%m-%d}_{lang}.pdf'
    resp = HttpResponse(body, content_type='application/pdf')
    resp['Content-Disposition'] = f'inline; filename="{name}"'
    return resp
