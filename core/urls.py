from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

from apps.loans.views import (
    public_bordero_portal_view,
    public_promissory_view,
    public_receipt_view,
)

urlpatterns = [
    path('', RedirectView.as_view(pattern_name='loan-dashboard', permanent=False), name='home'),
    path('contrato/<str:token>/', public_bordero_portal_view, name='public-bordero-portal'),
    path('titulo/<str:token>/', public_promissory_view, name='public-promissory-view'),
    path('recibo/<str:token>/', public_receipt_view, name='public-receipt-view'),
    path('auth/', include('apps.users.auth_urls', namespace='auth')),
    path('companies/', include('apps.users.urls', namespace='users')),
    path('customers/', include('apps.customers.urls', namespace='customers')),
    path('loans/', include('apps.loans.urls')),
    path('api/shark/', include('apps.shark.urls', namespace='shark')),
    path('admin/', admin.site.urls),
]
