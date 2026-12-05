"""Core data model (specification section 3).

Monetary fields are Decimal with currency. The ledger and the event log are append-only
(ARC-03): rows can be inserted, never updated or deleted; corrections are reversing entries.
"""

from decimal import Decimal

from django.conf import settings
from django.db import models

from engine.config import FundTerms

MONEY = dict(max_digits=20, decimal_places=2)
RATE = dict(max_digits=18, decimal_places=6)


class AppendOnly(models.Model):
    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.pk and not kwargs.pop('_allow_update', False):
            raise PermissionError(f'{type(self).__name__} is append-only; post a reversing entry instead')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError(f'{type(self).__name__} is append-only')


class Fund(models.Model):
    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=200)
    legal_form = models.CharField(max_length=100, default='AIFC Limited Partnership')
    base_currency = models.CharField(max_length=3, default='USD')
    initial_closing = models.DateField()
    term_years = models.PositiveSmallIntegerField(default=10)
    lpa_reference = models.CharField(max_length=200, blank=True)
    target_size = models.DecimalField(**MONEY, null=True, blank=True)
    min_commitment = models.DecimalField(**MONEY, null=True, blank=True)
    units_outstanding = models.DecimalField(max_digits=20, decimal_places=6, default=Decimal('0'))
    faa_effective_date = models.DateField(
        null=True, blank=True,
        help_text='Effective Date of the Fund Administration Agreement: start of Valor billing and of the '
                  'CPI anniversaries (FAA Annex B 7). Empty = Initial Closing')
    organisational_expenses = models.DecimalField(
        **MONEY, default=Decimal('0'),
        help_text='Organisational Expenses borne by the Partnership, USD; the excess over the cap '
                  'reduces future Management Fee (LPA cl. 6.4(c))')

    def __str__(self):
        return f'{self.code} — {self.name}'

    @property
    def current_terms_version(self):
        return self.terms_versions.filter(approved_by__isnull=False).order_by('-version').first()

    @property
    def terms(self) -> FundTerms:
        v = self.current_terms_version
        return FundTerms.from_dict(v.terms) if v else FundTerms()


class FundTermsVersion(AppendOnly):
    """Versioned LPA-derived configuration (ARC-02). A change is a new version, approved by a checker."""
    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, related_name='terms_versions')
    version = models.PositiveIntegerField()
    terms = models.JSONField()
    effective_from = models.DateField()
    reason = models.CharField(max_length=300)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+',
                                    null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('fund', 'version')]


