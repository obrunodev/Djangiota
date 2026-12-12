from django.contrib import admin
from django.utils.html import format_html

from .models import (
    CollectionInteraction,
    CollectionTemplate,
    Loan,
    LoanGuarantor,
    LoanPayment,
    PaymentTransaction,
)
from .templatetags.currency_tags import format_brl


class LoanPaymentInline(admin.TabularInline):
    """Inline de Notas Promissórias dentro do Borderô."""

    model = LoanPayment
    extra = 0
    fields = (
        'promissory_code',
        'installment_number',
        'amount',
        'due_date',
        'status',
        'paid_date',
        'paid_amount',
        'payment_method',
    )
    readonly_fields = ('promissory_code', 'installment_number', 'amount')


@admin.register(Loan)
class LoanAdmin(admin.ModelAdmin):
    list_display = (
        'display_code',
        'debtor',
        'amount_display',
        'interest_rate_display',
        'final_amount_display',
        'status_display',
        'loan_date',
        'due_date',
    )
    list_filter = (
        'status',
        'origin_type',
        'interest_type',
        'installment_frequency',
        'loan_date',
        'company',
    )
    search_fields = ('code', 'debtor__name', 'purpose', 'notes')
    readonly_fields = (
        'code',
        'public_token',
        'parent_loan',
        'renegotiated_at',
        'renegotiated_by',
        'effective_interest_rate',
        'final_amount',
        'total_interest',
        'installment_amount',
        'due_date',
        'created_at',
        'updated_at',
    )
    inlines = [LoanPaymentInline]
    date_hierarchy = 'loan_date'

    def amount_display(self, obj):
        return format_brl(obj.amount_borrowed)

    amount_display.short_description = 'Principal'

    def interest_rate_display(self, obj):
        return f'{obj.effective_interest_rate}%'

    interest_rate_display.short_description = 'Taxa Efetiva'

    def final_amount_display(self, obj):
        return format_brl(obj.final_amount)

    final_amount_display.short_description = 'Total Borderô'

    def status_display(self, obj):
        colors = {
            'pending_approval': '#d97706',
            'active': '#0284c7',
            'paid': '#16a34a',
            'overdue': '#dc2626',
            'renegotiated': '#4f46e5',
            'rejected': '#64748b',
            'cancelled': '#64748b',
        }
        color = colors.get(obj.status, '#0284c7')
        return format_html(
            '<span style="background-color: {}; color: white; '
            'padding: 3px 8px; border-radius: 999px; font-size: 11px;">{}</span>',
            color,
            obj.get_status_display(),
        )

    status_display.short_description = 'Status'


@admin.register(LoanPayment)
class LoanPaymentAdmin(admin.ModelAdmin):
    list_display = (
        'display_code',
        'loan_display',
        'installment_number',
        'amount_display',
        'due_date',
        'status_display',
        'paid_date',
        'paid_amount',
    )
    list_filter = ('status', 'payment_method', 'due_date', 'loan__company')
    search_fields = ('promissory_code', 'loan__code', 'loan__debtor__name', 'notes')
    readonly_fields = (
        'promissory_code',
        'loan',
        'installment_number',
        'amount',
        'created_at',
        'updated_at',
    )
    date_hierarchy = 'due_date'

    def loan_display(self, obj):
        return f'{obj.loan.display_code} — {obj.loan.debtor.name}'

    loan_display.short_description = 'Borderô'

    def amount_display(self, obj):
        return format_brl(obj.amount)

    amount_display.short_description = 'Valor'

    def status_display(self, obj):
        colors = {
            'pending': '#d97706',
            'partially_paid': '#0284c7',
            'paid': '#16a34a',
            'overdue': '#dc2626',
            'cancelled': '#64748b',
        }
        color = colors.get(obj.status, '#0284c7')
        return format_html(
            '<span style="background-color: {}; color: white; '
            'padding: 3px 8px; border-radius: 999px; font-size: 11px;">{}</span>',
            color,
            obj.get_status_display(),
        )

    status_display.short_description = 'Status'


@admin.register(PaymentTransaction)
class PaymentTransactionAdmin(admin.ModelAdmin):
    list_display = (
        'display_code',
        'payment',
        'company',
        'amount_display',
        'paid_at',
        'payment_method',
        'recorded_by',
        'is_active_display',
    )
    list_filter = ('payment_method', 'paid_at', 'company')
    search_fields = ('receipt_code', 'payment__promissory_code', 'payment__loan__debtor__name')
    readonly_fields = ('receipt_code', 'public_token', 'created_at', 'reversed_at', 'reversed_by')
    date_hierarchy = 'paid_at'

    @admin.display(description='Valor')
    def amount_display(self, obj):
        return format_brl(obj.amount)

    @admin.display(boolean=True, description='Ativo')
    def is_active_display(self, obj):
        return obj.is_active


@admin.register(CollectionTemplate)
class CollectionTemplateAdmin(admin.ModelAdmin):
    list_display = ('company', 'category', 'title', 'is_active', 'updated_at', 'updated_by')
    list_filter = ('category', 'is_active', 'company')
    search_fields = ('title', 'body', 'company__name')
    readonly_fields = ('updated_at',)


@admin.register(CollectionInteraction)
class CollectionInteractionAdmin(admin.ModelAdmin):
    list_display = (
        'debtor',
        'payment',
        'channel',
        'outcome',
        'promised_date',
        'promised_amount',
        'promise_resolution',
        'created_at',
    )
    list_filter = ('channel', 'outcome', 'promise_resolution', 'company')
    search_fields = ('debtor__name', 'payment__promissory_code', 'notes')
    readonly_fields = ('created_at',)
    date_hierarchy = 'created_at'


@admin.register(LoanGuarantor)
class LoanGuarantorAdmin(admin.ModelAdmin):
    list_display = ('loan', 'name', 'formatted_document', 'whatsapp', 'updated_at')
    list_select_related = ('loan', 'loan__debtor')
    search_fields = (
        'loan__code',
        'loan__debtor__name',
        'name',
        'document',
        'collateral_description',
    )
    readonly_fields = ('created_at', 'updated_at')
