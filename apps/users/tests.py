from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from .models import Company, CompanyMembership

User = get_user_model()


class AuthenticationAndOnboardingTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(
            username='alice',
            email='alice@example.com',
            password='strong-password-123',
        )

    def test_root_redirects_unauthenticated_user_to_custom_login(self):
        response = self.client.get('/', follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.redirect_chain[-1][0].startswith(reverse('auth:login')))

    def test_custom_login_and_post_logout(self):
        response = self.client.post(
            reverse('auth:login'),
            {'username': 'alice', 'password': 'strong-password-123'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/')

        logout_response = self.client.post(reverse('auth:logout'))
        self.assertEqual(logout_response.status_code, 302)
        self.assertEqual(logout_response.url, reverse('auth:login'))

    def test_user_without_company_is_redirected_to_onboarding(self):
        self.client.login(username='alice', password='strong-password-123')
        for url_name in ('loan-dashboard', 'loan-list', 'customers:client_list'):
            response = self.client.get(reverse(url_name))
            self.assertRedirects(response, reverse('users:company_list'))

    def test_company_create_assigns_owner_and_activates_session(self):
        self.client.login(username='alice', password='strong-password-123')
        response = self.client.post(
            reverse('users:company_create'),
            {'name': 'Tubarão Fomento'},
        )
        self.assertRedirects(response, reverse('loan-dashboard'))
        company = Company.objects.get(name='Tubarão Fomento')
        membership = CompanyMembership.objects.get(user=self.user, company=company)
        self.assertEqual(membership.role, 'owner')
        self.assertEqual(self.client.session.get('current_company_id'), company.id)

    def test_company_slug_disambiguates_similar_names(self):
        first = Company.objects.create(name='Alfa & Cia')
        second = Company.objects.create(name='Alfa Cia')
        self.assertEqual(first.slug, 'alfa-cia')
        self.assertEqual(second.slug, 'alfa-cia-2')


class CompanySwitchingTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='alice', password='password')
        self.company_a = Company.objects.create(name='Alpha')
        self.company_b = Company.objects.create(name='Beta')
        self.company_other = Company.objects.create(name='Gamma')
        CompanyMembership.objects.create(user=self.user, company=self.company_a)
        CompanyMembership.objects.create(user=self.user, company=self.company_b)
        self.client = Client()
        self.client.login(username='alice', password='password')

    def test_company_list_shows_assigned_companies(self):
        response = self.client.get(reverse('users:company_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Alpha')
        self.assertContains(response, 'Beta')
        self.assertNotContains(response, 'Gamma')

    def test_switch_company_updates_session_and_honors_safe_next(self):
        response = self.client.post(
            reverse('users:switch_company', args=(self.company_b.id,)),
            {'next': reverse('loan-dashboard')},
        )
        self.assertRedirects(response, reverse('loan-dashboard'))
        self.assertEqual(self.client.session.get('current_company_id'), self.company_b.id)

    def test_switch_company_from_item_detail_falls_back_to_section_list(self):
        # Evita 404 ao trocar de empresa estando em tela de cliente/borderô específico
        resp_customer = self.client.post(
            reverse('users:switch_company', args=(self.company_b.id,)),
            {'next': reverse('customers:client_detail', args=(999,))},
        )
        self.assertRedirects(resp_customer, reverse('customers:client_list'))

        resp_bordero = self.client.post(
            reverse('users:switch_company', args=(self.company_a.id,)),
            {'next': reverse('loan-detail', args=(999,))},
        )
        self.assertRedirects(resp_bordero, reverse('loan-list'))

        resp_proposal = self.client.post(
            reverse('users:switch_company', args=(self.company_b.id,)),
            {'next': reverse('proposal-review', args=(999,))},
        )
        self.assertRedirects(resp_proposal, reverse('proposal-list'))

        resp_promissory = self.client.post(
            reverse('users:switch_company', args=(self.company_a.id,)),
            {'next': reverse('promissory-settle', args=(999,))},
        )
        self.assertRedirects(resp_promissory, reverse('promissory-list'))

    def test_switch_company_blocks_open_redirect(self):
        response = self.client.post(
            reverse('users:switch_company', args=(self.company_b.id,)),
            {'next': 'https://evil.example.com/phish'},
        )
        self.assertRedirects(response, reverse('users:company_list'))

    def test_switch_company_rejects_unassigned_company(self):
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()

        self.client.post(reverse('users:switch_company', args=(self.company_other.id,)))
        self.assertEqual(self.client.session.get('current_company_id'), self.company_a.id)

    def test_switch_company_rejects_get_method(self):
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()

        resp = self.client.get(reverse('users:switch_company', args=(self.company_b.id,)))
        self.assertEqual(resp.status_code, 405)
        self.assertEqual(self.client.session.get('current_company_id'), self.company_a.id)

    def test_current_company_context_processor(self):
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()

        response = self.client.get(reverse('users:company_list'))
        self.assertEqual(response.context['current_company'], self.company_a)


class CompanyPixConfigurationTest(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='pix_owner', password='password123')
        self.member = User.objects.create_user(username='pix_member', password='password123')
        self.outsider = User.objects.create_user(username='pix_outsider', password='password123')

        self.company_a = Company.objects.create(name='Carteira Pix A')
        self.company_b = Company.objects.create(name='Carteira Pix B')

        CompanyMembership.objects.create(user=self.owner, company=self.company_a, role='owner')
        CompanyMembership.objects.create(user=self.member, company=self.company_a, role='member')
        CompanyMembership.objects.create(user=self.outsider, company=self.company_b, role='owner')

    def test_owner_can_configure_edit_and_clear_pix_per_company(self):
        self.client.login(username='pix_owner', password='password123')
        edit_url = reverse('users:company_update', args=(self.company_a.id,))

        # Configura PIX com CPF formatado e cidade/nome com acentos
        resp = self.client.post(
            edit_url,
            {
                'name': 'Carteira Pix A',
                'pix_key_type': Company.PIX_KEY_CPF,
                'pix_key': '529.982.247-25',
                'pix_beneficiary_name': 'Crédito Tubarão & Cia Ltda Extra',
                'pix_city': 'São José dos Campos',
            },
        )
        self.assertRedirects(resp, reverse('users:company_list'))
        self.company_a.refresh_from_db()
        self.company_b.refresh_from_db()

        self.assertTrue(self.company_a.has_pix_configured)
        self.assertEqual(self.company_a.pix_key, '52998224725')
        self.assertEqual(self.company_a.formatted_pix_key, '529.982.247-25')
        self.assertEqual(self.company_a.pix_beneficiary_name, 'CREDITO TUBARAO CIA LTDA')
        self.assertEqual(self.company_a.pix_city, 'SAO JOSE DOS CA')
        # Isolamento multi-tenant: empresa B continua sem PIX
        self.assertFalse(self.company_b.has_pix_configured)

        # Configura telefone brasileiro -> normaliza para +55...
        resp_phone = self.client.post(
            edit_url,
            {
                'name': 'Carteira Pix A',
                'pix_key_type': Company.PIX_KEY_PHONE,
                'pix_key': '(11) 98765-4321',
                'pix_beneficiary_name': '',
                'pix_city': '',
            },
        )
        self.assertRedirects(resp_phone, reverse('users:company_list'))
        self.company_a.refresh_from_db()
        self.assertEqual(self.company_a.pix_key, '+5511987654321')

        # Limpar chave desativa PIX e limpa o tipo
        resp_clear = self.client.post(
            edit_url,
            {
                'name': 'Carteira Pix A',
                'pix_key_type': Company.PIX_KEY_PHONE,
                'pix_key': '',
                'pix_beneficiary_name': '',
                'pix_city': '',
            },
        )
        self.assertRedirects(resp_clear, reverse('users:company_list'))
        self.company_a.refresh_from_db()
        self.assertFalse(self.company_a.has_pix_configured)
        self.assertEqual(self.company_a.pix_key_type, '')

    def test_pix_key_validation_rejects_invalid_keys_and_missing_type(self):
        self.client.login(username='pix_owner', password='password123')
        edit_url = reverse('users:company_update', args=(self.company_a.id,))

        invalid_cases = [
            ('', '52998224725', 'pix_key_type'),
            (Company.PIX_KEY_CPF, '111.111.111-11', 'pix_key'),
            (Company.PIX_KEY_CNPJ, '12.345.678/0001-00', 'pix_key'),
            (Company.PIX_KEY_EMAIL, 'nao-e-email', 'pix_key'),
            (Company.PIX_KEY_EMAIL, 'usuario@localhost', 'pix_key'),
            (Company.PIX_KEY_PHONE, '12345', 'pix_key'),
            (Company.PIX_KEY_PHONE, '+5500999998888', 'pix_key'),
            (Company.PIX_KEY_PHONE, '+00123456789', 'pix_key'),
            (Company.PIX_KEY_EVP, 'nao-eh-uuid', 'pix_key'),
        ]
        for key_type, raw_key, error_field in invalid_cases:
            resp = self.client.post(
                edit_url,
                {
                    'name': 'Carteira Pix A',
                    'pix_key_type': key_type,
                    'pix_key': raw_key,
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn(error_field, resp.context['form'].errors)

        # Rejeita renomear para nome já usado por outra carteira
        dup_resp = self.client.post(
            edit_url,
            {'name': 'Carteira Pix B', 'pix_key_type': '', 'pix_key': ''},
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertIn('name', dup_resp.context['form'].errors)

    def test_company_update_enforces_rbac_and_tenant_isolation(self):
        edit_url = reverse('users:company_update', args=(self.company_a.id,))

        # Membro sem perfil owner/admin recebe 403
        self.client.login(username='pix_member', password='password123')
        self.assertEqual(self.client.get(edit_url).status_code, 403)
        self.assertEqual(
            self.client.post(
                edit_url,
                {
                    'name': 'Carteira Pix A',
                    'pix_key_type': Company.PIX_KEY_EMAIL,
                    'pix_key': 'ataque@evil.com',
                },
            ).status_code,
            403,
        )
        self.company_a.refresh_from_db()
        self.assertFalse(self.company_a.has_pix_configured)

        # Usuário de outra carteira recebe 404 (sem enumeração de tenants)
        self.client.login(username='pix_outsider', password='password123')
        self.assertEqual(self.client.get(edit_url).status_code, 404)
        self.assertEqual(
            self.client.post(
                edit_url,
                {'name': 'Invadida', 'pix_key_type': '', 'pix_key': ''},
            ).status_code,
            404,
        )

        # Perfil 'admin' da própria carteira tem permissão de editar
        admin_user = User.objects.create_user(username='pix_admin', password='password123')
        CompanyMembership.objects.create(user=admin_user, company=self.company_a, role='admin')
        self.client.login(username='pix_admin', password='password123')
        resp_admin = self.client.post(
            edit_url,
            {
                'name': 'Carteira Pix A',
                'pix_key_type': Company.PIX_KEY_EMAIL,
                'pix_key': 'financeiro@carteira.com.br',
            },
        )
        self.assertRedirects(resp_admin, reverse('users:company_list'))
        self.company_a.refresh_from_db()
        self.assertEqual(self.company_a.pix_key, 'financeiro@carteira.com.br')

        # CompanyAdminForm aplica a mesma validação e normalização PIX no Django Admin
        from apps.users.forms import CompanyAdminForm

        bad_admin_form = CompanyAdminForm(
            data={'name': 'Admin Test', 'slug': 'admin-test', 'pix_key': '529.982.247-25'}
        )
        self.assertFalse(bad_admin_form.is_valid())
        self.assertIn('pix_key_type', bad_admin_form.errors)

        ok_admin_form = CompanyAdminForm(
            data={
                'name': 'Admin Test',
                'slug': 'admin-test',
                'pix_key_type': Company.PIX_KEY_CPF,
                'pix_key': '529.982.247-25',
                'pix_city': 'São Paulo',
            }
        )
        self.assertTrue(ok_admin_form.is_valid())
        self.assertEqual(ok_admin_form.cleaned_data['pix_key'], '52998224725')
        self.assertEqual(ok_admin_form.cleaned_data['pix_city'], 'SAO PAULO')