class Partner(models.Model):
    LP, GP, SPONSOR, CIV, FEEDER = 'LP', 'GP', 'SPONSOR', 'CIV', 'FEEDER'
    KINDS = [(LP, 'Limited Partner'), (GP, 'General Partner'), (SPONSOR, 'Sponsor LP'),
             (CIV, 'Carried Interest Vehicle'), (FEEDER, 'Feeder')]
    KYC_PENDING, KYC_SCREENED, KYC_APPROVED, KYC_REJECTED = 'pending', 'screened', 'approved', 'rejected'
    KYC = [(KYC_PENDING, 'Pending'), (KYC_SCREENED, 'Screened, awaiting GP approval'),
           (KYC_APPROVED, 'Approved by GP'), (KYC_REJECTED, 'Rejected')]

    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, related_name='partners')
    code = models.CharField(max_length=20)
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=10, choices=KINDS, default=LP)
    country = models.CharField(max_length=2, default='KZ')
    email = models.EmailField(blank=True)
    kyc_status = models.CharField(max_length=10, choices=KYC, default=KYC_PENDING)
    risk_rating = models.CharField(max_length=10, default='low')
    fatca_crs = models.CharField(max_length=60, blank=True, help_text='Classification only, not tax advice')
    is_defaulting = models.BooleanField(default=False)
    side_letter = models.CharField(max_length=300, blank=True)

    # Identity (Subscription Agreement, Schedule 1)
    SOVEREIGN, INSTITUTIONAL, CORPORATE, FUND_VEHICLE, INDIVIDUAL = (
        'sovereign', 'institutional', 'corporate', 'fund', 'individual')
    CATEGORIES = [(SOVEREIGN, 'State-owned / sovereign'), (INSTITUTIONAL, 'Regulated institution'),
                  (CORPORATE, 'Company'), (FUND_VEHICLE, 'Investment vehicle'), (INDIVIDUAL, 'Individual')]
    category = models.CharField(max_length=15, choices=CATEGORIES, default=CORPORATE)
    legal_form = models.CharField(max_length=100, blank=True)
    jurisdiction = models.CharField(max_length=100, blank=True, help_text='Jurisdiction of incorporation')
    registration_no = models.CharField(max_length=60, blank=True)
    registration_date = models.DateField(null=True, blank=True)
    registered_address = models.CharField(max_length=300, blank=True)
    # Regulatory status (Subscription Agreement cl. 12, 15; AIFC COB)
    professional_client = models.CharField(max_length=100, blank=True,
                                           help_text='AIFC Professional Client basis, e.g. "deemed (a) government"')
    us_person = models.BooleanField(default=False)
    erisa = models.BooleanField(default=False)
    pep = models.BooleanField(default=False)
    pep_note = models.CharField(max_length=300, blank=True, help_text='Carve-outs agreed in the subscription')
    source_of_funds = models.CharField(max_length=300, blank=True)
    BENEFICIAL, NOMINEE, UNKNOWN = 'beneficial', 'nominee', 'unknown'
    OWNERSHIP = [(BENEFICIAL, 'Holds beneficially'), (NOMINEE, 'Nominee'), (UNKNOWN, 'Not stated')]
    ownership = models.CharField(max_length=10, choices=OWNERSHIP, default=UNKNOWN)
    sanctions_checked_on = models.DateField(null=True, blank=True)
    SANCTIONS_CLEAR, SANCTIONS_HIT = 'clear', 'hit'
    sanctions_result = models.CharField(max_length=10, choices=[(SANCTIONS_CLEAR, 'Clear'), (SANCTIONS_HIT, 'Hit')],
                                        blank=True)
    e_delivery_consent = models.BooleanField(default=True, help_text='Subscription Agreement cl. 10')
    # Tax (CRS / FATCA, Subscription Agreement cl. 15.4)
    crs_classification = models.CharField(max_length=100, blank=True)
    giin = models.CharField(max_length=19, blank=True)
    tax_residence = models.CharField(max_length=100, blank=True)
    tin = models.CharField(max_length=60, blank=True, help_text='Entity TIN (not personal data)')
    IRS_FORMS = [('W-8BEN-E', 'W-8BEN-E'), ('W-8EXP', 'W-8EXP'), ('W-8IMY', 'W-8IMY'), ('W-9', 'W-9')]
    irs_form = models.CharField(max_length=10, choices=IRS_FORMS, blank=True)
    irs_form_signed = models.DateField(null=True, blank=True)
    crs_self_cert_signed = models.DateField(null=True, blank=True)

    class Meta:
        unique_together = [('fund', 'code')]
        ordering = ['code']

    def __str__(self):
        return f'{self.code} {self.name}'

    @property
    def can_transact(self):
        """REG-02 / AML-01: no capital activity before GP final onboarding approval."""
        return self.kyc_status == self.KYC_APPROVED

    @property
    def irs_form_expires(self):
        """W-8 forms stay valid to the end of the third calendar year after signing."""
        if self.irs_form_signed and self.irs_form.startswith('W-8'):
            return self.irs_form_signed.replace(year=self.irs_form_signed.year + 3, month=12, day=31)
        return None


