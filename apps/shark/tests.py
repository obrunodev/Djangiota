import json
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse

from apps.customers.models import Debtor
from apps.loans.models import Loan
from apps.loans.services.operations import create_proposal, emit_bordero_directly
from apps.users.models import Company, CompanyMembership

User = get_user_model()


class SharkAdvisorApiTest(TestCase):
    def setUp(self):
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
