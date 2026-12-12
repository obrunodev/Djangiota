from django.contrib import admin

from .models import (
    BonusTierRule,
    CompanyBonusPolicy,
    Debtor,
    DebtorDocument,
    TrustScoreEvent,
)


@admin.register(Debtor)
class DebtorAdmin(admin.ModelAdmin):
    list_display = [
        'name',
        'formatted_document',
        'company',
        'whatsapp',
        'trust_score',
        'trust_tier',
        'is_blocked',
    ]
    list_filter = ['trust_tier', 'is_blocked', 'company']
    search_fields = ['name', 'document', 'whatsapp', 'email']


@admin.register(TrustScoreEvent)
class TrustScoreEventAdmin(admin.ModelAdmin):
    list_display = [
        'debtor',
        'company',
        'event_type',
        'points_delta',
        'score_before',
        'score_after',
        'created_at',
    ]
    list_filter = ['event_type', 'company', 'created_at']
    search_fields = ['debtor__name', 'reason']
    readonly_fields = ['created_at']


class BonusTierRuleInline(admin.TabularInline):
    model = BonusTierRule
    extra = 1


@admin.register(CompanyBonusPolicy)
class CompanyBonusPolicyAdmin(admin.ModelAdmin):
    list_display = [
        'company',
        'is_enabled',
        'discount_mode',
        'min_interest_rate_floor',
        'require_zero_overdue',
    ]
    list_filter = ['is_enabled', 'discount_mode']
    inlines = [BonusTierRuleInline]


@admin.register(DebtorDocument)
class DebtorDocumentAdmin(admin.ModelAdmin):
    list_display = [
        'debtor',
        'company',
        'doc_type',
        'title',
        'file_size_display',
        'uploaded_by',
        'created_at',
    ]
    list_select_related = ['debtor', 'company', 'uploaded_by']
    list_filter = ['doc_type', 'company', 'created_at']
    search_fields = ['debtor__name', 'title', 'original_filename', 'notes']
    readonly_fields = ['original_filename', 'file_size', 'created_at']