class Commitment(models.Model):
    INITIAL, SUBSEQUENT, FINAL = 'initial', 'subsequent', 'final'
    CLOSINGS = [(INITIAL, 'Initial'), (SUBSEQUENT, 'Subsequent'), (FINAL, 'Final')]
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='commitments')
    closing = models.CharField(max_length=10, choices=CLOSINGS, default=INITIAL)
    date = models.DateField(help_text='Admission date (Closing at which the application was accepted)')
    amount = models.DecimalField(**MONEY, help_text='Commitment accepted by the GP')
    amount_applied = models.DecimalField(**MONEY, null=True, blank=True,
                                         help_text='Amount applied for, if the GP accepted less')
    signed_on = models.DateField(null=True, blank=True, help_text='Subscription Agreement signed')
    condition_precedent = models.TextField(blank=True,
                                           help_text='Conditions before admission (e.g. state approvals)')
    cp_satisfied_on = models.DateField(null=True, blank=True,
                                       help_text='Investor confirmed in writing that the conditions are satisfied')
    document = models.CharField(max_length=200, blank=True, help_text='Reference to the signed subscription')

    def is_effective(self, as_of=None) -> bool:
        """Counts for drawdowns, fees and shares only once admitted and any CP is satisfied."""
        if as_of and self.date > as_of:
            return False
        if self.condition_precedent.strip():
            return bool(self.cp_satisfied_on) and (as_of is None or self.cp_satisfied_on <= as_of)
        return True

    class Meta:
        ordering = ['date', 'id']


class Investment(models.Model):
    UNREALISED, PARTIAL, REALISED, WRITTEN_OFF = 'unrealised', 'partial', 'realised', 'written_off'
    STATUSES = [(UNREALISED, 'Unrealised'), (PARTIAL, 'Partially realised'),
                (REALISED, 'Fully realised'), (WRITTEN_OFF, 'Fully written off')]
    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, related_name='investments')
    code = models.CharField(max_length=20)
    name = models.CharField(max_length=200)
    sector = models.CharField(max_length=100, blank=True)
    holding_entity = models.CharField(max_length=200, blank=True)
    country = models.CharField(max_length=60, blank=True, help_text='Investee company country')
    currency = models.CharField(max_length=3, default='USD')
    acquired = models.DateField()
    status = models.CharField(max_length=12, choices=STATUSES, default=UNREALISED)
    resolved_on = models.DateField(null=True, blank=True,
                                   help_text='Date the Investment was fully realised or fully written off; '
                                             'the fee basis drops its cost from the next quarter (LPA cl. 9.3(a)(ii))')
    fair_value_local = models.DecimalField(**MONEY, default=Decimal('0'))
    closing_rate = models.DecimalField(**RATE, default=Decimal('1'), help_text='local per 1 USD')

    class Meta:
        unique_together = [('fund', 'code')]
        ordering = ['acquired', 'code']

    def __str__(self):
        return f'{self.code} {self.name}'


