from django.urls import path

from . import views

app_name = 'customers'

urlpatterns = [
    path('', views.debtor_list, name='client_list'),
    path('exportar-csv/', views.debtor_export_csv, name='client_export_csv'),
    path('novo/', views.debtor_create, name='client_create'),
    path('novo-rapido/', views.debtor_quick_create, name='client_quick_create'),
    path('bonificacao/', views.bonus_policy_settings, name='bonus_policy'),
    path('<int:pk>/', views.debtor_detail, name='client_detail'),
    path('<int:pk>/editar/', views.debtor_update, name='client_update'),
    path('<int:pk>/ajustar-score/', views.debtor_adjust_score, name='client_adjust_score'),
    path('<int:pk>/bloquear/', views.debtor_toggle_block, name='client_toggle_block'),
    path(
        '<int:pk>/documentos/enviar/',
        views.debtor_document_upload,
        name='client_document_upload',
    ),
    path(
        '<int:pk>/documentos/<int:doc_pk>/baixar/',
        views.debtor_document_download,
        name='client_document_download',
    ),
    path(
        '<int:pk>/documentos/<int:doc_pk>/excluir/',
        views.debtor_document_delete,
        name='client_document_delete',
    ),
    path('<int:pk>/excluir/', views.debtor_delete, name='client_delete'),
]
