from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.users.models import Company, CompanyMembership

from .models import Debtor

User = get_user_model()


class CustomerMultiTenantTest(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(username='credor_a', password='password123')
        self.user_b = User.objects.create_user(username='credor_b', password='password123')
        self.company_a = Company.objects.create(name='Carteira A')
        self.company_b = Company.objects.create(name='Carteira B')
        CompanyMembership.objects.create(user=self.user_a, company=self.company_a, role='owner')
        CompanyMembership.objects.create(user=self.user_b, company=self.company_b, role='owner')

        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Cliente Alpha',
            whatsapp='+55 11 91111-1111',
            trust_level=Debtor.TRUST_LEVEL_HIGH,
        )
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Cliente Beta',
            whatsapp='+55 11 92222-2222',
            trust_level=Debtor.TRUST_LEVEL_LOW,
        )
        self.client = Client()

    def test_anonymous_cannot_access_customers(self):
        response = self.client.get(reverse('customers:client_list'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('auth:login'), response.url)

    def test_list_is_scoped_and_supports_filters(self):
        self.client.login(username='credor_a', password='password123')
        response = self.client.get(reverse('customers:client_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Cliente Alpha')
        self.assertNotContains(response, 'Cliente Beta')

        filtered = self.client.get(
            reverse('customers:client_list'),
            {'search': 'Alpha', 'trust_level': 'high'},
        )
        self.assertContains(filtered, 'Cliente Alpha')

        filtered_empty = self.client.get(
            reverse('customers:client_list'),
            {'trust_level': 'low'},
        )
        self.assertNotContains(filtered_empty, 'Cliente Alpha')

    def test_cannot_edit_or_delete_other_company_customer(self):
        self.client.login(username='credor_a', password='password123')

        edit_resp = self.client.get(reverse('customers:client_update', args=(self.debtor_b.pk,)))
        self.assertEqual(edit_resp.status_code, 404)

        delete_resp = self.client.post(reverse('customers:client_delete', args=(self.debtor_b.pk,)))
        self.assertEqual(delete_resp.status_code, 404)
        self.assertTrue(Debtor.objects.filter(pk=self.debtor_b.pk).exists())