class Valuation(models.Model):
    """Quarterly valuation of an Investment, four-eyes (Valor review F4, NFR-04): the maker proposes,
    another user approves; only then do the fair value and status change. A partial write-down only
    lowers fair value (NAV): the Investment stays unresolved for the cl. 8.2(b)(i) hurdle and the fee
    base. A full write-off resolves it (limb B of the hurdle; out of net invested cost)."""
    REVALUATION, PARTIAL, FULL = 'revaluation', 'partial', 'full'
    KINDS = [(REVALUATION, 'Revaluation'), (PARTIAL, 'Partial write-down'), (FULL, 'Full write-off')]
    DRAFT, APPROVED, REJECTED = 'draft', 'approved', 'rejected'
    STATES = [(DRAFT, 'Awaiting approval'), (APPROVED, 'Approved'), (REJECTED, 'Rejected')]
    investment = models.ForeignKey(Investment, on_delete=models.PROTECT, related_name='valuations')
    as_of = models.DateField(help_text='Valuation date (quarter-end)')
    kind = models.CharField(max_length=12, choices=KINDS, default=REVALUATION)
    fair_value_local = models.DecimalField(**MONEY)
    closing_rate = models.DecimalField(**RATE, default=Decimal('1'), help_text='local per 1 USD')
    previous_fair_value_local = models.DecimalField(**MONEY, null=True, blank=True)
    previous_closing_rate = models.DecimalField(**RATE, null=True, blank=True)
    basis = models.CharField(max_length=300, help_text='Method and evidence (IPEV), e.g. "EV/EBITDA 6,0x, Q3 accounts"')
    state = models.CharField(max_length=10, choices=STATES, default=DRAFT)
    created_by = models.ForeignKey('auth.User', on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    approved_by = models.ForeignKey('auth.User', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['-as_of', '-id']


class Contribution(models.Model):
    """Actual funding of a drawdown by one partner, with USD equivalent and the dealt rate (FX-01)."""
    INVESTMENT, FEE, EXPENSES = 'investment', 'fee', 'expenses'
    PURPOSES = [(INVESTMENT, 'Investment'), (FEE, 'Management Fee'), (EXPENSES, 'Partnership expenses')]
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='contributions')
    drawdown_no = models.PositiveIntegerField()
    notice_date = models.DateField()
    due_date = models.DateField()
    funded_date = models.DateField(null=True, blank=True)
    purpose = models.CharField(max_length=12, choices=PURPOSES)
    investment = models.ForeignKey(Investment, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='contributions')
    currency = models.CharField(max_length=3, default='USD')
    amount_local = models.DecimalField(**MONEY)
    fx_rate = models.DecimalField(**RATE, default=Decimal('1'), help_text='Investment Exchange Rate, local per USD')
    fx_source = models.CharField(max_length=100, blank=True)
    amount_usd = models.DecimalField(**MONEY)
    recallable = models.BooleanField(default=False)
    equalisation = models.BooleanField(default=False, help_text='Rebalancing entry on a Subsequent Closing')
    deemed_date = models.DateField(null=True, blank=True,
                                   help_text='Date the flow counts from as if all LPs were admitted at the '
                                             'Initial Closing (equalisation, LPA cl. 5, 8.1)')

    @property
    def effective_date(self):
        return self.deemed_date or self.funded_date

    class Meta:
        ordering = ['notice_date', 'drawdown_no', 'partner__code']


class Distribution(models.Model):
    """A proposed distribution from an Investment. Maker creates, a different user approves (NFR-04)."""
    DRAFT, APPROVED, REJECTED = 'draft', 'approved', 'rejected'
    STATES = [(DRAFT, 'Awaiting approval'), (APPROVED, 'Approved'), (REJECTED, 'Rejected')]
    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, related_name='distributions')
    investment = models.ForeignKey(Investment, on_delete=models.PROTECT, related_name='distributions')
    date = models.DateField()
    gross_amount = models.DecimalField(**MONEY)
    investment_status_after = models.CharField(max_length=12, choices=Investment.STATUSES)
    in_kind = models.BooleanField(default=False)
    cost_disposed = models.DecimalField(
        **MONEY, default=Decimal('0'),
        help_text='USD Acquisition Cost disposed of by a partial realisation (LPA cl. 9.3(a)(ii))')
    state = models.CharField(max_length=10, choices=STATES, default=DRAFT)
    result = models.JSONField(help_text='Per-LP tier allocation from the engine')
    terms_version = models.PositiveIntegerField()
    engine_version = models.CharField(max_length=20)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+',
                                    null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['date', 'id']


class LedgerEntry(AppendOnly):
    """Double-entry posting. Every balance derives from these rows."""
    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, related_name='ledger')
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, null=True, blank=True)
    journal = models.CharField(max_length=40, help_text='Groups the lines of one transaction')
    date = models.DateField()
    account = models.CharField(max_length=60)
    debit = models.DecimalField(**MONEY, default=Decimal('0'))
    credit = models.DecimalField(**MONEY, default=Decimal('0'))
    memo = models.CharField(max_length=300)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    reversal_of = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['date', 'id']


