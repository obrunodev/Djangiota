from django.urls import path

from . import views

app_name = 'users'

urlpatterns = [
    path('', views.company_list, name='company_list'),
    path('nova/', views.company_create, name='company_create'),
    path('auditoria/', views.audit_log_list, name='audit_log_list'),
    path('convite/<str:token>/', views.company_invite_accept, name='company_invite_accept'),
    path('<int:company_id>/editar/', views.company_update, name='company_update'),
    path('<int:company_id>/equipe/', views.company_team, name='company_team'),
    path(
        '<int:company_id>/equipe/convidar/',
        views.company_invite_create,
        name='company_invite_create',
    ),
    path(
        '<int:company_id>/equipe/convites/<int:invite_id>/revogar/',
        views.company_invite_revoke,
        name='company_invite_revoke',
    ),
    path(
        '<int:company_id>/equipe/membros/<int:membership_id>/papel/',
        views.company_member_role_update,
        name='company_member_role_update',
    ),
    path(
        '<int:company_id>/equipe/membros/<int:membership_id>/remover/',
        views.company_member_remove,
        name='company_member_remove',
    ),
    path('switch/<int:company_id>/', views.switch_company, name='switch_company'),
]
