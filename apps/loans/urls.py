from django.urls import path

from . import views

urlpatterns = [
    # Dashboard
    path('', views.loan_dashboard, name='loan-dashboard'),
    # Busca Global (Command Palette Ctrl+K)
    path('busca-global/', views.global_search, name='global-search'),
    # Simulador ao vivo (HTMX)
    path('simular/', views.loan_simulate, name='loan-simulate'),
    # Pedidos de Empréstimo (Propostas Pendentes)
    path('pedidos/', views.proposal_list, name='proposal-list'),
    path('pedidos/novo/', views.proposal_create, name='proposal-create'),
    path('pedidos/<int:pk>/analisar/', views.proposal_review, name='proposal-review'),
    # Borderôs
    path('borderos/', views.LoanListView.as_view(), name='loan-list'),
    path('borderos/exportar-csv/', views.loan_export_csv, name='loan-export-csv'),
    path('borderos/novo/', views.loan_create, name='loan-create'),
    path('borderos/<int:pk>/', views.LoanDetailView.as_view(), name='loan-detail'),
    path('borderos/<int:pk>/editar/', views.LoanUpdateView.as_view(), name='loan-update'),
    path('borderos/<int:pk>/cancelar/', views.bordero_cancel, name='bordero-cancel'),
    path('borderos/<int:pk>/renegociar/', views.bordero_renegotiate, name='bordero-renegotiate'),
    path(
        'borderos/<int:pk>/renegociar/simular/',
        views.bordero_renegotiate_simulate,
        name='bordero-renegotiate-simulate',
    ),
    path(
        'borderos/<int:pk>/quitacao-antecipada/',
        views.bordero_early_payoff,
        name='bordero-early-payoff',
    ),
    path(
        'borderos/<int:pk>/quitacao-antecipada/simular/',
        views.bordero_early_payoff_simulate,
        name='bordero-early-payoff-simulate',
    ),
    path('borderos/<int:pk>/excluir/', views.LoanDeleteView.as_view(), name='loan-delete'),
    path('borderos/<int:pk>/imprimir/', views.bordero_print, name='bordero-print'),
    path(
        'borderos/<int:pk>/renovar-link/',
        views.bordero_rotate_token,
        name='bordero-rotate-token',
    ),
    path(
        'borderos/<int:pk>/enviar-portal-whatsapp/',
        views.bordero_portal_whatsapp_redirect,
        name='bordero-portal-whatsapp',
    ),
    path(
        'borderos/<int:pk>/promissorias/imprimir/',
        views.bordero_promissories_print,
        name='bordero-promissories-print',
    ),
    # Notas Promissórias
    path('promissorias/', views.promissory_list, name='promissory-list'),
    path('promissorias/exportar-csv/', views.promissory_export_csv, name='promissory-export-csv'),
    path(
        'promissorias/baixar-lote/',
        views.promissory_batch_settle,
        name='promissory-batch-settle',
    ),
    path('promissorias/<int:pk>/baixar/', views.promissory_settle, name='promissory-settle'),
    path('promissorias/<int:pk>/estornar/', views.promissory_reverse, name='promissory-reverse'),
    path('promissorias/<int:pk>/imprimir/', views.promissory_print, name='promissory-print'),
    path(
        'promissorias/<int:pk>/cobrar-whatsapp/',
        views.promissory_whatsapp_redirect,
        name='promissory-whatsapp',
    ),
    path(
        'promissorias/<int:pk>/renovar-link/',
        views.promissory_rotate_token,
        name='promissory-rotate-token',
    ),
    # CRM de Cobrança, Promessas de Pagamento (PTP) e Templates
    path('cobranca/', views.collection_center, name='collection-center'),
    path(
        'cobranca/templates/',
        views.collection_templates_manage,
        name='collection-templates',
    ),
    path(
        'cobranca/interacoes/nova/',
        views.collection_interaction_create,
        name='collection-interaction-create',
    ),
    path(
        'cobranca/promessas/<int:pk>/resolver/',
        views.collection_promise_resolve,
        name='collection-promise-resolve',
    ),
    path(
        'cobranca/promissorias/<int:pk>/timeline/',
        views.promissory_collection_timeline,
        name='promissory-collection-timeline',
    ),
    # Ledger de Recebimentos, Recibos Digitais e Estorno Granular
    path(
        'recibos/<int:pk>/imprimir/',
        views.payment_transaction_receipt_print,
        name='receipt-print',
    ),
    path(
        'recibos/<int:pk>/whatsapp/',
        views.payment_transaction_whatsapp_redirect,
        name='receipt-whatsapp',
    ),
    path(
        'recibos/<int:pk>/comprovante/',
        views.payment_transaction_proof,
        name='receipt-proof',
    ),
    path(
        'recibos/<int:pk>/estornar/',
        views.payment_transaction_reverse,
        name='receipt-reverse',
    ),
    # Relatórios Gerenciais (Aging, DRE) e Calendário de Vencimentos
    path('relatorios/', views.reports_center, name='reports-center'),
    path('calendario/', views.due_calendar, name='due-calendar'),
    path(
        'calendario/dia/<str:day_iso>/',
        views.calendar_day_detail,
        name='calendar-day-detail',
    ),
    # Rota legada mantida por compatibilidade
    path('loans/<int:loan_id>/payment/', views.loan_payment_create, name='loan-payment-create'),
]