class Event(AppendOnly):
    """Audit trail: who, what, when, why, before/after (ARC-03, NFR-02)."""
    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, null=True, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name='+')
    action = models.CharField(max_length=60)
    object_type = models.CharField(max_length=60)
    object_id = models.CharField(max_length=40)
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    reason = models.CharField(max_length=300, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-at', '-id']


class QuarterClose(models.Model):
    """FAA quarterly cycle for one fund (SLA-01..03)."""
    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, related_name='quarters')
    quarter_end = models.DateField()
    inputs_received = models.DateField(null=True, blank=True)
    draft_issued = models.DateField(null=True, blank=True)
    gp_approved = models.DateField(null=True, blank=True)
    final_issued = models.DateField(null=True, blank=True)
    nav = models.DecimalField(**MONEY, null=True, blank=True)
    nav_per_unit = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    locked = models.BooleanField(default=False)

    class Meta:
        unique_together = [('fund', 'quarter_end')]
        ordering = ['-quarter_end']


class NavError(models.Model):
    """NAV Error Register (SLA-04)."""
    quarter = models.ForeignKey(QuarterClose, on_delete=models.PROTECT, related_name='nav_errors')
    description = models.CharField(max_length=300)
    published_nav_per_unit = models.DecimalField(max_digits=20, decimal_places=6)
    recomputed_nav_per_unit = models.DecimalField(max_digits=20, decimal_places=6)
    discovered = models.DateField()
    gp_notified = models.DateField(null=True, blank=True)
    corrected = models.DateField(null=True, blank=True)


class AdminInvoice(models.Model):
    """Valor's own fees under FAA Annex B (ADM-01..03)."""
    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, related_name='admin_invoices')
    number = models.CharField(max_length=30, unique=True)
    period_start = models.DateField()
    period_end = models.DateField()
    issued = models.DateField()
    approved_nav = models.DecimalField(**MONEY)
    lines = models.JSONField()
    total = models.DecimalField(**MONEY)
    paid = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ['-issued']


class CalendarOverride(models.Model):
    """Government decrees moving days off / working days (Business Day = banks open in Astana)."""
    HOLIDAY, WORKDAY = 'holiday', 'workday'
    KINDS = [(HOLIDAY, 'Day off'), (WORKDAY, 'Working day')]
    date = models.DateField(unique=True)
    kind = models.CharField(max_length=10, choices=KINDS)
    name = models.CharField(max_length=200)
    source = models.CharField(max_length=200, blank=True, help_text='Decree / announcement')

    class Meta:
        ordering = ['date']

    def __str__(self):
        return f'{self.date} {self.get_kind_display()} — {self.name}'


class AdminFeeIndexation(models.Model):
    """Annual CPI-U indexation of Valor's recurring fee (FAA Annex B 7): upward only, capped at 5%,
    from each anniversary of the Effective Date, notified to the GP at least 30 days before."""
    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, related_name='fee_indexations')
    anniversary = models.DateField()
    cpi_change = models.DecimalField(max_digits=8, decimal_places=6, help_text='CPI-U change, e.g. 0.031 = 3,1%')
    notified_on = models.DateField(null=True, blank=True)

    class Meta:
        unique_together = [('fund', 'anniversary')]
        ordering = ['anniversary']


class BankAccount(models.Model):
    """Investor bank account. Proceeds go only to the account the money came from, verified by
    call-back (Subscription Agreement cl. 15.10)."""
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='bank_accounts')
    bank = models.CharField(max_length=200)
    swift = models.CharField(max_length=11, blank=True)
    account = models.CharField(max_length=60, help_text='IBAN / account number')
    currency = models.CharField(max_length=3, default='USD')
    correspondent = models.CharField(max_length=200, blank=True)
    verified_on = models.DateField(null=True, blank=True, help_text='Call-back verification date')
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ['-active', 'bank']

    @property
    def masked(self):
        return ('•••• ' + self.account[-4:]) if len(self.account) > 4 else self.account


class PartnerContact(models.Model):
    """Who receives which notices (Subscription Agreement contact sheet)."""
    partner = models.ForeignKey(Partner, on_delete=models.CASCADE, related_name='contacts')
    role = models.CharField(max_length=100, help_text='e.g. Investment officer, Finance, Legal, Consultant')
    name = models.CharField(max_length=200)
    email = models.EmailField()
    drawdowns = models.BooleanField(default=False)
    distributions = models.BooleanField(default=False)
    reporting = models.BooleanField(default=False)
    tax = models.BooleanField(default=False)
    legal = models.BooleanField(default=False)
    lpac = models.BooleanField(default=False)
    callback_authorised = models.BooleanField(default=False, help_text='May confirm payment instructions')

    class Meta:
        ordering = ['partner', 'role']


