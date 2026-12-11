from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from apps.users.models import Company, CompanyMembership

from .models import Debtor
from .validators import build_whatsapp_url, format_cpf_cnpj, validate_cpf_cnpj

User = get_user_model()


class CustomerValidatorTest(TestCase):
    def test_valid_and_invalid_cpf_cnpj(self):
        validate_cpf_cnpj('52998224725')
        validate_cpf_cnpj('529.982.247-25')
        validate_cpf_cnpj('11.222.333/0001-81')
        validate_cpf_cnpj('')

        with self.assertRaises(ValidationError):
            validate_cpf_cnpj('111.111.111-11')
        with self.assertRaises(ValidationError):
            validate_cpf_cnpj('529.982.247-20')
        with self.assertRaises(ValidationError):
            validate_cpf_cnpj('12345')

    def test_formatting_and_whatsapp_url(self):
        self.assertEqual(format_cpf_cnpj('52998224725'), '529.982.247-25')
        self.assertEqual(format_cpf_cnpj('11222333000181'), '11.222.333/0001-81')
        self.assertEqual(build_whatsapp_url('(11) 99999-8888'), 'https://wa.me/5511999998888')
        self.assertIn('?text=', build_whatsapp_url('11999998888', 'Olá teste'))


class CustomerMultiTenantAndFichaTest(TestCase):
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
            document='529.982.247-25',
            whatsapp='(11) 91111-1111',
            trust_level=Debtor.TRUST_LEVEL_HIGH,
        )
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Cliente Beta',
            document='529.982.247-25',  # Mesmo CPF permitido em outra empresa!
            whatsapp='+55 11 92222-2222',
            trust_level=Debtor.TRUST_LEVEL_LOW,
        )
        self.client = Client()

    def test_anonymous_cannot_access_customers(self):
        response = self.client.get(reverse('customers:client_list'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('auth:login'), response.url)

    def test_document_unique_within_same_company_only(self):
        self.client.login(username='credor_a', password='password123')
        resp = self.client.post(
            reverse('customers:client_create'),
            {
                'name': 'Duplicado',
                'document': '529.982.247-25',
                'whatsapp': '11988887777',
                'trust_level': 'medium',
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Já existe um cliente cadastrado com este CPF/CNPJ')

    def test_list_search_by_cpf_and_detail_ficha_and_block_toggle(self):
        self.client.login(username='credor_a', password='password123')
        response = self.client.get(reverse('customers:client_list'), {'search': '529.982'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Cliente Alpha')
        self.assertNotContains(response, 'Cliente Beta')

        detail = self.client.get(reverse('customers:client_detail', args=(self.debtor_a.pk,)))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, '529.982.247-25')
        self.assertContains(detail, 'https://wa.me/5511911111111')

        toggle = self.client.post(
            reverse('customers:client_toggle_block', args=(self.debtor_a.pk,))
        )
        self.assertRedirects(toggle, reverse('customers:client_detail', args=(self.debtor_a.pk,)))
        self.debtor_a.refresh_from_db()
        self.assertTrue(self.debtor_a.is_blocked)

    def test_cannot_access_edit_block_or_delete_other_company_customer(self):
        self.client.login(username='credor_a', password='password123')

        detail_url = reverse('customers:client_detail', args=(self.debtor_b.pk,))
        update_url = reverse('customers:client_update', args=(self.debtor_b.pk,))
        block_url = reverse('customers:client_toggle_block', args=(self.debtor_b.pk,))
        delete_url = reverse('customers:client_delete', args=(self.debtor_b.pk,))

        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(self.client.get(update_url).status_code, 404)
        self.assertEqual(self.client.post(block_url).status_code, 404)
        self.assertEqual(self.client.post(delete_url).status_code, 404)
        self.assertTrue(Debtor.objects.filter(pk=self.debtor_b.pk).exists())
