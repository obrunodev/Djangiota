from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.customers.models import Debtor
from apps.users.models import Company, CompanyMembership

from .models import Loan, LoanPayment

User = get_user_model()


class LoanSecurityAndMultiTenantTest(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(username='credor_a', password='password123')
        self.user_b = User.objects.create_user(username='credor_b', password='password123')
        self.company_a = Company.objects.create(name='Fomento A')
        self.company_b = Company.objects.create(name='Fomento B')
        CompanyMembership.objects.create(user=self.user_a, company=self.company_a, role='owner')
        CompanyMembership.objects.create(user=self.user_b, company=self.company_b, role='owner')

        self.debtor_a = Debtor.objects.create(company=self.company_a, name='Sacado A')
        self.debtor_b = Debtor.objects.create(company=self.company_b, name='Sacado B')

        today = date.today()
        self.loan_a = Loan.objects.create(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('1000.00'),
            loan_date=today,
            due_date=today + timedelta(days=60),
            interest_rate=Decimal('10.00'),
            num_installments=2,
            first_payment_date=today + timedelta(days=30),
        )
        LoanPayment.objects.create(
            loan=self.loan_a,
            installment_number=1,
            amount=self.loan_a.installment_amount,
            due_date=today + timedelta(days=30),
            status='pending',
        )

        self.loan_b = Loan.objects.create(
            company=self.company_b,
            debtor=self.debtor_b,
            amount_borrowed=Decimal('2000.00'),
            loan_date=today,
            due_date=today + timedelta(days=60),
            interest_rate=Decimal('12.00'),
            num_installments=2,
            first_payment_date=today + timedelta(days=30),
        )
        self.client = Client()

    def test_anonymous_cannot_access_dashboard_or_payment(self):
        for url in (
            reverse('loan-dashboard'),
            reverse('loan-list'),
            reverse('loan-detail', args=(self.loan_a.pk,)),
            reverse('loan-payment-create', args=(self.loan_a.pk,)),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse('auth:login'), response.url)

    def test_idor_blocked_for_detail_update_delete_and_payment(self):
        self.client.login(username='credor_a', password='password123')

        self.assertEqual(
            self.client.get(reverse('loan-detail', args=(self.loan_b.pk,))).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('loan-update', args=(self.loan_b.pk,))).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse('loan-delete', args=(self.loan_b.pk,))).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('loan-payment-create', args=(self.loan_b.pk,))).status_code,
            404,
        )
        self.assertTrue(Loan.objects.filter(pk=self.loan_b.pk).exists())

    def test_cannot_create_loan_for_debtor_of_another_company(self):
        self.client.login(username='credor_a', password='password123')
        today = date.today()
        response = self.client.post(
            reverse('loan-create'),
            {
                'debtor': self.debtor_b.pk,
                'amount_borrowed': '500.00',
                'loan_date': today.isoformat(),
                'due_date': (today + timedelta(days=30)).isoformat(),
                'interest_rate': '5.00',
                'num_installments': 1,
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'status': 'active',
                'notes': '',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Loan.objects.filter(company=self.company_a).count(), 1)

    def test_dashboard_and_payment_registration_work_for_own_company(self):
        self.client.login(username='credor_a', password='password123')

        dashboard_resp = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(dashboard_resp.status_code, 200)
        self.assertContains(dashboard_resp, 'Sacado A')
        self.assertNotContains(dashboard_resp, 'Sacado B')

        pay_resp = self.client.post(
            reverse('loan-payment-create', args=(self.loan_a.pk,)),
            {
                'status': 'paid',
                'paid_date': date.today().isoformat(),
                'paid_amount': str(self.loan_a.installment_amount),
                'notes': 'Pago via PIX',
            },
        )
        self.assertRedirects(pay_resp, reverse('loan-detail', args=(self.loan_a.pk,)))
        payment = self.loan_a.payments.get(installment_number=1)
        self.assertEqual(payment.status, 'paid')
        self.assertEqual(payment.paid_amount, self.loan_a.installment_amount)