class KycDocument(models.Model):
    """KYC / AML document file (Subscription Agreement Schedule 2). Certified copies, in English."""
    CERT_INCORPORATION, REGISTERED_OFFICE, OWNERSHIP_EVIDENCE, DIRECTORS, SIGNATORIES, SIGNATORY_ID, \
        OWN_ACCOUNT, BOARD_RESOLUTION, SOURCE_OF_FUNDS, UBO, CRS_FORM, IRS_FORM, CONSTITUTION, REGULATED_STATUS = (
            'incorporation', 'registered_office', 'ownership', 'directors', 'signatories', 'signatory_id',
            'own_account', 'board_resolution', 'source_of_funds', 'ubo', 'crs', 'irs', 'constitution', 'regulated')
    TYPES = [
        (CERT_INCORPORATION, 'Certificate of incorporation'),
        (CONSTITUTION, 'Charter / constitutional documents'),
        (REGISTERED_OFFICE, 'Registered office details'),
        (OWNERSHIP_EVIDENCE, 'Evidence of state ownership / listing'),
        (REGULATED_STATUS, 'Evidence of regulated status'),
        (DIRECTORS, 'Register of directors'),
        (SIGNATORIES, 'Authorised signatories with specimen signatures'),
        (SIGNATORY_ID, 'ID and address proof of signatories'),
        (OWN_ACCOUNT, 'Letter: investing for own account'),
        (BOARD_RESOLUTION, 'Board resolution authorising the investment'),
        (SOURCE_OF_FUNDS, 'Source of funds statement'),
        (UBO, 'Ultimate beneficial owners / controllers'),
        (CRS_FORM, 'CRS self-certification'),
        (IRS_FORM, 'IRS form (W-8 / W-9)'),
    ]
    REQUIRED = {
        'sovereign': [CERT_INCORPORATION, REGISTERED_OFFICE, OWNERSHIP_EVIDENCE, DIRECTORS, SIGNATORIES,
                      SIGNATORY_ID, OWN_ACCOUNT, BOARD_RESOLUTION, SOURCE_OF_FUNDS, UBO, CRS_FORM, IRS_FORM],
        'institutional': [CERT_INCORPORATION, REGULATED_STATUS, DIRECTORS, SIGNATORIES, SIGNATORY_ID,
                          BOARD_RESOLUTION, CRS_FORM, IRS_FORM],
        'corporate': [CERT_INCORPORATION, CONSTITUTION, REGISTERED_OFFICE, DIRECTORS, SIGNATORIES, SIGNATORY_ID,
                      OWN_ACCOUNT, BOARD_RESOLUTION, SOURCE_OF_FUNDS, UBO, CRS_FORM, IRS_FORM],
        'fund': [CERT_INCORPORATION, CONSTITUTION, REGULATED_STATUS, DIRECTORS, SIGNATORIES, SIGNATORY_ID,
                 BOARD_RESOLUTION, SOURCE_OF_FUNDS, UBO, CRS_FORM, IRS_FORM],
        'individual': [SIGNATORY_ID, SOURCE_OF_FUNDS, CRS_FORM, IRS_FORM],
    }
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='kyc_documents')
    doc_type = models.CharField(max_length=20, choices=TYPES)
    received_on = models.DateField()
    certified = models.BooleanField(default=False)
    translated = models.BooleanField(default=True, help_text='English version provided')
    expires_on = models.DateField(null=True, blank=True)
    reference = models.CharField(max_length=200, blank=True, help_text='Where the file is stored')

    class Meta:
        ordering = ['partner', 'doc_type']


