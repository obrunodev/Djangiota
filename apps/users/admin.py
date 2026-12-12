from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import Group

from .forms import CompanyAdminForm
from .models import AuditLog, Company, CompanyInvitation, CompanyMembership, User

admin.site.unregister(Group)


class CompanyMembershipInline(admin.TabularInline):
    model = CompanyMembership
    extra = 1
    autocomplete_fields = ['company']


@admin.register(User)
class MyUserAdmin(UserAdmin):
    list_display = ('username', 'email', 'is_staff', 'is_active')
    search_fields = ('username', 'email')
    ordering = ('username',)
    inlines = [CompanyMembershipInline]


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    form = CompanyAdminForm
    list_display = ('name', 'slug', 'pix_key_type', 'pix_configured', 'created_at')
    prepopulated_fields = {'slug': ('name',)}
    search_fields = ('name', 'pix_key')

    @admin.display(boolean=True, description='PIX ativo')
    def pix_configured(self, obj):
        return obj.has_pix_configured


@admin.register(CompanyInvitation)
class CompanyInvitationAdmin(admin.ModelAdmin):
    list_display = (
        'company',
        'email',
        'role',
        'status_label',
        'invited_by',
        'expires_at',
        'accepted_by',
    )
    list_select_related = ('company', 'invited_by', 'accepted_by')
    list_filter = ('role', 'company', 'created_at')
    search_fields = ('email', 'company__name', 'invited_by__username')
    readonly_fields = ('token', 'created_at', 'accepted_at', 'revoked_at')


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = (
        'created_at',
        'company',
        'actor_username',
        'action',
        'target_label',
        'ip_address',
    )
    list_select_related = ('company', 'actor')
    list_filter = ('action', 'company', 'created_at')
    search_fields = ('actor_username', 'target_label', 'target_id', 'ip_address')
    readonly_fields = (
        'company',
        'actor',
        'actor_username',
        'action',
        'target_type',
        'target_id',
        'target_label',
        'before_data',
        'after_data',
        'ip_address',
        'created_at',
    )
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
