from django.contrib import admin

from . import models


def _fund_of(obj):
    for attr in ('fund', 'partner'):
        v = getattr(obj, attr, None)
        if v is not None:
            return v if attr == 'fund' else v.fund
    return None


class Audited(admin.ModelAdmin):
    """Every register change goes to the event log with the changed field names (FAA Annex A 10.3).
    Values are not logged: some of these records hold personal data."""

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        models.Event.objects.create(
            fund=_fund_of(obj), actor=request.user, action=f'register.{"changed" if change else "added"}',
            object_type=type(obj).__name__, object_id=str(obj.pk),
            after={'fields': sorted(form.changed_data)}, reason='Edited in the administration panel')

    def save_formset(self, request, form, formset, change):
        super().save_formset(request, form, formset, change)
        for f in formset.forms:
            if f.has_changed() and f.instance.pk:
                models.Event.objects.create(
                    fund=_fund_of(f.instance), actor=request.user, action='register.changed',
                    object_type=type(f.instance).__name__, object_id=str(f.instance.pk),
                    after={'fields': sorted(f.changed_data)}, reason='Edited in the administration panel')


class ReadOnly(admin.ModelAdmin):
    """Append-only records: visible, never editable from the admin."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(models.Fund)
class FundAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'base_currency', 'initial_closing')


class CommitmentInline(admin.StackedInline):
    model = models.Commitment
    extra = 0


class BankAccountInline(admin.TabularInline):
    model = models.BankAccount
    extra = 0


class ContactInline(admin.TabularInline):
    model = models.PartnerContact
    extra = 0


class KycDocumentInline(admin.TabularInline):
    model = models.KycDocument
    extra = 0


class SideLetterInline(admin.StackedInline):
    model = models.SideLetter
    extra = 0


@admin.register(models.Partner)
class PartnerAdmin(Audited):
    list_display = ('code', 'name', 'kind', 'category', 'jurisdiction', 'kyc_status', 'is_defaulting')
    list_filter = ('kind', 'kyc_status', 'category')
    inlines = [CommitmentInline, BankAccountInline, ContactInline, KycDocumentInline, SideLetterInline]
    fieldsets = [
        (None, {'fields': ('fund', 'code', 'name', 'kind', 'category', 'is_defaulting')}),
        ('Identity', {'fields': ('legal_form', 'jurisdiction', 'country', 'registration_no', 'registration_date',
                                 'registered_address', 'email')}),
        ('AML / KYC', {'fields': ('kyc_status', 'risk_rating', 'professional_client', 'us_person', 'erisa', 'pep',
                                  'pep_note', 'source_of_funds', 'ownership', 'sanctions_checked_on',
                                  'sanctions_result', 'e_delivery_consent')}),
        ('Tax (CRS / FATCA)', {'fields': ('fatca_crs', 'crs_classification', 'giin', 'tax_residence', 'tin',
                                          'irs_form', 'irs_form_signed', 'crs_self_cert_signed')}),
        ('Legacy', {'fields': ('side_letter',), 'classes': ('collapse',)}),
    ]


@admin.register(models.PersonalData)
class PersonalDataAdmin(Audited):
    """Separate, permission-gated table of natural persons (project rule)."""
    list_display = ('partner', 'role', 'full_name', 'nationality')
    list_filter = ('role',)


@admin.register(models.Investment)
class InvestmentAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'currency', 'status', 'acquired')


@admin.register(models.Contribution)
class ContributionAdmin(admin.ModelAdmin):
    list_display = ('drawdown_no', 'partner', 'purpose', 'investment', 'currency', 'amount_local', 'fx_rate',
                    'amount_usd', 'funded_date')
    list_filter = ('purpose', 'currency')


@admin.register(models.Distribution)
class DistributionAdmin(ReadOnly):
    list_display = ('id', 'investment', 'date', 'gross_amount', 'state', 'created_by', 'approved_by')


@admin.register(models.QuarterClose)
class QuarterCloseAdmin(admin.ModelAdmin):
    list_display = ('fund', 'quarter_end', 'inputs_received', 'draft_issued', 'gp_approved', 'nav', 'locked')


@admin.register(models.NavError)
class NavErrorAdmin(admin.ModelAdmin):
    list_display = ('quarter', 'description', 'published_nav_per_unit', 'recomputed_nav_per_unit', 'discovered')


@admin.register(models.AdminInvoice)
class AdminInvoiceAdmin(admin.ModelAdmin):
    list_display = ('number', 'fund', 'issued', 'total', 'paid')


admin.site.register(models.LedgerEntry, ReadOnly)
admin.site.register(models.Event, ReadOnly)
admin.site.register(models.FundTermsVersion, ReadOnly)


@admin.register(models.CalendarOverride)
class CalendarOverrideAdmin(Audited):
    list_display = ('date', 'kind', 'name', 'source')


@admin.register(models.AdminFeeIndexation)
class AdminFeeIndexationAdmin(admin.ModelAdmin):
    list_display = ('fund', 'anniversary', 'cpi_change', 'notified_on')

admin.site.register(models.Valuation, ReadOnly)
