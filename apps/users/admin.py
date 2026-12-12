from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import Group

from .forms import CompanyAdminForm
from .models import Company, CompanyMembership, User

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
