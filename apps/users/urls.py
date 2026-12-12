from django.urls import path

from . import views

app_name = 'users'

urlpatterns = [
    path('', views.company_list, name='company_list'),
    path('nova/', views.company_create, name='company_create'),
    path('<int:company_id>/editar/', views.company_update, name='company_update'),
    path('switch/<int:company_id>/', views.switch_company, name='switch_company'),
]