class SideLetter(models.Model):
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='side_letters')
    dated = models.DateField(null=True, blank=True)
    received = models.BooleanField(default=False, help_text='Signed copy received by the administrator')
    reference = models.CharField(max_length=200, blank=True)
    terms = models.JSONField(default=list, blank=True,
                             help_text='List of {"kind": fee|mfn|excuse|reporting|lpac|transfer|other, "text": ...}')
    affects_calculations = models.BooleanField(default=False,
                                               help_text='Fee discount, excuse right etc. — needs configuration')
    # Terms the engine applies — only once the signed copy is received (received=True)
    fee_discount = models.DecimalField(max_digits=5, decimal_places=4, default=Decimal('0'),
                                       help_text='Management Fee discount, e.g. 0.5 = 50%')
    fee_discount_until = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True,
                                             help_text='Discount applies while aggregate LP Commitments are below this')
    investment_calls_from = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True,
        help_text='No drawdowns for Investments until aggregate LP Commitments reach this')
    investment_calls_exempt = models.CharField(
        max_length=60, blank=True, help_text='Investee country exempt from that restriction, e.g. Uzbekistan')
    excuse_right = models.BooleanField(default=False, help_text='May be excused from Restricted Investments')
    mfn = models.BooleanField(default=False, help_text='Most-favoured-nation election')

    class Meta:
        ordering = ['partner', 'dated']


class PersonalData(models.Model):
    """Natural persons behind an investor (UBOs, directors, signatories). Kept apart from the rest
    of the register and never written to logs or events (project rule). Pages show name and role
    only; ID numbers are masked."""
    UBO, DIRECTOR, SIGNATORY = 'ubo', 'director', 'signatory'
    ROLES = [(UBO, 'Beneficial owner / controller'), (DIRECTOR, 'Director'), (SIGNATORY, 'Authorised signatory')]
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='persons')
    role = models.CharField(max_length=10, choices=ROLES)
    full_name = models.CharField(max_length=200)
    nationality = models.CharField(max_length=60, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    id_document = models.CharField(max_length=60, blank=True, help_text='Passport / ID type')
    id_number = models.CharField(max_length=60, blank=True)
    id_expires = models.DateField(null=True, blank=True)
    address = models.CharField(max_length=300, blank=True)
    ownership_pct = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    pep = models.BooleanField(default=False)

    class Meta:
        ordering = ['partner', 'role', 'full_name']
        verbose_name_plural = 'personal data'

    def __repr__(self):                       # never leak PII into tracebacks / logs
        return f'<PersonalData {self.pk} {self.role}>'

    def __str__(self):
        return f'{self.get_role_display()} #{self.pk}'

    @property
    def id_masked(self):
        return ('•••' + self.id_number[-3:]) if self.id_number else ''



class InvestorStatement(models.Model):
    """Quarterly capital account statement of one LP (FAA Annex A 5.2, Annex D 2.4). The administrator
    prepares it; nothing goes to the LP without written GP approval (Annex D 4.1). On approval the
    figures and both PDFs (EN, RU) are frozen; the SHA-256 lets anyone check a copy is unchanged."""
    DRAFT, APPROVED = 'draft', 'approved'
    STATES = [(DRAFT, 'Draft — awaiting GP approval'), (APPROVED, 'Approved by GP')]
    fund = models.ForeignKey(Fund, on_delete=models.PROTECT, related_name='statements')
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='statements')
    period_start = models.DateField()
    period_end = models.DateField()
    data = models.JSONField(default=dict)
    state = models.CharField(max_length=10, choices=STATES, default=DRAFT)
    prepared_by = models.ForeignKey('auth.User', on_delete=models.PROTECT, related_name='+')
    prepared_at = models.DateTimeField(auto_now=True)
    approved_by = models.ForeignKey('auth.User', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    approved_at = models.DateTimeField(null=True, blank=True)
    pdf_en = models.BinaryField(null=True, blank=True)
    pdf_ru = models.BinaryField(null=True, blank=True)
    sha256_en = models.CharField(max_length=64, blank=True)
    sha256_ru = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ['-period_end', 'partner__code']
        constraints = [models.UniqueConstraint(fields=['partner', 'period_end'], name='one_statement_per_quarter')]
