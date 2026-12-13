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


class SharkAdvisorV2Test(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = User.objects.create_user(username='shark2_owner', password='password123')
        self.viewer = User.objects.create_user(username='shark2_viewer', password='password123')
        self.operator = User.objects.create_user(username='shark2_operator', password='password123')
        self.company_a = Company.objects.create(name='Carteira Tubarão 2.0 A')
        self.company_b = Company.objects.create(name='Carteira Tubarão 2.0 B')
        CompanyMembership.objects.create(
            user=self.owner, company=self.company_a, role=CompanyMembership.ROLE_OWNER
        )
        CompanyMembership.objects.create(
            user=self.viewer, company=self.company_a, role=CompanyMembership.ROLE_VIEWER
        )
        CompanyMembership.objects.create(
            user=self.operator, company=self.company_a, role=CompanyMembership.ROLE_OPERATOR
        )
        CompanyMembership.objects.create(
            user=self.owner, company=self.company_b, role=CompanyMembership.ROLE_OWNER
        )

    def _login_as(self, username: str, company: Company | None = None) -> Client:
        client = Client()
        client.login(username=username, password='password123')
        session = client.session
        session['current_company_id'] = (company or self.company_a).id
        session.save()
        return client

    def test_actionable_whatsapp_cta_and_rbac_cta_sanitization(self):
        from apps.loans.models import CollectionInteraction
        from apps.loans.services.collections import CollectionService

        today = date.today()
        debtor_wa = Debtor.objects.create(
            company=self.company_a,
            name='Sacado Com WhatsApp',
            whatsapp='11998887766',
            trust_score=500,
        )
        loan_overdue = emit_bordero_directly(
            company=self.company_a,
            debtor=debtor_wa,
            user=self.owner,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=6),
        )
        np_overdue = loan_overdue.payments.first()
        CollectionService.record_interaction(
            company=self.company_a,
            debtor=debtor_wa,
            payment=np_overdue,
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today - timedelta(days=1),
            promised_amount=Decimal('600.00'),
            user=self.owner,
        )
        create_proposal(
            company=self.company_a,
            debtor=debtor_wa,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

        # Owner vê "Cobrar WA" acionável nos alertas críticos e link de revisão de pedido
        owner_data = self._login_as('shark2_owner').get(reverse('shark:briefing')).json()
        expected_wa_url = reverse('promissory-whatsapp', args=(np_overdue.pk,))
        overdue_msg = next(m for m in owner_data['messages'] if m['category'] == 'overdue')
        self.assertEqual(overdue_msg['secondary_cta_label'], 'Cobrar WA')
        self.assertEqual(overdue_msg['secondary_cta_url'], expected_wa_url)
        self.assertTrue(overdue_msg['secondary_cta_external'])

        ptp_msg = next(m for m in owner_data['messages'] if m['category'] == 'promise_broken')
        self.assertEqual(ptp_msg['secondary_cta_label'], 'Cobrar WA')
        self.assertEqual(ptp_msg['secondary_cta_url'], expected_wa_url)

        # Viewer não recebe CTA de escrita ("Cobrar WA") nem links manage-only (/analisar/, /novo/)
        viewer_data = self._login_as('shark2_viewer').get(reverse('shark:briefing')).json()
        loan_create_url = reverse('loan-create')
        for msg in viewer_data['messages']:
            self.assertEqual(msg.get('secondary_cta_url', ''), '')
            self.assertNotIn('/analisar/', msg.get('cta_url', ''))
            self.assertNotIn(loan_create_url, msg.get('cta_url', ''))

        # Garante que sanitização para viewer NÃO mutou o payload compartilhado em cache
        owner_after_viewer = self._login_as('shark2_owner').get(reverse('shark:briefing')).json()
        owner_overdue_2 = next(
            m for m in owner_after_viewer['messages'] if m['category'] == 'overdue'
        )
        self.assertEqual(owner_overdue_2['secondary_cta_url'], expected_wa_url)
        owner_prop_2 = next(
            m for m in owner_after_viewer['messages'] if m['category'] == 'proposal'
        )
        self.assertIn('/analisar/', owner_prop_2['cta_url'])

        # Sem WhatsApp no sacado -> sem botão "Cobrar WA"
        debtor_no_wa = Debtor.objects.create(
            company=self.company_b,
            name='Sacado Sem WhatsApp',
            whatsapp='',
            trust_score=500,
        )
        emit_bordero_directly(
            company=self.company_b,
            debtor=debtor_no_wa,
            user=self.owner,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=35),
            first_payment_date=today - timedelta(days=4),
        )
        b_data = self._login_as('shark2_owner', company=self.company_b).get(
            reverse('shark:briefing')
        ).json()
        b_overdue = next(m for m in b_data['messages'] if m['category'] == 'overdue')
        self.assertEqual(b_overdue.get('secondary_cta_url', ''), '')

    def test_portfolio_concentration_alert_thresholds_and_isolation(self):
        today = date.today()
        big_debtor = Debtor.objects.create(
            company=self.company_a, name='Grande Tomador', trust_score=600
        )
        small_debtor = Debtor.objects.create(
            company=self.company_a, name='Pequeno Tomador', trust_score=600
        )

        # Apenas 1 devedor em aberto (100%) -> NÃO dispara concentração
        emit_bordero_directly(
            company=self.company_a,
            debtor=big_debtor,
            user=self.owner,
            amount_borrowed=Decimal('750.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        data_one = self._login_as('shark2_owner').get(reverse('shark:briefing')).json()
        self.assertFalse(data_one['summary']['concentration_alert'])
        self.assertNotIn('concentration', [m['category'] for m in data_one['messages']])

        # 2º devedor com R$ 250 -> 750/1000 = 75% (> 25%) -> DISPARA concentração
        emit_bordero_directly(
            company=self.company_a,
            debtor=small_debtor,
            user=self.owner,
            amount_borrowed=Decimal('250.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        data_conc = self._login_as('shark2_owner').get(reverse('shark:briefing')).json()
        self.assertTrue(data_conc['summary']['concentration_alert'])
        conc_msg = next(m for m in data_conc['messages'] if m['category'] == 'concentration')
        self.assertIn('Grande Tomador', conc_msg['text'])
        self.assertIn('75,0%', conc_msg['text'])
        self.assertEqual(
            conc_msg['cta_url'], reverse('customers:client_detail', args=(big_debtor.pk,))
        )

        # Isolamento multi-tenant: empresa B continua sem alerta de concentração
        data_b = self._login_as('shark2_owner', company=self.company_b).get(
            reverse('shark:briefing')
        ).json()
        self.assertFalse(data_b['summary']['concentration_alert'])

        # 4 devedores iguais na empresa B (25% cada, NÃO > 25%) -> NÃO dispara
        for idx in range(4):
            d = Debtor.objects.create(
                company=self.company_b, name=f'Equilibrado {idx}', trust_score=600
            )
            emit_bordero_directly(
                company=self.company_b,
                debtor=d,
                user=self.owner,
                amount_borrowed=Decimal('250.00'),
                interest_rate=Decimal('0.00'),
                num_installments=1,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
            )
        data_b_eq = self._login_as('shark2_owner', company=self.company_b).get(
            reverse('shark:briefing')
        ).json()
        self.assertFalse(data_b_eq['summary']['concentration_alert'])

    def test_renewal_opportunity_and_query_budget_invariant(self):
        from apps.loans.services.payments import PromissoryPaymentService
        from apps.shark.services import SharkAdvisorService

        today = date.today()
        vip = Debtor.objects.create(
            company=self.company_a,
            name='VIP Renovável',
            whatsapp='11977776666',
            trust_score=860,
        )
        loan_paid = emit_bordero_directly(
            company=self.company_a,
            debtor=vip,
            user=self.owner,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today - timedelta(days=30),
            first_payment_date=today - timedelta(days=2),
        )
        PromissoryPaymentService.settle(
            payment=loan_paid.payments.first(),
            received_amount=loan_paid.payments.first().amount,
            paid_date=today - timedelta(days=2),
            user=self.owner,
        )

        # Também adiciona concentração + atraso para validar orçamento <= 6 queries sob carga total
        d1 = Debtor.objects.create(
            company=self.company_a, name='Devedor Concentrado', whatsapp='11911112222'
        )
        d2 = Debtor.objects.create(company=self.company_a, name='Devedor Menor')
        emit_bordero_directly(
            company=self.company_a,
            debtor=d1,
            user=self.owner,
            amount_borrowed=Decimal('900.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=5),
        )
        emit_bordero_directly(
            company=self.company_a,
            debtor=d2,
            user=self.owner,
            amount_borrowed=Decimal('100.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=20),
        )

        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            briefing = SharkAdvisorService.build_briefing(self.company_a, reference_date=today)

        self.assertLessEqual(
            len(ctx), 6, msg=f'Tubarão 2.0 executou {len(ctx)} queries (limite 6)'
        )
        for query in ctx.captured_queries:
            sql_up = query['sql'].upper()
            if 'COUNT(' not in sql_up and 'SUM(' not in sql_up:
                self.assertIn(
                    'LIMIT 1', sql_up, msg=f'Query sem LIMIT 1 no Shark 2.0: {query["sql"]}'
                )

        self.assertTrue(briefing['summary']['concentration_alert'])
        self.assertTrue(briefing['summary']['renewal_opportunity'])
        renewal_msg = next(m for m in briefing['messages'] if m['category'] == 'renewal')
        self.assertIn('VIP Renovável', renewal_msg['text'])
        self.assertIn('debtor=', renewal_msg['cta_url'])

        # Operador (não manager) recebe link seguro para ficha do cliente em vez de /loans/create/
        op_data = self._login_as('shark2_operator').get(reverse('shark:briefing')).json()
        op_renewal = next(m for m in op_data['messages'] if m['category'] == 'renewal')
        self.assertEqual(
            op_renewal['cta_url'], reverse('customers:client_detail', args=(vip.pk,))
        )

        # Se VIP abrir novo borderô ou for bloqueado, oportunidade desaparece imediatamente
        emit_bordero_directly(
            company=self.company_a,
            debtor=vip,
            user=self.owner,
            amount_borrowed=Decimal('200.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        after_new = self._login_as('shark2_owner').get(reverse('shark:briefing')).json()
        self.assertFalse(after_new['summary']['renewal_opportunity'])


class SharkAdvisorV3Test(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = User.objects.create_user(username='shark3_owner', password='password123')
        self.manager = User.objects.create_user(username='shark3_manager', password='password123')
        self.operator = User.objects.create_user(
            username='shark3_operator', password='password123'
        )
        self.viewer = User.objects.create_user(username='shark3_viewer', password='password123')
        self.company = Company.objects.create(name='Carteira Tubarão 3.0')
        self.other_company = Company.objects.create(name='Carteira Isolada 3.0')
        CompanyMembership.objects.create(
            user=self.owner, company=self.company, role=CompanyMembership.ROLE_OWNER
        )
        CompanyMembership.objects.create(
            user=self.manager, company=self.company, role=CompanyMembership.ROLE_MANAGER
        )
        CompanyMembership.objects.create(
            user=self.operator, company=self.company, role=CompanyMembership.ROLE_OPERATOR
        )
        CompanyMembership.objects.create(
            user=self.viewer, company=self.company, role=CompanyMembership.ROLE_VIEWER
        )
        CompanyMembership.objects.create(
            user=self.owner, company=self.other_company, role=CompanyMembership.ROLE_OWNER
        )

    def _login_as(self, username: str, company: Company | None = None) -> Client:
        client = Client()
        client.login(username=username, password='password123')
        session = client.session
        session['current_company_id'] = (company or self.company).id
        session.save()
        return client

    def test_v3_briefing_mission_setup_health_extra_insights_and_rbac(self):
        from apps.loans.models import LoanPayment
        from apps.loans.services.payments import PromissoryPaymentService
        from apps.shark.services import SharkAdvisorService
        from apps.users.models import AuditLog

        today = date.today()
        near_debtor = Debtor.objects.create(
            company=self.company,
            name='Sacado Quase Bom',
            whatsapp='',
            trust_score=685,
        )
        # Contrato >60d atraso e valor >= R$ 1.000 sem KYC e sem contato >3d
        emit_bordero_directly(
            company=self.company,
            debtor=near_debtor,
            user=self.owner,
            amount_borrowed=Decimal('1500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=95),
            first_payment_date=today - timedelta(days=65),
        )
        # Parcial antiga (>7d)
        partial_loan = emit_bordero_directly(
            company=self.company,
            debtor=near_debtor,
            user=self.owner,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=20),
            first_payment_date=today + timedelta(days=10),
        )
        partial_np = partial_loan.payments.first()
        PromissoryPaymentService.settle(
            payment=partial_np,
            received_amount=Decimal('100.00'),
            paid_date=today - timedelta(days=10),
            user=self.owner,
        )
        LoanPayment.objects.filter(pk=partial_np.pk).update(paid_date=today - timedelta(days=10))

        # Registro recente de estorno na auditoria (visível apenas para owner/manager)
        AuditLog.objects.create(
            company=self.company,
            actor=self.owner,
            action=AuditLog.ACTION_PROMISSORY_REVERSED,
            target_label='NP-TEST',
        )
        # Registro na outra empresa NÃO pode vazar
        AuditLog.objects.create(
            company=self.other_company,
            actor=self.owner,
            action=AuditLog.ACTION_PROMISSORY_REVERSED,
            target_label='NP-OTHER',
        )

        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            raw_briefing = SharkAdvisorService.build_briefing(self.company, reference_date=today)
        self.assertLessEqual(len(ctx), 6)
        self.assertEqual(raw_briefing['summary']['overdue_60_plus_count'], 1)
        self.assertEqual(raw_briefing['summary']['overdue_no_contact_count'], 1)
        self.assertEqual(raw_briefing['summary']['partially_paid_stale_count'], 1)
        self.assertEqual(raw_briefing['summary']['recent_reversals_count'], 1)

        # Owner vê extra_insights completos (incluindo auditoria) e CTAs de setup PIX
        owner_data = self._login_as('shark3_owner').get(reverse('shark:briefing')).json()
        owner_extra_cats = {i['category'] for i in owner_data['extra_insights']}
        self.assertIn('overdue_no_contact', owner_extra_cats)
        self.assertIn('aging_critical', owner_extra_cats)
        self.assertIn('partial_stale', owner_extra_cats)
        self.assertIn('audit_alert', owner_extra_cats)
        self.assertIn('near_tier', owner_extra_cats)
        self.assertEqual(owner_data['rbac']['role'], 'owner')
        pix_item = next(
            s for s in owner_data['setup_health']['items'] if s['id'] == 'setup-pix'
        )
        self.assertFalse(pix_item['done'])
        self.assertTrue(pix_item.get('cta_url'))

        # Manager vê alerta de auditoria, mas NÃO recebe CTA owner-only de configurar PIX
        mgr_data = self._login_as('shark3_manager').get(reverse('shark:briefing')).json()
        mgr_extra_cats = {i['category'] for i in mgr_data['extra_insights']}
        self.assertIn('audit_alert', mgr_extra_cats)
        mgr_pix = next(s for s in mgr_data['setup_health']['items'] if s['id'] == 'setup-pix')
        self.assertIsNone(mgr_pix.get('cta_url'))

        # Operador e Viewer NÃO veem alerta de auditoria, recent_reversals_count nem CTA PIX
        op_data = self._login_as('shark3_operator').get(reverse('shark:briefing')).json()
        op_extra_cats = {i['category'] for i in op_data['extra_insights']}
        self.assertNotIn('audit_alert', op_extra_cats)
        self.assertEqual(op_data['summary']['recent_reversals_count'], 0)
        op_pix = next(s for s in op_data['setup_health']['items'] if s['id'] == 'setup-pix')
        self.assertIsNone(op_pix.get('cta_url'))

        viewer_data = self._login_as('shark3_viewer').get(reverse('shark:briefing')).json()
        viewer_extra_cats = {i['category'] for i in viewer_data['extra_insights']}
        self.assertNotIn('audit_alert', viewer_extra_cats)
        self.assertEqual(viewer_data['summary']['recent_reversals_count'], 0)
        self.assertEqual(viewer_data['rbac']['role'], 'viewer')

        # Garante que cache compartilhado não foi mutado após sanitização do viewer
        owner_again = self._login_as('shark3_owner').get(reverse('shark:briefing')).json()
        self.assertIn('audit_alert', {i['category'] for i in owner_again['extra_insights']})
        self.assertEqual(owner_again['summary']['recent_reversals_count'], 1)

    def test_v3_snooze_and_reset_and_integrated_dock_markup(self):
        today = date.today()
        debtor = Debtor.objects.create(company=self.company, name='Sacado Snooze')
        create_proposal(
            company=self.company,
            debtor=debtor,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('8.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        client = self._login_as('shark3_owner')

        # Verifica markup do Dock integrado, Pílula no Header, Faixa Contextual e Gaveta 3 Abas
        dash = client.get(reverse('loan-dashboard'))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, 'shark-sidebar-dock')
        self.assertContains(dash, 'shark-header-pill')
        self.assertContains(dash, 'shark-contextual-ribbon')
        self.assertContains(dash, 'shark-tab-btn-context')
        self.assertContains(dash, 'shark-tab-btn-mission')
        self.assertContains(dash, 'shark-tab-btn-health')

        briefing_1 = client.get(reverse('shark:briefing')).json()
        msg_id = briefing_1['messages'][0]['id']

        snooze_resp = client.post(
            reverse('shark:dismiss'),
            data=json.dumps({'action': 'snooze', 'message_id': msg_id, 'minutes': 120}),
            content_type='application/json',
        )
        self.assertEqual(snooze_resp.status_code, 200)
        self.assertEqual(snooze_resp.json()['snoozed_count'], 1)

        briefing_2 = client.get(reverse('shark:briefing')).json()
        self.assertEqual(briefing_2['snoozed_count'], 1)
        self.assertEqual(briefing_2['dismissed_count'], 0)
        self.assertEqual(briefing_2['messages'][0]['category'], 'calm')

        # Isolamento multi-tenant na sessão: trocar para outra carteira não herda snooze nem limpa A
        session = client.session
        session['current_company_id'] = self.other_company.id
        session.save()
        other_briefing = client.get(reverse('shark:briefing')).json()
        self.assertEqual(other_briefing['snoozed_count'], 0)
        self.assertEqual(other_briefing['dismissed_count'], 0)
        client.post(
            reverse('shark:dismiss'),
            data=json.dumps({'action': 'reset'}),
            content_type='application/json',
        )

        # Volta para empresa principal -> snooze continua preservado
        session = client.session
        session['current_company_id'] = self.company.id
        session.save()
        still_snoozed = client.get(reverse('shark:briefing')).json()
        self.assertEqual(still_snoozed['snoozed_count'], 1)

        # Payloads JSON malformados ou não-dict retornam 400 (nunca 500)
        for bad_body in ('[]', '123', '"texto"', json.dumps({'action': 'invalid'})):
            bad_resp = client.post(
                reverse('shark:dismiss'),
                data=bad_body,
                content_type='application/json',
            )
            self.assertEqual(bad_resp.status_code, 400)

        reset_resp = client.post(
            reverse('shark:dismiss'),
            data=json.dumps({'action': 'reset'}),
            content_type='application/json',
        )
        self.assertEqual(reset_resp.status_code, 200)
        self.assertEqual(reset_resp.json()['snoozed_count'], 0)
        briefing_3 = client.get(reverse('shark:briefing')).json()
        self.assertEqual(briefing_3['messages'][0]['category'], 'proposal')

    def test_v3_worst_case_all_branches_active_stays_within_6_queries(self):
        from apps.customers.services.trust_score import TrustScoreService
        from apps.loans.models import CollectionInteraction
        from apps.loans.services.collections import CollectionService
        from apps.shark.services import SharkAdvisorService

        today = date.today()
        d1 = Debtor.objects.create(
            company=self.company, name='Devedor Pior Caso', whatsapp='11988887777', trust_score=860
        )
        # 1) Atraso
        loan_ov = emit_bordero_directly(
            company=self.company,
            debtor=d1,
            user=self.owner,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=8),
        )
        # 2) Vencendo hoje
        emit_bordero_directly(
            company=self.company,
            debtor=d1,
            user=self.owner,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=20),
            first_payment_date=today,
        )
        # 3) Pedido pendente
        create_proposal(
            company=self.company,
            debtor=d1,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        # 4) Promessa quebrada + 5) Promessa vencendo hoje
        CollectionService.record_interaction(
            company=self.company,
            debtor=d1,
            payment=loan_ov.payments.first(),
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today - timedelta(days=2),
            promised_amount=Decimal('500.00'),
            user=self.owner,
        )
        CollectionService.record_interaction(
            company=self.company,
            debtor=d1,
            channel=CollectionInteraction.CHANNEL_PHONE,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today,
            promised_amount=Decimal('300.00'),
            user=self.owner,
        )
        # 6) Upgrade recente de score
        TrustScoreService.adjust_manually(d1, delta=15, reason='Ajuste teste', user=self.owner)

        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            briefing = SharkAdvisorService.build_briefing(self.company, reference_date=today)

        self.assertLessEqual(
            len(ctx), 6, msg=f'Pior caso executou {len(ctx)} queries (limite 6)'
        )
        for query in ctx.captured_queries:
            sql_up = query['sql'].upper()
            if 'COUNT(' not in sql_up and 'SUM(' not in sql_up:
                self.assertIn('LIMIT 1', sql_up, msg=f'Query sem LIMIT 1: {query["sql"]}')
        cats = {m['category'] for m in briefing['messages']}
        self.assertTrue(
            {'overdue', 'promise_broken', 'promise_today', 'proposal', 'due_today', 'rating'}
            <= cats
        )

    def test_v3_cache_invalidated_on_debtor_create_and_toggle_block(self):
        client = self._login_as('shark3_owner', company=self.other_company)

        # Carteira vazia aquece cache com onboarding setup-first-client: done=False
        before = client.get(reverse('shark:briefing')).json()
        first_client_item = next(
            s for s in before['setup_health']['items'] if s['id'] == 'setup-first-client'
        )
        self.assertFalse(first_client_item['done'])

        # Criar 1º cliente via debtor_create invalida cache imediatamente
        create_resp = client.post(
            reverse('customers:client_create'),
            {'name': 'Primeiro Sacado', 'trust_score': 685},
        )
        self.assertEqual(create_resp.status_code, 302)
        after_create = client.get(reverse('shark:briefing')).json()
        first_client_after = next(
            s for s in after_create['setup_health']['items'] if s['id'] == 'setup-first-client'
        )
        self.assertTrue(first_client_after['done'])
        self.assertIn('near_tier', {i['category'] for i in after_create['extra_insights']})

        # Bloquear cliente via debtor_toggle_block invalida cache imediatamente (sai de near_tier)
        debtor = Debtor.objects.get(company=self.other_company, name='Primeiro Sacado')
        block_resp = client.post(reverse('customers:client_toggle_block', args=(debtor.pk,)))
        self.assertEqual(block_resp.status_code, 302)
        after_block = client.get(reverse('shark:briefing')).json()
        self.assertNotIn('near_tier', {i['category'] for i in after_block['extra_insights']})


class SharkPageContextPhase2Test(TestCase):
    """Testes da Fase 2: Contexto por tela, Simulador ao vivo, Sonar e RBAC."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = User.objects.create_user(username='p2_owner', password='password123')
        self.viewer = User.objects.create_user(username='p2_viewer', password='password123')
        self.company = Company.objects.create(name='Carteira Fase 2')
        CompanyMembership.objects.create(
            user=self.owner, company=self.company, role=CompanyMembership.ROLE_OWNER
        )
        CompanyMembership.objects.create(
            user=self.viewer, company=self.company, role=CompanyMembership.ROLE_VIEWER
        )

    def _login_as(self, username: str) -> Client:
        client = Client()
        client.login(username=username, password='password123')
        session = client.session
        session['current_company_id'] = self.company.id
        session.save()
        return client

    def _extract_json_script(self, response, script_id: str) -> dict:
        import re

        html = response.content.decode('utf-8')
        match = re.search(
            rf'<script id="{re.escape(script_id)}" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match, msg=f'Script #{script_id} não encontrado na resposta.')
        return json.loads(match.group(1))

    def test_dashboard_client_and_loan_detail_contexts_and_rbac(self):
        from apps.loans.models import LoanGuarantor

        today = date.today()
        debtor = Debtor.objects.create(
            company=self.company,
            name='Sacado Risco F2',
            whatsapp='11999990000',
            trust_score=670,
            credit_limit=Decimal('1000.00'),
        )
        loan_ov = emit_bordero_directly(
            company=self.company,
            debtor=debtor,
            user=self.owner,
            amount_borrowed=Decimal('900.00'),
            interest_rate=Decimal('10.00'),
            num_installments=2,
            loan_date=today - timedelta(days=50),
            first_payment_date=today - timedelta(days=20),
        )
        LoanGuarantor.objects.create(loan=loan_ov, name='Avalista Teste')
        create_proposal(
            company=self.company,
            debtor=debtor,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('8.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            allow_credit_limit_override=True,
        )

        owner_client = self._login_as('p2_owner')
        viewer_client = self._login_as('p2_viewer')

        # 1) Dashboard: Owner recebe CTA de cobrança + Sonar; Viewer não recebe CTA write
        dash_owner = owner_client.get(reverse('loan-dashboard'))
        self.assertEqual(dash_owner.status_code, 200)
        self.assertContains(dash_owner, 'data-shark-target="dash-overdue-kpi"')
        self.assertContains(dash_owner, 'data-shark-target="dash-proposals-section"')
        dash_ctx = self._extract_json_script(dash_owner, 'shark-page-context')
        self.assertEqual(dash_ctx['mood'], 'angry')
        self.assertEqual(dash_ctx['sonar_default']['target'], 'dash-overdue-kpi')
        self.assertEqual(dash_ctx['ribbon_cta_label'], 'Atacar cobrança')

        dash_viewer = viewer_client.get(reverse('loan-dashboard'))
        dash_viewer_ctx = self._extract_json_script(dash_viewer, 'shark-page-context')
        self.assertEqual(dash_viewer_ctx['ribbon_cta_label'], '')
        self.assertEqual(dash_viewer_ctx['ribbon_action']['type'], 'sonar')

        # 2) Client Detail: detecta atraso, limite alto, KYC pendente e quase subindo de faixa
        cd_resp = owner_client.get(reverse('customers:client_detail', args=(debtor.pk,)))
        self.assertEqual(cd_resp.status_code, 200)
        self.assertContains(cd_resp, 'data-shark-target="client-kyc-card"')
        self.assertContains(cd_resp, 'data-shark-target="client-limit-card"')
        self.assertContains(cd_resp, 'data-shark-target="client-score-card"')
        cd_ctx = self._extract_json_script(cd_resp, 'shark-page-context')
        cd_badges = {i['badge'] for i in cd_ctx['insights']}
        self.assertIn('Em Atraso', cd_badges)
        self.assertIn('Limite de Crédito', cd_badges)
        self.assertIn('Auditoria KYC', cd_badges)

        # 3) Loan Detail: recomenda Renegociação + Avalista + Portal (Viewer sem brd-reneg-btn)
        ld_owner = owner_client.get(reverse('loan-detail', args=(loan_ov.pk,)))
        self.assertEqual(ld_owner.status_code, 200)
        self.assertContains(ld_owner, 'data-shark-target="brd-reneg-btn"')
        self.assertContains(ld_owner, 'data-shark-target="brd-portal-card"')
        self.assertContains(ld_owner, 'data-shark-target="brd-guarantor-card"')
        ld_ctx = self._extract_json_script(ld_owner, 'shark-page-context')
        self.assertEqual(ld_ctx['sonar_default']['target'], 'brd-reneg-btn')
        ld_badges = {i['badge'] for i in ld_ctx['insights']}
        self.assertIn('Ação Recomendada', ld_badges)
        self.assertIn('Garantia Ativa', ld_badges)
        self.assertIn('Portal do Sacado', ld_badges)

        ld_viewer = viewer_client.get(reverse('loan-detail', args=(loan_ov.pk,)))
        ld_viewer_ctx = self._extract_json_script(ld_viewer, 'shark-page-context')
        reneg_insight = next(
            i for i in ld_viewer_ctx['insights'] if i['badge'] == 'Ação Recomendada'
        )
        self.assertEqual(reneg_insight['cta_url'], '')
        self.assertEqual(reneg_insight['sonar_target'], '')
        self.assertIsNone(ld_viewer_ctx['ribbon_action'])

    def test_live_simulator_and_proposal_review_contexts(self):
        from apps.customers.models import CompanyBonusPolicy

        today = date.today()
        policy = CompanyBonusPolicy.get_or_create_for_company(self.company)
        policy.is_enabled = True
        policy.save(update_fields=['is_enabled', 'updated_at'])
        vip = Debtor.objects.create(
            company=self.company,
            name='Mariana VIP F2',
            whatsapp='11977771111',
            trust_score=900,
            credit_limit=Decimal('1000.00'),
        )
        risky = Debtor.objects.create(
            company=self.company,
            name='Carlos Risco F2',
            whatsapp='11966661111',
            trust_score=420,
            credit_limit=Decimal('2000.00'),
        )
        blocked = Debtor.objects.create(
            company=self.company,
            name='Bloqueado F2',
            trust_score=500,
            is_blocked=True,
        )
        owner_client = self._login_as('p2_owner')

        # 1) VIP dentro do limite -> celebrating + Bônus VIP
        sim_vip = owner_client.post(
            reverse('loan-simulate'),
            {
                'debtor': str(vip.pk),
                'amount_borrowed': '500,00',
                'interest_rate': '10,00',
                'num_installments': '2',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
            },
        )
        self.assertEqual(sim_vip.status_code, 200)
        vip_ctx = self._extract_json_script(sim_vip, 'shark-sim-context')
        self.assertEqual(vip_ctx['mood'], 'celebrating')
        self.assertEqual(vip_ctx['ribbon_tag'], 'Operação Ouro')

        # 2) VIP excedendo limite -> angry + ação 1-clique set_input ajustando p/ 1.000,00
        sim_exceed = owner_client.post(
            reverse('loan-simulate'),
            {
                'debtor': str(vip.pk),
                'amount_borrowed': '1.500,00',
                'interest_rate': '10,00',
                'num_installments': '2',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
            },
        )
        exceed_ctx = self._extract_json_script(sim_exceed, 'shark-sim-context')
        self.assertEqual(exceed_ctx['mood'], 'angry')
        self.assertEqual(exceed_ctx['ribbon_tag'], 'Limite Excedido')
        self.assertEqual(exceed_ctx['ribbon_action']['type'], 'set_input')
        self.assertEqual(exceed_ctx['ribbon_action']['value'], '1.000,00')

        # 3) Score baixo (< 500) sem avalista -> Sonar sim-guarantor-box + Sem KYC (>= 1000)
        sim_risky = owner_client.post(
            reverse('loan-simulate'),
            {
                'debtor': str(risky.pk),
                'amount_borrowed': '1.200,00',
                'interest_rate': '12,00',
                'num_installments': '3',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
            },
        )
        risky_ctx = self._extract_json_script(sim_risky, 'shark-sim-context')
        self.assertEqual(risky_ctx['sonar_default']['target'], 'sim-guarantor-box')
        risky_badges = {i['badge'] for i in risky_ctx['insights']}
        self.assertIn('Garantia Recomendada', risky_badges)
        self.assertIn('Sem KYC', risky_badges)

        # Com avalista preenchido -> deixa de pedir garantia
        sim_risky_guar = owner_client.post(
            reverse('loan-simulate'),
            {
                'debtor': str(risky.pk),
                'amount_borrowed': '800,00',
                'interest_rate': '12,00',
                'num_installments': '2',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'guarantor-name': 'Fiador Presente',
            },
        )
        guar_ctx = self._extract_json_script(sim_risky_guar, 'shark-sim-context')
        self.assertIsNone(guar_ctx['sonar_default'])

        # 4) Cliente bloqueado -> angry + Bloqueio
        sim_blk = owner_client.post(
            reverse('loan-simulate'),
            {
                'debtor': str(blocked.pk),
                'amount_borrowed': '300,00',
                'interest_rate': '10,00',
                'num_installments': '1',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
            },
        )
        blk_ctx = self._extract_json_script(sim_blk, 'shark-sim-context')
        self.assertEqual(blk_ctx['mood'], 'angry')
        self.assertEqual(blk_ctx['ribbon_tag'], 'Cliente Bloqueado')

        # 5) Proposal review renderiza #shark-sim-context inicial + sim-guarantor-box no DOM
        prop = create_proposal(
            company=self.company,
            debtor=risky,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('10.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        pr_resp = owner_client.get(reverse('proposal-review', args=(prop.pk,)))
        self.assertEqual(pr_resp.status_code, 200)
        self.assertContains(pr_resp, 'data-shark-target="sim-guarantor-box"')
        pr_ctx = self._extract_json_script(pr_resp, 'shark-sim-context')
        self.assertEqual(pr_ctx['chip'], 'Análise')
        self.assertEqual(pr_ctx['sonar_default']['target'], 'sim-guarantor-box')

    def test_promissory_reports_and_calendar_page_contexts(self):
        today = date.today()
        debtor = Debtor.objects.create(company=self.company, name='Sacado Relatórios F2')
        emit_bordero_directly(
            company=self.company,
            debtor=debtor,
            user=self.owner,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        # Vencimento no mês atual para aparecer no calendário
        peak_day = today.replace(day=min(28, max(1, today.day)))
        emit_bordero_directly(
            company=self.company,
            debtor=debtor,
            user=self.owner,
            amount_borrowed=Decimal('800.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today - timedelta(days=10),
            first_payment_date=peak_day,
        )
        owner_client = self._login_as('p2_owner')

        # Promissory List
        pl_resp = owner_client.get(f"{reverse('promissory-list')}?tab=open")
        self.assertEqual(pl_resp.status_code, 200)
        self.assertContains(pl_resp, 'data-shark-target="promissory-batch-bar"')
        pl_ctx = self._extract_json_script(pl_resp, 'shark-page-context')
        self.assertEqual(pl_ctx['chip'], 'Promissórias')
        self.assertEqual(pl_ctx['mood'], 'angry')

        # Reports Center
        rep_resp = owner_client.get(reverse('reports-center'))
        self.assertEqual(rep_resp.status_code, 200)
        self.assertContains(rep_resp, 'data-shark-target="aging-bucket-8_30"')
        self.assertContains(rep_resp, 'data-shark-target="reports-dre-section"')
        rep_ctx = self._extract_json_script(rep_resp, 'shark-page-context')
        self.assertEqual(rep_ctx['sonar_default']['target'], 'aging-bucket-8_30')
        self.assertEqual(rep_ctx['ribbon_action']['type'], 'sonar')

        # Due Calendar
        cal_resp = owner_client.get(reverse('due-calendar'))
        self.assertEqual(cal_resp.status_code, 200)
        cal_ctx = self._extract_json_script(cal_resp, 'shark-page-context')
        self.assertEqual(cal_ctx['chip'], 'Calendário')
        self.assertTrue(cal_ctx['sonar_default']['target'].startswith('cal-day-'))
        self.assertContains(cal_resp, f'data-shark-target="{cal_ctx["sonar_default"]["target"]}"')
        self.assertEqual(cal_ctx['ribbon_action']['type'], 'sonar')

    def test_operator_viewer_copy_multitenant_simulate_and_loan_detail_budget(self):
        today = date.today()
        operator = User.objects.create_user(username='p2_operator', password='password123')
        CompanyMembership.objects.create(
            user=operator, company=self.company, role=CompanyMembership.ROLE_OPERATOR
        )
        other_company = Company.objects.create(name='Carteira Isolada F2')
        foreign_debtor = Debtor.objects.create(
            company=other_company,
            name='Sacado Secreto Outra Carteira',
            trust_score=350,
            credit_limit=Decimal('500.00'),
        )
        debtor = Debtor.objects.create(
            company=self.company,
            name='Sacado RBAC F2',
            whatsapp='',
            trust_score=750,
        )
        loan_ov = emit_bordero_directly(
            company=self.company,
            debtor=debtor,
            user=self.owner,
            amount_borrowed=Decimal('1200.00'),
            interest_rate=Decimal('10.00'),
            num_installments=2,
            loan_date=today - timedelta(days=50),
            first_payment_date=today - timedelta(days=20),
        )

        # 1) Isolamento multi-tenant em loan_simulate (não vaza sacado de outra empresa)
        owner_client = self._login_as('p2_owner')
        sim_foreign = owner_client.post(
            reverse('loan-simulate'),
            {
                'debtor': str(foreign_debtor.pk),
                'amount_borrowed': '600,00',
                'interest_rate': '10,00',
                'num_installments': '2',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
            },
        )
        self.assertEqual(sim_foreign.status_code, 200)
        self.assertNotContains(sim_foreign, 'Sacado Secreto Outra Carteira')
        foreign_ctx = self._extract_json_script(sim_foreign, 'shark-sim-context')
        self.assertEqual(foreign_ctx['subtitle'], 'Copiloto de Crédito ao Vivo')

        # 2) Operator em client_detail e loan_detail (pode completar ficha, não renegocia)
        op_client = self._login_as('p2_operator')
        op_cd = op_client.get(reverse('customers:client_detail', args=(debtor.pk,)))
        op_cd_ctx = self._extract_json_script(op_cd, 'shark-page-context')
        wa_ins = next(i for i in op_cd_ctx['insights'] if i['badge'] == 'Higiene Cadastral')
        self.assertEqual(wa_ins['cta_label'], 'Completar ficha')

        op_ld = op_client.get(reverse('loan-detail', args=(loan_ov.pk,)))
        op_ld_ctx = self._extract_json_script(op_ld, 'shark-page-context')
        reneg_ins = next(i for i in op_ld_ctx['insights'] if i['badge'] == 'Ação Recomendada')
        self.assertEqual(reneg_ins['cta_url'], '')
        self.assertEqual(reneg_ins['sonar_target'], '')

        # 3) Viewer copy coerente em client_detail e promissory_list (não orienta ações de escrita)
        viewer_client = self._login_as('p2_viewer')
        vw_cd = viewer_client.get(reverse('customers:client_detail', args=(debtor.pk,)))
        vw_cd_ctx = self._extract_json_script(vw_cd, 'shark-page-context')
        kyc_ins = next(i for i in vw_cd_ctx['insights'] if i['badge'] == 'Auditoria KYC')
        self.assertNotIn('Anexe RG/CNH', kyc_ins['body'])

        vw_pl = viewer_client.get(f"{reverse('promissory-list')}?tab=overdue")
        vw_pl_ctx = self._extract_json_script(vw_pl, 'shark-page-context')
        self.assertNotIn('baixa em lote', vw_pl_ctx['dock_headline'].lower())

        # 4) Orçamento SQL em LoanDetailView com parcelas vencidas (sem queries N+1 extras)
        with CaptureQueriesContext(connection) as ctx:
            ld_resp = owner_client.get(reverse('loan-detail', args=(loan_ov.pk,)))
        self.assertEqual(ld_resp.status_code, 200)
        self.assertLessEqual(
            len(ctx), 14, msg=f'LoanDetailView executou {len(ctx)} queries com atrasos'
        )

        # 5) Viewer em loan_detail vencido: Apontar mira brd-payments-section (nunca Portal)
        vw_ld = viewer_client.get(reverse('loan-detail', args=(loan_ov.pk,)))
        self.assertContains(vw_ld, 'data-shark-target="brd-payments-section"')
        vw_ld_ctx = self._extract_json_script(vw_ld, 'shark-page-context')
        self.assertEqual(vw_ld_ctx['sonar_default']['target'], 'brd-payments-section')
        self.assertNotIn('Portal do Sacado', {i['badge'] for i in vw_ld_ctx['insights']})

    def test_simulator_invalid_inputs_preserve_credit_limit_and_never_say_ok(self):
        from apps.customers.models import CompanyBonusPolicy

        today = date.today()
        policy = CompanyBonusPolicy.get_or_create_for_company(self.company)
        policy.is_enabled = True
        policy.save(update_fields=['is_enabled', 'updated_at'])

        vip = Debtor.objects.create(
            company=self.company,
            name='VIP Validacao F2',
            trust_score=900,
            credit_limit=Decimal('1000.00'),
        )
        owner_client = self._login_as('p2_owner')

        # 1) Taxa inválida ("abc" / "NaN") com valor excedendo teto ainda detecta Limite Excedido
        #    e NÃO retorna "Parâmetros OK" nem "simulação OK"
        for bad_rate in ('abc', 'NaN'):
            resp = owner_client.post(
                reverse('loan-simulate'),
                {
                    'debtor': str(vip.pk),
                    'amount_borrowed': '1.500,00',
                    'interest_rate': bad_rate,
                    'num_installments': '2',
                    'loan_date': today.isoformat(),
                    'first_payment_date': (today + timedelta(days=30)).isoformat(),
                },
            )
            self.assertEqual(resp.status_code, 200)
            ctx = self._extract_json_script(resp, 'shark-sim-context')
            badges = {i['badge'] for i in ctx['insights']}
            self.assertIn('Limite Excedido', badges)
            self.assertIn('Ajuste de Parâmetros', badges)
            self.assertNotIn('Parâmetros OK', badges)
            self.assertEqual(ctx['mood'], 'angry')

        # 2) Valor vazio ou negativo em cliente VIP NÃO celebra Operação Ouro nem diz simulação OK
        for bad_amount in ('', '-500,00', 'NaN'):
            resp = owner_client.post(
                reverse('loan-simulate'),
                {
                    'debtor': str(vip.pk),
                    'amount_borrowed': bad_amount,
                    'interest_rate': '8,00',
                    'num_installments': '2',
                    'loan_date': today.isoformat(),
                    'first_payment_date': (today + timedelta(days=30)).isoformat(),
                },
            )
            self.assertEqual(resp.status_code, 200)
            ctx = self._extract_json_script(resp, 'shark-sim-context')
            self.assertNotEqual(ctx['mood'], 'celebrating')
            self.assertNotEqual(ctx['ribbon_tag'], 'Operação Ouro')
            self.assertNotIn('simulação OK', ctx['dock_headline'])
            self.assertIn('Ajuste de Parâmetros', {i['badge'] for i in ctx['insights']})


class SharkPhase3GuidedQueueAndGuidesTest(TestCase):
    """Testes da Fase 3: Modo Guia de Fila (Cobrança) e Guias Interativos Cross-Page."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = User.objects.create_user(username='p3_owner', password='password123')
        self.manager = User.objects.create_user(username='p3_manager', password='password123')
        self.operator = User.objects.create_user(username='p3_operator', password='password123')
        self.viewer = User.objects.create_user(username='p3_viewer', password='password123')
        self.company = Company.objects.create(name='Carteira Fase 3')
        CompanyMembership.objects.create(
            user=self.owner, company=self.company, role=CompanyMembership.ROLE_OWNER
        )
        CompanyMembership.objects.create(
            user=self.manager, company=self.company, role=CompanyMembership.ROLE_MANAGER
        )
        CompanyMembership.objects.create(
            user=self.operator, company=self.company, role=CompanyMembership.ROLE_OPERATOR
        )
        CompanyMembership.objects.create(
            user=self.viewer, company=self.company, role=CompanyMembership.ROLE_VIEWER
        )

    def _login_as(self, username: str) -> Client:
        client = Client()
        client.login(username=username, password='password123')
        session = client.session
        session['current_company_id'] = self.company.id
        session.save()
        return client

    def _extract_json_script(self, response, script_id: str):
        import re

        html = response.content.decode('utf-8')
        match = re.search(
            rf'<script id="{re.escape(script_id)}" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match, msg=f'Script #{script_id} não encontrado na resposta.')
        return json.loads(match.group(1))

    def test_collection_center_guided_queue_priority_tabs_and_rbac(self):
        from apps.loans.models import CollectionInteraction
        from apps.loans.services.collections import CollectionService

        today = date.today()
        d_broken = Debtor.objects.create(
            company=self.company, name='Sacado Promessa Quebrada', whatsapp='11999991111'
        )
        d_overdue = Debtor.objects.create(
            company=self.company, name='Sacado Atraso Sem Contato', whatsapp=''
        )
        d_today = Debtor.objects.create(
            company=self.company, name='Sacado Vence Hoje', whatsapp='11999992222'
        )

        loan_bp = emit_bordero_directly(
            company=self.company,
            debtor=d_broken,
            user=self.owner,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        CollectionService.record_interaction(
            company=self.company,
            debtor=d_broken,
            payment=loan_bp.payments.first(),
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today - timedelta(days=2),
            promised_amount=Decimal('550.00'),
            user=self.owner,
        )
        emit_bordero_directly(
            company=self.company,
            debtor=d_overdue,
            user=self.owner,
            amount_borrowed=Decimal('800.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=15),
        )
        emit_bordero_directly(
            company=self.company,
            debtor=d_today,
            user=self.owner,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=20),
            first_payment_date=today,
        )

        # 1) Owner/Operator veem Modo Guia em ordem estrita de prioridade (0 SQL extra)
        owner_client = self._login_as('p3_owner')
        resp = owner_client.get(reverse('collection-center'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'data-shark-target="collection-guided-card"')
        self.assertContains(resp, 'data-shark-target="collection-kpis"')

        targets = self._extract_json_script(resp, 'shark-guided-queue-data')
        self.assertEqual(len(targets), 3)
        self.assertEqual(targets[0]['priority_label'], 'Promessa Quebrada')
        self.assertEqual(targets[0]['debtor_name'], 'Sacado Promessa Quebrada')
        self.assertTrue(targets[0]['has_whatsapp'])
        self.assertEqual(targets[1]['priority_label'], 'Atraso sem Contato')
        self.assertFalse(targets[1]['has_whatsapp'])
        self.assertEqual(targets[2]['priority_label'], 'Vence Hoje')

        page_ctx = self._extract_json_script(resp, 'shark-page-context')
        self.assertEqual(page_ctx['chip'], 'Cobrança')
        self.assertEqual(page_ctx['ribbon_text'], '')
        self.assertEqual(page_ctx['sonar_default']['target'], 'collection-guided-card')

        # 2) Filtro por aba escopa a fila guiada; abas history/scheduled ocultam Modo Guia
        overdue_resp = owner_client.get(f"{reverse('collection-center')}?tab=overdue")
        overdue_targets = self._extract_json_script(overdue_resp, 'shark-guided-queue-data')
        self.assertEqual(len(overdue_targets), 1)
        self.assertEqual(overdue_targets[0]['debtor_name'], 'Sacado Atraso Sem Contato')

        hist_resp = owner_client.get(f"{reverse('collection-center')}?tab=history")
        self.assertNotContains(hist_resp, 'shark-guided-queue-data')

        # 3) Viewer NÃO vê Modo Guia nem ações de escrita; sonar aponta para collection-kpis
        viewer_client = self._login_as('p3_viewer')
        vw_resp = viewer_client.get(reverse('collection-center'))
        self.assertEqual(vw_resp.status_code, 200)
        self.assertNotContains(vw_resp, 'shark-guided-queue-data')
        self.assertNotContains(vw_resp, 'data-shark-target="collection-guided-card"')
        vw_ctx = self._extract_json_script(vw_resp, 'shark-page-context')
        self.assertEqual(vw_ctx['sonar_default']['target'], 'collection-kpis')

    def test_interactive_guides_rbac_and_destination_sonar_targets(self):
        # Owner: todos os 5 guias acessíveis (0 HTTP 403)
        owner_client = self._login_as('p3_owner')
        owner_data = owner_client.get(reverse('shark:briefing')).json()
        owner_guides = owner_data['setup_health']['guides']
        self.assertEqual(
            [g['id'] for g in owner_guides],
            ['pix', 'collection_guide', 'simulator', 'aging', 'calendar'],
        )
        expected_targets = {
            'pix': 'data-shark-target="company-pix-fieldset"',
            'collection_guide': 'data-shark-target="collection-kpis"',
            'simulator': 'data-shark-target="sim-preview-card"',
            'aging': 'data-shark-target="reports-aging-section"',
            'calendar': 'data-shark-target="calendar-grid-section"',
        }
        for guide in owner_guides:
            dest = owner_client.get(guide['cta_url'])
            self.assertEqual(
                dest.status_code, 200, msg=f"Guia {guide['id']} falhou para Owner"
            )
            self.assertContains(dest, expected_targets[guide['id']])

        # Manager: 4 guias (sem PIX) e todos HTTP 200
        mgr_client = self._login_as('p3_manager')
        mgr_guides = mgr_client.get(reverse('shark:briefing')).json()['setup_health']['guides']
        self.assertEqual(
            [g['id'] for g in mgr_guides],
            ['collection_guide', 'simulator', 'aging', 'calendar'],
        )
        for guide in mgr_guides:
            self.assertEqual(mgr_client.get(guide['cta_url']).status_code, 200)

        # Operator: 4 guias (sem PIX; simulator usa proposal-create) e todos HTTP 200
        op_client = self._login_as('p3_operator')
        op_guides = op_client.get(reverse('shark:briefing')).json()['setup_health']['guides']
        self.assertEqual(
            [g['id'] for g in op_guides],
            ['collection_guide', 'simulator', 'aging', 'calendar'],
        )
        op_sim = next(g for g in op_guides if g['id'] == 'simulator')
        self.assertIn(reverse('proposal-create'), op_sim['cta_url'])
        for guide in op_guides:
            self.assertEqual(op_client.get(guide['cta_url']).status_code, 200)

        # Viewer: apenas 2 guias somente-leitura (aging, calendar) e todos HTTP 200
        vw_client = self._login_as('p3_viewer')
        vw_guides = vw_client.get(reverse('shark:briefing')).json()['setup_health']['guides']
        self.assertEqual([g['id'] for g in vw_guides], ['aging', 'calendar'])
        for guide in vw_guides:
            self.assertEqual(vw_client.get(guide['cta_url']).status_code, 200)

        # Cache compartilhado não mutado: Owner continua vendo os 5 guias
        owner_again = owner_client.get(reverse('shark:briefing')).json()['setup_health']['guides']
        self.assertEqual(len(owner_again), 5)

    def test_phase3_clean_next_param_zero_sql_empty_queue_operator_and_general_ptp(self):
        from apps.loans.models import CollectionInteraction
        from apps.loans.services.collections import CollectionQueueService, CollectionService
        from apps.shark.context import SharkPageContextBuilder

        today = date.today()
        owner_client = self._login_as('p3_owner')

        # 1) Fila vazia -> estado Fila Zerada, sem Modo Guia
        empty_resp = owner_client.get(reverse('collection-center'))
        self.assertEqual(empty_resp.status_code, 200)
        self.assertNotContains(empty_resp, 'shark-guided-queue-data')
        empty_ctx = self._extract_json_script(empty_resp, 'shark-page-context')
        self.assertEqual(empty_ctx['insights'][0]['badge'], 'Fila Zerada')

        # 2) Promessa geral sem payment (payment=None) + atraso para testar ?shark_guide limpo
        debtor = Debtor.objects.create(
            company=self.company, name='Sacado Promessa Geral', whatsapp='11999993333'
        )
        CollectionService.record_interaction(
            company=self.company,
            debtor=debtor,
            payment=None,
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today - timedelta(days=1),
            promised_amount=Decimal('250.00'),
            user=self.owner,
        )
        emit_bordero_directly(
            company=self.company,
            debtor=debtor,
            user=self.owner,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=12),
        )

        # 3) Zero SQL queries em SharkPageContextBuilder.for_collection_center
        queue = CollectionQueueService.build_daily_queue(self.company, reference_date=today)
        with CaptureQueriesContext(connection) as ctx:
            page_ctx, targets = SharkPageContextBuilder.for_collection_center(
                queue=queue,
                tab='all',
                can_write=True,
                today=today,
                current_full_path='/loans/cobranca/?tab=all&shark_guide=collection_guide',
            )
        self.assertEqual(len(ctx), 0, msg=f'for_collection_center executou {len(ctx)} SQL')
        self.assertEqual(targets[0]['code'], 'Promessa geral')
        self.assertEqual(targets[0]['settle_modal_url'], '')
        self.assertTrue(targets[0]['has_whatsapp'])
        self.assertNotIn('shark_guide', targets[0]['contact_modal_url'])

        # 4) GET com ?shark_guide=... nunca propaga shark_guide em next= (Cobrança/Relatórios)
        op_client = self._login_as('p3_operator')
        cc_guide = op_client.get(
            f"{reverse('collection-center')}?tab=all&shark_guide=collection_guide"
        )
        self.assertEqual(cc_guide.status_code, 200)
        self.assertContains(cc_guide, 'data-shark-target="collection-guided-card"')
        self.assertNotContains(cc_guide, 'shark_guide')

        rep_guide = op_client.get(f"{reverse('reports-center')}?aging=8_30&shark_guide=aging")
        self.assertEqual(rep_guide.status_code, 200)
        self.assertNotContains(rep_guide, 'shark_guide')

        # 5) Calendário e abas scheduled/history da Cobrança também nunca propagam shark_guide
        emit_bordero_directly(
            company=self.company,
            debtor=debtor,
            user=self.owner,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=10),
            first_payment_date=today,
        )
        CollectionService.record_interaction(
            company=self.company,
            debtor=debtor,
            payment=None,
            channel=CollectionInteraction.CHANNEL_PHONE,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today + timedelta(days=5),
            promised_amount=Decimal('400.00'),
            user=self.owner,
        )
        cal_guide = op_client.get(f"{reverse('due-calendar')}?shark_guide=calendar")
        self.assertEqual(cal_guide.status_code, 200)
        self.assertNotContains(cal_guide, 'shark_guide')

        for tab_name in ('scheduled', 'history'):
            tab_guide = op_client.get(
                f"{reverse('collection-center')}?tab={tab_name}&shark_guide=collection_guide"
            )
            self.assertEqual(tab_guide.status_code, 200)
            self.assertNotContains(tab_guide, 'shark_guide')



