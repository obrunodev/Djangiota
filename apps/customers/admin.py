from django.contrib import admin

from .models import Debtor


@admin.register(Debtor)
class DebtorAdmin(admin.ModelAdmin):
    list_display = [
        'name',
        'formatted_document',
        'company',
        'whatsapp',
        'trust_level',
        'is_blocked',
    ]
    list_filter = ['trust_level', 'is_blocked', 'company']
    search_fields = ['name', 'document', 'whatsapp', 'email']
