import json
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.customers.models import Debtor
from apps.loans.models import Loan
from apps.loans.services.operations import create_proposal, emit_bordero_directly
from apps.users.models import Company, CompanyMembership

User = get_user_model()


class SharkAdvisorApiTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(username='boss', password='password123')
        self.company_a = Company.objects.create(name='Carteira Tubarão')
        self.company_b = Company.objects.create(name='Carteira Isolada')
        CompanyMembership.objects.create(user=self.user, company=self.company_a, role='owner')
        CompanyMembership.objects.create(user=self.user, company=self.company_b, role='owner')

        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Cliente A',
            trust_score=500,
        )
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Cliente B Secreto',
            trust_score=500,
        )
        self.client = Client()

    def test_shark_api_requires_authentication(self):
        resp = self.client.get(reverse('shark:briefing'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('auth:login'), resp.url)

    def test_calm_state_when_no_pendencies(self):
        self.client.login(username='boss', password='password123')
        resp = self.client.get(reverse('shark:briefing'))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['mood'], 'calm')
        self.assertEqual(data['total_pending_count'], 0)
        self.assertEqual(data['messages'][0]['category'], 'calm')

    def test_alert_and_angry_moods_and_multitenant_isolation(self):
        today = date.today()
        # Cria atraso apenas na empresa B (NÃO pode vazar para empresa A!)
        emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user,
            amount_borrowed=Decimal('900.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        # Cria pedido pendente na empresa A -> mood deve ser 'alert' (não 'angry')
        create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('1200.00'),
            interest_rate=Decimal('8.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

        self.client.login(username='boss', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()

        resp = self.client.get(reverse('shark:briefing'))
        data = resp.json()
        self.assertEqual(data['mood'], 'alert')
        self.assertEqual(data['summary']['pending_proposals_count'], 1)
        self.assertEqual(data['summary']['overdue_count'], 0)
        self.assertNotIn('Cliente B Secreto', json.dumps(data))

        # Agora cria atraso na empresa A -> mood vira 'angry'
        emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today - timedelta(days=35),
            first_payment_date=today - timedelta(days=5),
        )
        resp_angry = self.client.get(reverse('shark:briefing'))
        data_angry = resp_angry.json()
        self.assertEqual(data_angry['mood'], 'angry')
        self.assertEqual(data_angry['summary']['overdue_count'], 1)

    def test_dismiss_and_reset_messages(self):
        today = date.today()
        create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('750.00'),
            interest_rate=Decimal('8.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

        self.client.login(username='boss', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()

        briefing_1 = self.client.get(reverse('shark:briefing')).json()
        self.assertEqual(briefing_1['messages'][0]['category'], 'proposal')
        msg_id = briefing_1['messages'][0]['id']

        dismiss_resp = self.client.post(
            reverse('shark:dismiss'),
            data=json.dumps({'message_id': msg_id}),
            content_type='application/json',
        )
        self.assertEqual(dismiss_resp.status_code, 200)
        self.assertTrue(dismiss_resp.json()['ok'])

        briefing_2 = self.client.get(reverse('shark:briefing')).json()
        self.assertEqual(briefing_2['dismissed_count'], 1)
        self.assertEqual(briefing_2['messages'][0]['category'], 'calm')

        reset_resp = self.client.post(
            reverse('shark:dismiss'),
            data=json.dumps({'action': 'reset'}),
            content_type='application/json',
        )
        self.assertEqual(reset_resp.status_code, 200)
        briefing_3 = self.client.get(reverse('shark:briefing')).json()
        self.assertEqual(briefing_3['dismissed_count'], 0)
        self.assertEqual(briefing_3['messages'][0]['category'], 'proposal')

    def test_shark_widget_and_executive_dashboard_render(self):
        self.client.login(username='boss', password='password123')
        resp = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'djangiota-shark-stage')
        self.assertContains(resp, 'Radar de Confiança')
        self.assertContains(resp, 'Fluxo de Caixa: Previsto')
        self.assertContains(resp, 'css/tailwind.min.css')
        self.assertContains(resp, 'js/vendor/htmx.min.js')
        self.assertContains(resp, 'js/vendor/alpine.min.js')
        self.assertNotContains(resp, 'cdn.tailwindcss.com')
        self.assertNotContains(resp, 'unpkg.com')
        self.assertNotContains(resp, 'cdn.jsdelivr.net')
        self.assertNotContains(resp, 'fonts.googleapis.com')

    def test_all_templates_use_local_static_assets_without_external_cdns(self):
        from pathlib import Path

        from django.conf import settings
        from django.contrib.staticfiles import finders

        base_dir = Path(settings.BASE_DIR)
        template_files = list((base_dir / 'templates').rglob('*.html')) + list(
            (base_dir / 'apps').rglob('templates/**/*.html')
        )
        self.assertGreater(len(template_files), 10)
        forbidden = (
            'cdn.tailwindcss.com',
            'unpkg.com',
            'cdn.jsdelivr.net',
            'fonts.googleapis.com',
            'fonts.gstatic.com',
        )
        for tpl in template_files:
            content = tpl.read_text(encoding='utf-8')
            for marker in forbidden:
                self.assertNotIn(
                    marker,
                    content,
                    msg=f'CDN externo "{marker}" encontrado em {tpl.relative_to(base_dir)}',
                )

        for asset in (
            'css/tailwind.min.css',
            'js/vendor/htmx.min.js',
            'js/vendor/alpine.min.js',
            'fonts/inter-latin-wght-normal.woff2',
            'js/shark.js',
        ):
            self.assertIsNotNone(finders.find(asset), msg=f'Asset estático ausente: {asset}')

        # Verifica renderização sem CDN nas bases auth, print e via pública
        login_resp = self.client.get(reverse('auth:login'))
        self.assertEqual(login_resp.status_code, 200)
        self.assertContains(login_resp, 'css/tailwind.min.css')
        self.assertNotContains(login_resp, 'cdn.tailwindcss.com')

        today = date.today()
        loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        np = loan.payments.first()

        pub_resp = self.client.get(reverse('public-promissory-view', args=(np.public_token,)))
        self.assertEqual(pub_resp.status_code, 200)
        self.assertContains(pub_resp, 'css/tailwind.min.css')
        self.assertNotContains(pub_resp, 'cdn.tailwindcss.com')

        self.client.login(username='boss', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()
        print_resp = self.client.get(reverse('bordero-print', args=(loan.pk,)))
        self.assertEqual(print_resp.status_code, 200)
        self.assertContains(print_resp, 'css/tailwind.min.css')
        self.assertNotContains(print_resp, 'cdn.tailwindcss.com')

    def test_shark_briefing_uses_sql_aggregates_and_limit_1_within_6_queries(self):
        from apps.customers.services.trust_score import TrustScoreService
        from apps.loans.services.payments import PromissoryPaymentService
        from apps.shark.services import SharkAdvisorService

        today = date.today()
        # Cria múltiplos atrasos, múltiplos pedidos, vencimentos hoje e upgrade de rating
        for i in range(3):
            emit_bordero_directly(
                company=self.company_a,
                debtor=self.debtor_a,
                user=self.user,
                amount_borrowed=Decimal('300.00'),
                interest_rate=Decimal('0.00'),
                num_installments=1,
                loan_date=today - timedelta(days=40),
                first_payment_date=today - timedelta(days=10 - i),
            )
            create_proposal(
                company=self.company_a,
                debtor=self.debtor_a,
                amount_borrowed=Decimal('400.00'),
                interest_rate=Decimal('5.00'),
                num_installments=1,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
            )
            emit_bordero_directly(
                company=self.company_a,
                debtor=self.debtor_a,
                user=self.user,
                amount_borrowed=Decimal('200.00'),
                interest_rate=Decimal('0.00'),
                num_installments=1,
                loan_date=today - timedelta(days=30),
                first_payment_date=today,
            )

        vip = Debtor.objects.create(company=self.company_a, name='VIP Shark', trust_score=860)
        TrustScoreService.adjust_manually(vip, delta=20, reason='Upgrade recente', user=self.user)
        cache.clear()

        with CaptureQueriesContext(connection) as ctx:
            briefing = SharkAdvisorService.build_briefing(self.company_a, reference_date=today)

        self.assertLessEqual(
            len(ctx), 6, msg=f'SharkAdvisorService executou {len(ctx)} queries (limite 6)'
        )
        # Nenhuma query não-agregada pode carregar a carteira inteira sem LIMIT 1
        for query in ctx.captured_queries:
            sql_up = query['sql'].upper()
            if 'COUNT(' not in sql_up and 'SUM(' not in sql_up:
                self.assertIn('LIMIT 1', sql_up, msg=f'Query sem LIMIT 1 no Shark: {query["sql"]}')

        self.assertEqual(briefing['mood'], 'angry')
        self.assertEqual(briefing['summary']['overdue_count'], 3)
        self.assertEqual(briefing['summary']['overdue_total'], 900.0)
        self.assertEqual(briefing['summary']['pending_proposals_count'], 3)
        self.assertEqual(briefing['summary']['due_today_count'], 3)
        self.assertEqual(briefing['total_pending_count'], 9)

        # Testa branch de próximos 3 dias respeitando saldo restante após baixa parcial
        upcoming_loan = emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=2),
        )
        PromissoryPaymentService.settle(
            payment=upcoming_loan.payments.first(),
            received_amount=Decimal('150.00'),
            paid_date=today,
            user=self.user,
        )
        cache.clear()
        with CaptureQueriesContext(connection) as ctx_b:
            briefing_b = SharkAdvisorService.build_briefing(self.company_b, reference_date=today)
        self.assertLessEqual(len(ctx_b), 3)
        self.assertEqual(briefing_b['messages'][0]['category'], 'upcoming')
        self.assertIn('R$ 350,00', briefing_b['messages'][0]['text'])

    def test_shark_briefing_is_cached_per_company_and_invalidated_on_mutations(self):
        today = date.today()
        self.client.login(username='boss', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()

        # Primeira chamada aquece o cache do briefing da company_a
        first = self.client.get(reverse('shark:briefing'))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()['mood'], 'calm')

        # Segunda chamada consecutiva atende 100% pelo cache (0 queries em Loan/LoanPayment/Trust)
        with CaptureQueriesContext(connection) as cached_ctx:
            second = self.client.get(reverse('shark:briefing'))
        self.assertEqual(second.status_code, 200)
        business_sql = [
            q['sql']
            for q in cached_ctx.captured_queries
            if any(
                tbl in q['sql']
                for tbl in (
                    'loans_loan',
                    'loans_loanpayment',
                    'customers_debtor',
                    'customers_trustscoreevent',
                )
            )
        ]
        self.assertEqual(business_sql, [])

        # Criar um pedido pendente invalida o cache imediatamente
        create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('800.00'),
            interest_rate=Decimal('8.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        after_mutation = self.client.get(reverse('shark:briefing'))
        self.assertEqual(after_mutation.status_code, 200)
        self.assertEqual(after_mutation.json()['mood'], 'alert')
        self.assertEqual(after_mutation.json()['summary']['pending_proposals_count'], 1)

        # Renomear cliente invalida o cache do Shark (não exibe nome antigo)
        upd_resp = self.client.post(
            reverse('customers:client_update', args=(self.debtor_a.pk,)),
            {'name': 'Cliente A Renomeado', 'trust_score': 500},
        )
        self.assertEqual(upd_resp.status_code, 302)
        after_rename = self.client.get(reverse('shark:briefing')).json()
        self.assertIn('Cliente A Renomeado', json.dumps(after_rename))

        # Excluir cliente sem operações com upgrade recente invalida cache (evita CTA 404)
        from apps.customers.services.trust_score import TrustScoreService

        temp_vip = Debtor.objects.create(
            company=self.company_a, name='VIP Temporário', trust_score=750
        )
        TrustScoreService.adjust_manually(
            temp_vip, delta=50, reason='Promoção teste', user=self.user
        )
        before_del = self.client.get(reverse('shark:briefing')).json()
        self.assertIn('VIP Tempor', json.dumps(before_del))
        del_resp = self.client.post(reverse('customers:client_delete', args=(temp_vip.pk,)))
        self.assertEqual(del_resp.status_code, 302)
        after_del = self.client.get(reverse('shark:briefing')).json()
        self.assertNotIn('VIP Tempor', json.dumps(after_del))

    def test_shark_alerts_on_promises_due_today_and_broken_with_isolation(self):
        from apps.loans.models import CollectionInteraction
        from apps.loans.services.collections import CollectionService

        today = date.today()
        self.client.login(username='boss', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()

        # Promessa quebrada na empresa B NÃO vaza para empresa A
        CollectionService.record_interaction(
            company=self.company_b,
            debtor=self.debtor_b,
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today - timedelta(days=2),
            promised_amount=Decimal('500.00'),
            user=self.user,
        )
        resp_calm = self.client.get(reverse('shark:briefing')).json()
        self.assertEqual(resp_calm['mood'], 'calm')
        self.assertEqual(resp_calm['summary']['broken_promises_count'], 0)
        self.assertEqual(resp_calm['summary']['promises_due_today_count'], 0)
        self.assertNotIn('Cliente B Secreto', json.dumps(resp_calm))

        # Promessa vencendo hoje na empresa A -> mood 'alert', category 'promise_today'
        ptp_today = CollectionService.record_interaction(
            company=self.company_a,
            debtor=self.debtor_a,
            channel=CollectionInteraction.CHANNEL_PHONE,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today,
            promised_amount=Decimal('320.00'),
            user=self.user,
        )
        resp_today = self.client.get(reverse('shark:briefing')).json()
        self.assertEqual(resp_today['mood'], 'alert')
        self.assertEqual(resp_today['summary']['promises_due_today_count'], 1)
        self.assertEqual(resp_today['messages'][0]['category'], 'promise_today')

        # Promessa quebrada na empresa A -> mood 'angry', category 'promise_broken'
        loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user,
            amount_borrowed=Decimal('450.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=20),
            first_payment_date=today + timedelta(days=10),
        )
        CollectionService.record_interaction(
            company=self.company_a,
            debtor=self.debtor_a,
            payment=loan_a.payments.first(),
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today - timedelta(days=1),
            promised_amount=Decimal('450.00'),
            user=self.user,
        )
        resp_broken = self.client.get(reverse('shark:briefing')).json()
        self.assertEqual(resp_broken['mood'], 'angry')
        self.assertEqual(resp_broken['summary']['broken_promises_count'], 1)
        categories = [m['category'] for m in resp_broken['messages']]
        self.assertIn('promise_broken', categories)
        self.assertIn('promise_today', categories)

        # Resolver promessa invalida cache imediatamente
        CollectionService.resolve_promise(
            company=self.company_a,
            interaction=ptp_today,
            resolution=CollectionInteraction.RESOLUTION_FULFILLED,
            user=self.user,
        )
        resp_after_resolve = self.client.get(reverse('shark:briefing')).json()
        self.assertEqual(resp_after_resolve['summary']['promises_due_today_count'], 0)


class SeedDemoCommandTest(TestCase):
    def test_seed_demo_populates_both_companies_cleanly(self):
        call_command('seed_demo', reset=True)

        demo = Company.objects.get(name='Djangiota Demo')
        calm = Company.objects.get(name='Águas Calmas Crédito')

        self.assertEqual(Debtor.objects.filter(company=demo).count(), 6)
        self.assertTrue(
            Loan.objects.filter(company=demo, status=Loan.STATUS_PENDING_APPROVAL).exists()
        )
        self.assertTrue(Loan.objects.filter(company=demo, status=Loan.STATUS_OVERDUE).exists())
        self.assertTrue(Loan.objects.filter(company=demo, status=Loan.STATUS_PAID).exists())
        self.assertEqual(Debtor.objects.filter(company=calm).count(), 1)
