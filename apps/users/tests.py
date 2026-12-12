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
