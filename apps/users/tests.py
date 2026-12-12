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

        # Perfil 'manager' NÃO pode alterar PIX da carteira (owner only)
        manager_user = User.objects.create_user(username='pix_manager', password='password123')
        CompanyMembership.objects.create(
            user=manager_user, company=self.company_a, role=CompanyMembership.ROLE_MANAGER
        )
        self.client.login(username='pix_manager', password='password123')
        resp_manager = self.client.post(
            edit_url,
            {
                'name': 'Carteira Pix A',
                'pix_key_type': Company.PIX_KEY_EMAIL,
                'pix_key': 'financeiro@carteira.com.br',
            },
        )
        self.assertEqual(resp_manager.status_code, 403)
        self.company_a.refresh_from_db()
        self.assertFalse(self.company_a.has_pix_configured)

        # Proprietário ('owner') tem permissão de editar PIX da carteira
        self.client.login(username='pix_owner', password='password123')
        resp_owner = self.client.post(
            edit_url,
            {
                'name': 'Carteira Pix A',
                'pix_key_type': Company.PIX_KEY_EMAIL,
                'pix_key': 'financeiro@carteira.com.br',
            },
        )
        self.assertRedirects(resp_owner, reverse('users:company_list'))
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


class RbacPermissionsMatrixTest(TestCase):
    def setUp(self):
        from datetime import date, timedelta
        from decimal import Decimal

        from apps.customers.models import Debtor
        from apps.loans.services.operations import create_proposal, emit_bordero_directly
        from apps.loans.services.payments import PromissoryPaymentService

        self.company_a = Company.objects.create(name='Carteira RBAC A')
        self.company_b = Company.objects.create(name='Carteira RBAC B')

        self.owner = User.objects.create_user(username='rbac_owner', password='password123')
        self.manager = User.objects.create_user(username='rbac_manager', password='password123')
        self.operator = User.objects.create_user(username='rbac_operator', password='password123')
        self.viewer = User.objects.create_user(username='rbac_viewer', password='password123')
        self.outsider = User.objects.create_user(username='rbac_outsider', password='password123')

        CompanyMembership.objects.create(
            user=self.owner, company=self.company_a, role=CompanyMembership.ROLE_OWNER
        )
        CompanyMembership.objects.create(
            user=self.manager, company=self.company_a, role=CompanyMembership.ROLE_MANAGER
        )
        CompanyMembership.objects.create(
            user=self.operator, company=self.company_a, role=CompanyMembership.ROLE_OPERATOR
        )
        CompanyMembership.objects.create(
            user=self.viewer, company=self.company_a, role=CompanyMembership.ROLE_VIEWER
        )
        CompanyMembership.objects.create(
            user=self.outsider, company=self.company_b, role=CompanyMembership.ROLE_OWNER
        )

        today = date.today()
        self.debtor = Debtor.objects.create(
            company=self.company_a,
            name='Sacado RBAC',
            whatsapp='11999990000',
            trust_score=600,
        )
        self.proposal = create_proposal(
            company=self.company_a,
            debtor=self.debtor,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        self.loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor,
            user=self.owner,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        payments = list(self.loan.payments.order_by('installment_number'))
        self.open_payment = payments[0]
        self.paid_payment = payments[1]
        PromissoryPaymentService.settle(
            payment=self.paid_payment,
            received_amount=self.paid_payment.amount,
            paid_date=today,
            user=self.owner,
        )

    def _login_as(self, username: str, company: Company | None = None) -> Client:
        client = Client()
        client.login(username=username, password='password123')
        session = client.session
        session['current_company_id'] = (company or self.company_a).id
        session.save()
        return client

    def test_read_endpoints_accessible_by_all_four_roles(self):
        read_urls = [
            reverse('loan-dashboard'),
            reverse('loan-list'),
            reverse('loan-detail', args=(self.loan.pk,)),
            reverse('promissory-list'),
            reverse('proposal-list'),
            reverse('customers:client_list'),
            reverse('customers:client_detail', args=(self.debtor.pk,)),
            reverse('collection-center'),
            reverse('reports-center'),
            reverse('due-calendar'),
        ]
        for username in ('rbac_owner', 'rbac_manager', 'rbac_operator', 'rbac_viewer'):
            client = self._login_as(username)
            for url in read_urls:
                resp = client.get(url)
                self.assertEqual(
                    resp.status_code, 200, msg=f'{username} falhou ao ler {url}'
                )

    def test_write_endpoints_blocked_for_viewer_and_allowed_for_operator(self):
        write_get_urls = [
            reverse('customers:client_create'),
            reverse('proposal-create'),
            reverse('promissory-settle', args=(self.open_payment.pk,)),
            reverse('collection-interaction-create'),
        ]
        viewer_client = self._login_as('rbac_viewer')
        for url in write_get_urls:
            resp = viewer_client.get(url)
            self.assertEqual(resp.status_code, 403, msg=f'viewer deveria receber 403 em {url}')
        wa_url = reverse('promissory-whatsapp', args=(self.open_payment.pk,))
        self.assertEqual(viewer_client.get(wa_url).status_code, 403)
        # Confirma template 403 amigável
        resp_403 = viewer_client.get(reverse('customers:client_create'))
        self.assertContains(resp_403, 'Acesso restrito', status_code=403)

        operator_client = self._login_as('rbac_operator')
        for url in write_get_urls:
            resp = operator_client.get(url)
            self.assertEqual(resp.status_code, 200, msg=f'operator deveria acessar {url}')
        self.assertEqual(
            operator_client.get(
                reverse('promissory-whatsapp', args=(self.open_payment.pk,))
            ).status_code,
            302,
        )

    def test_manage_endpoints_blocked_for_operator_and_viewer_but_allowed_for_manager(self):
        manage_get_urls = [
            reverse('proposal-review', args=(self.proposal.pk,)),
            reverse('loan-create'),
            reverse('loan-update', args=(self.loan.pk,)),
            reverse('loan-delete', args=(self.proposal.pk,)),
            reverse('bordero-renegotiate', args=(self.loan.pk,)),
            reverse('bordero-early-payoff', args=(self.loan.pk,)),
            reverse('customers:client_delete', args=(self.debtor.pk,)),
            reverse('collection-templates'),
            reverse('users:audit_log_list'),
        ]
        manage_post_urls = [
            reverse('bordero-cancel', args=(self.loan.pk,)),
            reverse('promissory-reverse', args=(self.paid_payment.pk,)),
            reverse('bordero-rotate-token', args=(self.loan.pk,)),
            reverse('customers:client_adjust_score', args=(self.debtor.pk,)),
            reverse('customers:client_toggle_block', args=(self.debtor.pk,)),
        ]

        for username in ('rbac_viewer', 'rbac_operator'):
            client = self._login_as(username)
            for url in manage_get_urls:
                self.assertEqual(
                    client.get(url).status_code, 403, msg=f'{username} deveria receber 403 em {url}'
                )
            for url in manage_post_urls:
                self.assertEqual(
                    client.post(url, {}).status_code,
                    403,
                    msg=f'{username} deveria receber 403 (POST) em {url}',
                )

        manager_client = self._login_as('rbac_manager')
        for url in manage_get_urls:
            self.assertEqual(
                manager_client.get(url).status_code,
                200,
                msg=f'manager deveria acessar {url}',
            )

    def test_owner_only_endpoints_and_tenant_isolation(self):
        owner_urls = [
            reverse('customers:bonus_policy'),
            reverse('users:company_team', args=(self.company_a.pk,)),
        ]
        for username in ('rbac_viewer', 'rbac_operator', 'rbac_manager'):
            client = self._login_as(username)
            for url in owner_urls:
                self.assertEqual(
                    client.get(url).status_code,
                    403,
                    msg=f'{username} deveria receber 403 em {url}',
                )
            self.assertEqual(
                client.post(
                    reverse('users:company_invite_create', args=(self.company_a.pk,)),
                    {'role': CompanyMembership.ROLE_OPERATOR},
                ).status_code,
                403,
            )

        owner_client = self._login_as('rbac_owner')
        for url in owner_urls:
            self.assertEqual(owner_client.get(url).status_code, 200)

        # Outsider recebe 404 em endpoints de equipe de outra carteira (sem enumeração)
        outsider_client = self._login_as('rbac_outsider', company=self.company_b)
        team_url = reverse('users:company_team', args=(self.company_a.pk,))
        self.assertEqual(outsider_client.get(team_url).status_code, 404)
        self.assertEqual(
            outsider_client.post(
                reverse('users:company_invite_create', args=(self.company_a.pk,)),
                {'role': CompanyMembership.ROLE_OPERATOR},
            ).status_code,
            404,
        )

    def test_navigation_and_action_ctas_respect_role(self):
        viewer_client = self._login_as('rbac_viewer')
        viewer_dash = viewer_client.get(reverse('loan-dashboard'))
        self.assertNotContains(viewer_dash, 'Emitir borderô')
        self.assertNotContains(viewer_dash, reverse('users:audit_log_list'))
        self.assertNotContains(viewer_dash, reverse('customers:bonus_policy'))
        self.assertNotContains(
            viewer_dash, reverse('proposal-review', args=(self.proposal.pk,))
        )

        viewer_proms = viewer_client.get(reverse('promissory-list'))
        self.assertNotContains(viewer_proms, reverse('promissory-batch-settle'))
        self.assertNotContains(
            viewer_proms, reverse('promissory-settle', args=(self.open_payment.pk,))
        )

        # Operador NÃO pode burlar bloqueio de cliente via debtor_update (is_blocked removido)
        op_client = self._login_as('rbac_operator')
        op_resp = op_client.post(
            reverse('customers:client_update', args=(self.debtor.pk,)),
            {
                'name': self.debtor.name,
                'whatsapp': self.debtor.whatsapp,
                'is_blocked': 'on',
            },
        )
        self.assertRedirects(
            op_resp, reverse('customers:client_detail', args=(self.debtor.pk,))
        )
        self.debtor.refresh_from_db()
        self.assertFalse(self.debtor.is_blocked)

        # Manager PODE alterar is_blocked via debtor_update e isso grava AuditLog
        from .models import AuditLog

        manager_client = self._login_as('rbac_manager')
        mgr_resp = manager_client.post(
            reverse('customers:client_update', args=(self.debtor.pk,)),
            {
                'name': self.debtor.name,
                'whatsapp': self.debtor.whatsapp,
                'is_blocked': 'on',
            },
        )
        self.assertRedirects(
            mgr_resp, reverse('customers:client_detail', args=(self.debtor.pk,))
        )
        self.debtor.refresh_from_db()
        self.assertTrue(self.debtor.is_blocked)
        self.assertTrue(
            AuditLog.objects.filter(
                company=self.company_a,
                action=AuditLog.ACTION_DEBTOR_BLOCK_TOGGLED,
                target_id=str(self.debtor.pk),
            ).exists()
        )

        manager_dash = manager_client.get(reverse('loan-dashboard'))
        self.assertContains(manager_dash, 'Emitir borderô')
        self.assertContains(manager_dash, reverse('users:audit_log_list'))
        self.assertNotContains(manager_dash, reverse('customers:bonus_policy'))

        owner_dash = self._login_as('rbac_owner').get(reverse('loan-dashboard'))
        self.assertContains(owner_dash, reverse('users:audit_log_list'))
        self.assertContains(owner_dash, reverse('customers:bonus_policy'))
        self.assertContains(owner_dash, reverse('users:company_team', args=(self.company_a.pk,)))


class TeamAndInvitationFlowTest(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='Carteira Equipe')
        self.owner = User.objects.create_user(
            username='team_owner', email='owner@example.com', password='password123'
        )
        self.owner_membership = CompanyMembership.objects.create(
            user=self.owner, company=self.company, role=CompanyMembership.ROLE_OWNER
        )
        self.owner_client = Client()
        self.owner_client.login(username='team_owner', password='password123')

    def test_invite_create_register_accept_and_prevent_reuse(self):
        from .models import AuditLog, CompanyInvitation

        resp = self.owner_client.post(
            reverse('users:company_invite_create', args=(self.company.pk,)),
            {'email': '', 'role': CompanyMembership.ROLE_OPERATOR, 'send_email': False},
        )
        self.assertRedirects(resp, reverse('users:company_team', args=(self.company.pk,)))
        invite = CompanyInvitation.objects.get(company=self.company)
        self.assertTrue(invite.is_pending)

        accept_url = reverse('users:company_invite_accept', args=(invite.token,))

        # Visitante anônimo vê convite com cabeçalhos LGPD e link de cadastro com ?next=
        anon_client = Client()
        anon_resp = anon_client.get(accept_url)
        self.assertEqual(anon_resp.status_code, 200)
        self.assertIn('noindex', anon_resp['X-Robots-Tag'])
        self.assertIn('no-store', anon_resp['Cache-Control'])
        self.assertEqual(anon_resp['Referrer-Policy'], 'no-referrer')

        # Novo usuário se cadastra preservando ?next= e aceita o convite
        reg_resp = anon_client.post(
            reverse('auth:register'),
            {
                'first_name': 'Novo Operador',
                'username': 'novo_op',
                'email': 'novoop@example.com',
                'password1': 'SenhaForte!2026',
                'password2': 'SenhaForte!2026',
                'next': accept_url,
            },
        )
        self.assertRedirects(reg_resp, accept_url)

        post_accept = anon_client.post(accept_url)
        self.assertRedirects(post_accept, reverse('loan-dashboard'))

        invite.refresh_from_db()
        self.assertIsNotNone(invite.accepted_at)
        self.assertEqual(invite.accepted_by.username, 'novo_op')
        self.assertEqual(anon_client.session.get('current_company_id'), self.company.pk)
        membership = CompanyMembership.objects.get(
            user__username='novo_op', company=self.company
        )
        self.assertEqual(membership.role, CompanyMembership.ROLE_OPERATOR)
        self.assertTrue(
            AuditLog.objects.filter(
                company=self.company, action=AuditLog.ACTION_MEMBER_JOINED
            ).exists()
        )

        # Outro usuário NÃO pode reutilizar convite já aceito
        third_user = User.objects.create_user(username='intruso', password='password123')
        third_client = Client()
        third_client.login(username='intruso', password='password123')
        reuse_resp = third_client.post(accept_url)
        self.assertRedirects(reuse_resp, accept_url)
        self.assertFalse(
            CompanyMembership.objects.filter(user=third_user, company=self.company).exists()
        )

    def test_email_targeted_revoked_and_expired_invitations(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import CompanyInvitation

        targeted = CompanyInvitation.objects.create(
            company=self.company,
            email='alvo@example.com',
            role=CompanyMembership.ROLE_MANAGER,
            invited_by=self.owner,
        )
        wrong_user = User.objects.create_user(
            username='wrong_email', email='outro@example.com', password='password123'
        )
        right_user = User.objects.create_user(
            username='right_email', email='ALVO@EXAMPLE.COM', password='password123'
        )
        accept_url = reverse('users:company_invite_accept', args=(targeted.token,))

        # Visitante anônimo vê e-mail mascarado (LGPD), não em texto puro
        anon_get = Client().get(accept_url)
        self.assertEqual(anon_get.status_code, 200)
        self.assertNotContains(anon_get, 'alvo@example.com')
        self.assertContains(anon_get, 'a***o@example.com')

        wrong_client = Client()
        wrong_client.login(username='wrong_email', password='password123')
        wrong_client.post(accept_url)
        self.assertFalse(
            CompanyMembership.objects.filter(user=wrong_user, company=self.company).exists()
        )

        # Logout a partir do estado email_mismatch preserva next para retornar ao convite
        login_next = f"{reverse('auth:login')}?next={accept_url}"
        logout_resp = wrong_client.post(reverse('auth:logout'), {'next': login_next})
        self.assertRedirects(logout_resp, login_next, fetch_redirect_response=False)
        # Open redirect no logout é bloqueado
        wrong_client.login(username='wrong_email', password='password123')
        evil_logout = wrong_client.post(
            reverse('auth:logout'), {'next': 'https://evil.example.com/phish'}
        )
        self.assertRedirects(evil_logout, reverse('auth:login'))

        right_client = Client()
        right_client.login(username='right_email', password='password123')
        resp_ok = right_client.post(accept_url)
        self.assertRedirects(resp_ok, reverse('loan-dashboard'))
        self.assertTrue(
            CompanyMembership.objects.filter(
                user=right_user, company=self.company, role=CompanyMembership.ROLE_MANAGER
            ).exists()
        )

        # Revogação impede aceite
        rev_inv = CompanyInvitation.objects.create(
            company=self.company,
            role=CompanyMembership.ROLE_VIEWER,
            invited_by=self.owner,
        )
        self.owner_client.post(
            reverse('users:company_invite_revoke', args=(self.company.pk, rev_inv.pk))
        )
        rev_inv.refresh_from_db()
        self.assertIsNotNone(rev_inv.revoked_at)
        wrong_client.post(reverse('users:company_invite_accept', args=(rev_inv.token,)))
        self.assertFalse(
            CompanyMembership.objects.filter(user=wrong_user, company=self.company).exists()
        )

        # Expiração impede aceite
        exp_inv = CompanyInvitation.objects.create(
            company=self.company,
            role=CompanyMembership.ROLE_VIEWER,
            invited_by=self.owner,
            expires_at=timezone.now() - timedelta(minutes=5),
        )
        self.assertFalse(exp_inv.is_pending)
        wrong_client.post(reverse('users:company_invite_accept', args=(exp_inv.token,)))
        self.assertFalse(
            CompanyMembership.objects.filter(user=wrong_user, company=self.company).exists()
        )

    def test_role_change_member_removal_and_last_owner_protection(self):
        second_user = User.objects.create_user(username='segundo', password='password123')
        second_mem = CompanyMembership.objects.create(
            user=second_user, company=self.company, role=CompanyMembership.ROLE_OPERATOR
        )

        # Único proprietário NÃO pode ser rebaixado nem removido
        self.owner_client.post(
            reverse(
                'users:company_member_role_update',
                args=(self.company.pk, self.owner_membership.pk),
            ),
            {'role': CompanyMembership.ROLE_MANAGER},
        )
        self.owner_membership.refresh_from_db()
        self.assertEqual(self.owner_membership.role, CompanyMembership.ROLE_OWNER)

        self.owner_client.post(
            reverse(
                'users:company_member_remove',
                args=(self.company.pk, self.owner_membership.pk),
            )
        )
        self.assertTrue(CompanyMembership.objects.filter(pk=self.owner_membership.pk).exists())

        # ID inexistente retorna 404
        self.assertEqual(
            self.owner_client.post(
                reverse('users:company_member_role_update', args=(self.company.pk, 999999)),
                {'role': CompanyMembership.ROLE_MANAGER},
            ).status_code,
            404,
        )

        # Promove segundo usuário para owner -> agora o primeiro pode rebaixar a si mesmo sem 403
        self.owner_client.post(
            reverse(
                'users:company_member_role_update',
                args=(self.company.pk, second_mem.pk),
            ),
            {'role': CompanyMembership.ROLE_OWNER},
        )
        second_mem.refresh_from_db()
        self.assertEqual(second_mem.role, CompanyMembership.ROLE_OWNER)

        # Auto-rebaixamento de owner redireciona para company_list (evita 403 imediato)
        demote_self_resp = self.owner_client.post(
            reverse(
                'users:company_member_role_update',
                args=(self.company.pk, self.owner_membership.pk),
            ),
            {'role': CompanyMembership.ROLE_MANAGER},
        )
        self.assertRedirects(demote_self_resp, reverse('users:company_list'))
        self.owner_membership.refresh_from_db()
        self.assertEqual(self.owner_membership.role, CompanyMembership.ROLE_MANAGER)

        # Segundo owner remove o membro rebaixado normalmente
        second_client = Client()
        second_client.login(username='segundo', password='password123')
        second_client.post(
            reverse(
                'users:company_member_remove',
                args=(self.company.pk, self.owner_membership.pk),
            )
        )
        self.assertFalse(CompanyMembership.objects.filter(pk=self.owner_membership.pk).exists())


class AccountProfileAndPasswordResetTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='conta_user',
            first_name='Ana',
            last_name='Silva',
            email='ana@example.com',
            password='OldPassword!123',
        )
        self.company = Company.objects.create(name='Carteira Conta')
        CompanyMembership.objects.create(
            user=self.user, company=self.company, role=CompanyMembership.ROLE_OWNER
        )

    def test_profile_edit_and_password_change(self):
        client = Client()
        client.login(username='conta_user', password='OldPassword!123')

        resp = client.post(
            reverse('auth:profile'),
            {'first_name': 'Ana Paula', 'last_name': 'Souza', 'email': 'anapaula@example.com'},
        )
        self.assertRedirects(resp, reverse('auth:profile'))
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Ana Paula')
        self.assertEqual(self.user.email, 'anapaula@example.com')

        pwd_resp = client.post(
            reverse('auth:password_change'),
            {
                'old_password': 'OldPassword!123',
                'new_password1': 'NewPassword!456',
                'new_password2': 'NewPassword!456',
            },
        )
        self.assertRedirects(pwd_resp, reverse('auth:profile'))
        # Sessão permanece ativa após troca de senha e login novo funciona
        self.assertEqual(client.get(reverse('auth:profile')).status_code, 200)
        fresh = Client()
        self.assertFalse(fresh.login(username='conta_user', password='OldPassword!123'))
        self.assertTrue(fresh.login(username='conta_user', password='NewPassword!456'))

    def test_full_password_reset_flow_and_token_single_use(self):
        import re

        from django.core import mail

        client = Client()
        self.assertEqual(client.get(reverse('auth:password_reset')).status_code, 200)
        resp = client.post(
            reverse('auth:password_reset'),
            {'email': 'ana@example.com'},
        )
        self.assertRedirects(resp, reverse('auth:password_reset_done'))
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        match = re.search(r'(/auth/reset/[^/\s]+/[^/\s]+/)', body)
        self.assertIsNotNone(match, msg=f'Link de reset não encontrado no e-mail:\n{body}')
        reset_path = match.group(1)

        # GET do link redireciona internamente para set-password com validlink=True
        confirm_get = client.get(reset_path, follow=True)
        self.assertEqual(confirm_get.status_code, 200)
        self.assertTrue(confirm_get.context['validlink'])
        final_confirm_url = confirm_get.redirect_chain[-1][0]

        confirm_post = client.post(
            final_confirm_url,
            {
                'new_password1': 'ResetPassword!789',
                'new_password2': 'ResetPassword!789',
            },
        )
        self.assertRedirects(confirm_post, reverse('auth:password_reset_complete'))
        self.assertEqual(client.get(reverse('auth:password_reset_complete')).status_code, 200)

        fresh = Client()
        self.assertTrue(fresh.login(username='conta_user', password='ResetPassword!789'))

        # Reuso do mesmo link é rejeitado (validlink=False)
        reuse_get = client.get(reset_path, follow=True)
        self.assertEqual(reuse_get.status_code, 200)
        self.assertFalse(reuse_get.context['validlink'])


class AuditLogImmutabilityAndTrailTest(TestCase):
    def setUp(self):
        from datetime import date, timedelta
        from decimal import Decimal

        from apps.customers.models import Debtor
        from apps.loans.services.operations import create_proposal, emit_bordero_directly

        self.company_a = Company.objects.create(name='Carteira Audit A')
        self.company_b = Company.objects.create(name='Carteira Audit B')
        self.owner_a = User.objects.create_user(username='audit_owner_a', password='password123')
        self.owner_b = User.objects.create_user(username='audit_owner_b', password='password123')
        CompanyMembership.objects.create(
            user=self.owner_a, company=self.company_a, role=CompanyMembership.ROLE_OWNER
        )
        CompanyMembership.objects.create(
            user=self.owner_b, company=self.company_b, role=CompanyMembership.ROLE_OWNER
        )

        today = date.today()
        self.debtor_a = Debtor.objects.create(
            company=self.company_a, name='Cliente Audit A', trust_score=650
        )
        self.proposal_a = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        self.loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.owner_a,
            amount_borrowed=Decimal('800.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

    def test_audit_log_is_immutable(self):
        from .models import AuditLog

        entry = AuditLog.objects.create(
            company=self.company_a,
            actor=self.owner_a,
            actor_username=self.owner_a.username,
            action=AuditLog.ACTION_BORDERO_EMITTED,
            target_type='loan',
            target_id='1',
            target_label='BRD-0001',
        )
        entry.target_label = 'ADULTERADO'
        with self.assertRaises(ValueError):
            entry.save()
        with self.assertRaises(ValueError):
            entry.delete()
        with self.assertRaises(ValueError):
            AuditLog.objects.filter(pk=entry.pk).update(target_label='BULK_EDIT')
        with self.assertRaises(ValueError):
            AuditLog.objects.filter(pk=entry.pk).delete()

    def test_critical_operations_record_audit_trail_and_filters_isolate_tenants(self):
        from datetime import date

        from .models import AuditLog

        client_a = Client()
        client_a.login(username='audit_owner_a', password='password123')
        session = client_a.session
        session['current_company_id'] = self.company_a.id
        session.save()

        # 1. Ajuste de score + bloqueio
        client_a.post(
            reverse('customers:client_adjust_score', args=(self.debtor_a.pk,)),
            {'delta': 25, 'reason': 'Bom histórico'},
        )
        client_a.post(reverse('customers:client_toggle_block', args=(self.debtor_a.pk,)))
        # Desbloqueia para aprovar pedido
        client_a.post(reverse('customers:client_toggle_block', args=(self.debtor_a.pk,)))

        # 2. Aprovação de pedido
        resp_approve = client_a.post(
            reverse('proposal-review', args=(self.proposal_a.pk,)),
            {
                'action': 'approve',
                'amount_borrowed': str(self.proposal_a.amount_borrowed),
                'interest_rate': str(self.proposal_a.interest_rate),
                'interest_type': self.proposal_a.interest_type,
                'installment_frequency': self.proposal_a.installment_frequency,
                'num_installments': self.proposal_a.num_installments,
                'loan_date': self.proposal_a.loan_date.isoformat(),
                'first_payment_date': self.proposal_a.first_payment_date.isoformat(),
                'late_fee_percent': str(self.proposal_a.late_fee_percent),
                'daily_interest_percent': str(self.proposal_a.daily_interest_percent),
                'purpose': '',
                'notes': '',
            },
        )
        self.assertEqual(resp_approve.status_code, 302)

        # 2b. Edição de borderô grava before_data != after_data corretamente
        upd_resp = client_a.post(
            reverse('loan-update', args=(self.loan_a.pk,)),
            {
                'debtor': self.debtor_a.pk,
                'amount_borrowed': str(self.loan_a.amount_borrowed),
                'interest_rate': str(self.loan_a.interest_rate),
                'interest_type': self.loan_a.interest_type,
                'installment_frequency': self.loan_a.installment_frequency,
                'num_installments': self.loan_a.num_installments,
                'loan_date': self.loan_a.loan_date.isoformat(),
                'first_payment_date': self.loan_a.first_payment_date.isoformat(),
                'late_fee_percent': str(self.loan_a.late_fee_percent),
                'daily_interest_percent': str(self.loan_a.daily_interest_percent),
                'purpose': 'Capital de giro atualizado',
                'notes': '',
            },
        )
        self.assertEqual(upd_resp.status_code, 302)
        upd_log = AuditLog.objects.get(
            company=self.company_a, action=AuditLog.ACTION_BORDERO_UPDATED
        )
        self.assertEqual(upd_log.before_data.get('purpose'), '')
        self.assertEqual(upd_log.after_data.get('purpose'), 'Capital de giro atualizado')

        # 3. Baixa e estorno de promissória
        np_a = self.loan_a.payments.first()
        client_a.post(
            reverse('promissory-settle', args=(np_a.pk,)),
            {
                'received_amount': str(np_a.amount),
                'paid_date': date.today().isoformat(),
                'payment_method': 'pix',
            },
        )
        client_a.post(reverse('promissory-reverse', args=(np_a.pk,)))

        # 4. Rotação de token + cancelamento do borderô
        client_a.post(reverse('bordero-rotate-token', args=(self.loan_a.pk,)))
        client_a.post(
            reverse('bordero-cancel', args=(self.loan_a.pk,)),
            {'cancellation_reason': 'Desistência do cliente'},
        )

        # 5. Registro na empresa B NÃO pode vazar para empresa A
        AuditLog.objects.create(
            company=self.company_b,
            actor=self.owner_b,
            actor_username=self.owner_b.username,
            action=AuditLog.ACTION_COMPANY_UPDATED,
            target_type='company',
            target_id=str(self.company_b.pk),
            target_label='SEGREDO_EMPRESA_B',
        )

        recorded_actions = set(
            AuditLog.objects.filter(company=self.company_a).values_list('action', flat=True)
        )
        for expected in (
            AuditLog.ACTION_DEBTOR_SCORE_ADJUSTED,
            AuditLog.ACTION_DEBTOR_BLOCK_TOGGLED,
            AuditLog.ACTION_PROPOSAL_APPROVED,
            AuditLog.ACTION_PROMISSORY_SETTLED,
            AuditLog.ACTION_PROMISSORY_REVERSED,
            AuditLog.ACTION_BORDERO_TOKEN_ROTATED,
            AuditLog.ACTION_BORDERO_CANCELLED,
        ):
            self.assertIn(expected, recorded_actions)

        # Consulta na UI com filtros + isolamento multi-tenant
        list_resp = client_a.get(reverse('users:audit_log_list'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'audit_owner_a')
        self.assertNotContains(list_resp, 'SEGREDO_EMPRESA_B')

        filtered = client_a.get(
            reverse('users:audit_log_list'),
            {'action': AuditLog.ACTION_BORDERO_CANCELLED, 'actor': 'audit_owner_a'},
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.context['page_obj'].paginator.count, 1)
