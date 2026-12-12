from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.customers.models import CompanyBonusPolicy, Debtor
from apps.customers.services.bonus_policy import BonusPolicyService
from apps.shark.services import SharkAdvisorService
from apps.users.models import Company, CompanyMembership

from .forms import PromissorySettleForm
from .models import Loan, LoanPayment
from .services.calculator import BorderoCalculatorService, add_months
from .services.operations import (
    approve_proposal,
    cancel_bordero,
    create_proposal,
    emit_bordero_directly,
    reject_proposal,
)
from .services.payments import PromissoryPaymentService, sync_overdue_for_company
from .utils.currency_words import currency_to_words_ptbr, date_to_words_ptbr

User = get_user_model()


class CalculatorAndCurrencyWordsTest(TestCase):
    def test_calculator_fixed_percent_absorbs_rounding_cents_in_last_installment(self):
        result = BorderoCalculatorService.calculate(
            amount_borrowed=Decimal('100.00'),
            base_interest_rate=Decimal('0.00'),
            num_installments=3,
            loan_date=date(2026, 1, 31),
            first_payment_date=date(2026, 1, 31),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            installment_frequency=Loan.FREQ_MONTHLY,
        )
        self.assertEqual(result.final_amount, Decimal('100.00'))
        self.assertEqual([item.amount for item in result.schedule], [
            Decimal('33.33'),
            Decimal('33.33'),
            Decimal('33.34'),
        ])
        self.assertEqual(sum(item.amount for item in result.schedule), result.final_amount)
        # Verifica clamp de dia 31 -> 28 de fevereiro -> 31 de março
        self.assertEqual(
            [item.due_date for item in result.schedule],
            [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31)],
        )

    def test_calculator_simple_monthly_and_bonus_discount(self):
        result = BorderoCalculatorService.calculate(
            amount_borrowed=Decimal('1000.00'),
            base_interest_rate=Decimal('10.00'),
            bonus_discount_rate=Decimal('2.00'),
            num_installments=2,
            loan_date=date(2026, 3, 1),
            first_payment_date=date(2026, 3, 31),
            interest_type=Loan.INTEREST_SIMPLE_MONTHLY,
            installment_frequency=Loan.FREQ_MONTHLY,
        )
        self.assertEqual(result.effective_interest_rate, Decimal('8.00'))
        # 60 dias (01/03 -> 30/04) = 2 meses * 8% = 160.00
        self.assertEqual(result.total_interest, Decimal('160.00'))
        self.assertEqual(result.final_amount, Decimal('1160.00'))

    def test_calculator_rejects_invalid_inputs(self):
        with self.assertRaises(ValueError):
            BorderoCalculatorService.calculate(
                amount_borrowed=Decimal('0.00'),
                base_interest_rate=Decimal('5.00'),
                num_installments=1,
                loan_date=date(2026, 1, 1),
                first_payment_date=date(2026, 2, 1),
            )
        with self.assertRaises(ValueError):
            BorderoCalculatorService.calculate(
                amount_borrowed=Decimal('500.00'),
                base_interest_rate=Decimal('5.00'),
                num_installments=1,
                loan_date=date(2026, 2, 10),
                first_payment_date=date(2026, 2, 1),
            )

    def test_currency_and_date_to_words_ptbr(self):
        self.assertEqual(currency_to_words_ptbr(Decimal('0.00')), 'zero reais')
        self.assertEqual(currency_to_words_ptbr(Decimal('1.00')), 'um real')
        self.assertEqual(currency_to_words_ptbr(Decimal('100.00')), 'cem reais')
        self.assertEqual(
            currency_to_words_ptbr(Decimal('1250.50')),
            'mil duzentos e cinquenta reais e cinquenta centavos',
        )
        self.assertEqual(currency_to_words_ptbr(Decimal('1000000.00')), 'um milhão de reais')
        self.assertEqual(date_to_words_ptbr(date(2026, 12, 11)), '11 de dezembro de 2026')


class BorderoProposalAndPromissoryFlowTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user_a = User.objects.create_user(username='credor_a', password='password123')
        self.user_b = User.objects.create_user(username='credor_b', password='password123')
        self.company_a = Company.objects.create(name='Fomento A')
        self.company_b = Company.objects.create(name='Fomento B')
        CompanyMembership.objects.create(user=self.user_a, company=self.company_a, role='owner')
        CompanyMembership.objects.create(user=self.user_b, company=self.company_b, role='owner')

        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Sacado A',
            document='52998224725',
            whatsapp='11999990000',
            address='Rua das Flores, 100 - São Paulo/SP',
        )
        self.debtor_b = Debtor.objects.create(company=self.company_b, name='Sacado B')

        today = date.today()
        self.loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            installment_frequency=Loan.FREQ_MONTHLY,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        self.loan_b = emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('2000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            installment_frequency=Loan.FREQ_MONTHLY,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        self.client = Client()

    def test_proposal_lifecycle_approve_and_reject(self):
        today = date.today()
        proposal = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=3,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            purpose='Capital de giro',
        )
        self.assertEqual(proposal.status, Loan.STATUS_PENDING_APPROVAL)
        self.assertEqual(proposal.code, '')
        self.assertEqual(proposal.payments.count(), 0)

        approved = approve_proposal(proposal, user=self.user_a)
        self.assertEqual(approved.status, Loan.STATUS_ACTIVE)
        self.assertTrue(approved.code.startswith(f'BRD-{today.year}-'))
        self.assertEqual(approved.payments.count(), 3)
        first_np = approved.payments.order_by('installment_number').first()
        self.assertTrue(first_np.promissory_code.startswith(f'NP-{today.year}-'))
        self.assertTrue(first_np.promissory_code.endswith('-01/03'))

        proposal_2 = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('5000.00'),
            interest_rate=Decimal('8.00'),
            num_installments=5,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        rejected = reject_proposal(proposal_2, user=self.user_a, reason='Acima do limite')
        self.assertEqual(rejected.status, Loan.STATUS_REJECTED)
        self.assertEqual(rejected.rejection_reason, 'Acima do limite')

    def test_blocked_debtor_cannot_create_proposal_or_bordero(self):
        self.debtor_a.is_blocked = True
        self.debtor_a.save()
        today = date.today()
        with self.assertRaises(ValidationError):
            create_proposal(
                company=self.company_a,
                debtor=self.debtor_a,
                amount_borrowed=Decimal('300.00'),
                interest_rate=Decimal('5.00'),
                num_installments=1,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
            )

    def test_partial_and_full_settlement_reversal_and_overdue_sync(self):
        payments = list(self.loan_a.payments.order_by('installment_number'))
        np1, np2 = payments[0], payments[1]

        # Baixa parcial na NP 1
        res_partial = PromissoryPaymentService.settle(
            payment=np1,
            received_amount=Decimal('200.00'),
            paid_date=date.today(),
            payment_method=LoanPayment.METHOD_PIX,
        )
        self.assertFalse(res_partial.was_fully_paid)
        self.assertEqual(np1.status, LoanPayment.STATUS_PARTIALLY_PAID)
        self.assertEqual(np1.remaining_amount, Decimal('350.00'))

        # Quita restante da NP 1
        res_full_1 = PromissoryPaymentService.settle(
            payment=np1,
            received_amount=Decimal('350.00'),
            paid_date=date.today(),
        )
        self.assertTrue(res_full_1.was_fully_paid)
        self.assertFalse(res_full_1.loan_fully_paid)
        self.assertEqual(np1.status, LoanPayment.STATUS_PAID)

        # Simula NP 2 vencida e sincroniza atrasos
        np2.due_date = date.today() - timedelta(days=5)
        np2.save(update_fields=['due_date'])
        sync_res = sync_overdue_for_company(self.company_a)
        self.assertEqual(sync_res['updated_payments'], 1)
        np2.refresh_from_db()
        self.loan_a.refresh_from_db()
        self.assertEqual(np2.status, LoanPayment.STATUS_OVERDUE)
        self.assertEqual(self.loan_a.status, Loan.STATUS_OVERDUE)

        # Quita NP 2 -> Borderô fica automaticamente Quitado
        res_full_2 = PromissoryPaymentService.settle(
            payment=np2,
            received_amount=np2.amount,
            paid_date=date.today(),
        )
        self.assertTrue(res_full_2.loan_fully_paid)
        self.loan_a.refresh_from_db()
        self.assertEqual(self.loan_a.status, Loan.STATUS_PAID)
        self.assertEqual(self.loan_a.remaining_amount, Decimal('0.00'))

        # Estorna NP 2 -> volta para overdue e Borderô volta para overdue
        PromissoryPaymentService.reverse(payment=np2)
        np2.refresh_from_db()
        self.loan_a.refresh_from_db()
        self.assertEqual(np2.status, LoanPayment.STATUS_OVERDUE)
        self.assertEqual(self.loan_a.status, Loan.STATUS_OVERDUE)

    def test_idor_blocked_across_all_phase2_endpoints(self):
        self.client.login(username='credor_a', password='password123')
        np_b = self.loan_b.payments.first()

        for url in (
            reverse('loan-detail', args=(self.loan_b.pk,)),
            reverse('loan-update', args=(self.loan_b.pk,)),
            reverse('bordero-print', args=(self.loan_b.pk,)),
            reverse('bordero-promissories-print', args=(self.loan_b.pk,)),
            reverse('promissory-settle', args=(np_b.pk,)),
            reverse('promissory-print', args=(np_b.pk,)),
        ):
            self.assertEqual(self.client.get(url).status_code, 404, msg=f'IDOR falhou em {url}')

        self.assertEqual(
            self.client.post(reverse('promissory-reverse', args=(np_b.pk,))).status_code,
            404,
        )

    def test_htmx_simulator_promissory_list_and_print_views(self):
        self.client.login(username='credor_a', password='password123')
        today = date.today()

        sim_resp = self.client.post(
            reverse('loan-simulate'),
            {
                'debtor': self.debtor_a.pk,
                'amount_borrowed': '1.000,00',
                'interest_rate': '10,00',
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '2',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
            },
        )
        self.assertEqual(sim_resp.status_code, 200)
        self.assertContains(sim_resp, 'R$ 1.100,00')

        # Cria borderô enviando valor com máscara monetária BR (1.500,50)
        create_resp = self.client.post(
            reverse('loan-create'),
            {
                'debtor': self.debtor_a.pk,
                'amount_borrowed': '1.500,50',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '10.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '1',
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'purpose': 'Teste máscara BRL',
                'notes': '',
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        self.assertTrue(
            Loan.objects.filter(
                company=self.company_a, amount_borrowed=Decimal('1500.50')
            ).exists()
        )

        prom_list = self.client.get(reverse('promissory-list'))
        self.assertEqual(prom_list.status_code, 200)
        self.assertContains(prom_list, self.loan_a.payments.first().display_code)

        print_bordero = self.client.get(reverse('bordero-print', args=(self.loan_a.pk,)))
        self.assertEqual(print_bordero.status_code, 200)
        self.assertContains(print_bordero, self.loan_a.code)
        self.assertContains(print_bordero, 'mil e cem reais')

        np1 = self.loan_a.payments.order_by('installment_number').first()
        print_np = self.client.get(reverse('promissory-print', args=(np1.pk,)))
        self.assertEqual(print_np.status_code, 200)
        self.assertContains(print_np, 'NOTA PROMISSÓRIA')
        self.assertContains(print_np, 'quinhentos e cinquenta reais')

    def test_public_promissory_link_privacy_rotation_and_whatsapp_redirect(self):
        np1 = self.loan_a.payments.order_by('installment_number').first()
        old_token = np1.public_token
        self.assertGreaterEqual(len(old_token), 24)

        # Acesso público sem login funciona pelo token seguro e mascara dados sensíveis
        anon_client = Client()
        public_url = reverse('public-promissory-view', args=(old_token,))
        resp = anon_client.get(public_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['X-Robots-Tag'], 'noindex, nofollow, noarchive')
        self.assertContains(resp, 'NOTA PROMISSÓRIA')
        self.assertContains(resp, '***.982.247-**')
        # Não expõe CPF completo nem endereço do cliente
        self.assertNotContains(resp, '529.982.247-25')
        self.assertNotContains(resp, 'Rua das Flores')

        # Token inválido retorna 404
        invalid_url = reverse('public-promissory-view', args=('token-invalido',))
        self.assertEqual(anon_client.get(invalid_url).status_code, 404)

        # Redirecionamento WhatsApp gera mensagem humana com link seguro
        self.client.login(username='credor_a', password='password123')
        wa_resp = self.client.get(reverse('promissory-whatsapp', args=(np1.pk,)))
        self.assertEqual(wa_resp.status_code, 302)
        self.assertIn('https://wa.me/5511999990000?text=', wa_resp.url)
        self.assertIn('parcela%201%20de%202', wa_resp.url)
        self.assertIn(old_token, wa_resp.url)

        # Renovar token revoga o link anterior imediatamente
        rot_resp = self.client.post(reverse('promissory-rotate-token', args=(np1.pk,)))
        self.assertRedirects(rot_resp, reverse('loan-detail', args=(self.loan_a.pk,)))
        np1.refresh_from_db()
        self.assertNotEqual(np1.public_token, old_token)
        self.assertEqual(anon_client.get(public_url).status_code, 404)
        new_url = reverse('public-promissory-view', args=(np1.public_token,))
        self.assertEqual(anon_client.get(new_url).status_code, 200)

        # Isolamento multi-tenant no redirect WhatsApp e rotação de token
        np_b = self.loan_b.payments.first()
        self.assertEqual(
            self.client.get(reverse('promissory-whatsapp', args=(np_b.pk,))).status_code, 404
        )
        self.assertEqual(
            self.client.post(reverse('promissory-rotate-token', args=(np_b.pk,))).status_code, 404
        )

    def test_date_inputs_render_iso_format_on_edit_review_and_settle(self):
        self.client.login(username='credor_a', password='password123')
        today = timezone.localdate()
        first_due = today + timedelta(days=30)

        # 1. Edição de Borderô
        edit_resp = self.client.get(reverse('loan-update', args=(self.loan_a.pk,)))
        self.assertEqual(edit_resp.status_code, 200)
        edit_html = edit_resp.content.decode()
        self.assertIn(f'name="loan_date" value="{self.loan_a.loan_date.isoformat()}"', edit_html)
        self.assertIn(
            f'name="first_payment_date" value="{self.loan_a.first_payment_date.isoformat()}"',
            edit_html,
        )

        # 2. Análise de Pedido Pendente
        proposal = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('800.00'),
            interest_rate=Decimal('8.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=first_due,
        )
        review_resp = self.client.get(reverse('proposal-review', args=(proposal.pk,)))
        self.assertEqual(review_resp.status_code, 200)
        review_html = review_resp.content.decode()
        self.assertIn(f'name="loan_date" value="{today.isoformat()}"', review_html)
        self.assertIn(f'name="first_payment_date" value="{first_due.isoformat()}"', review_html)

        # 3. Baixa de Nota Promissória (widget com objeto date, GET e re-render em erro)
        settle_form = PromissorySettleForm(initial={'paid_date': date(2026, 3, 5)})
        self.assertIn('value="2026-03-05"', str(settle_form['paid_date']))

        np1 = self.loan_a.payments.order_by('installment_number').first()
        settle_url = reverse('promissory-settle', args=(np1.pk,))
        settle_get = self.client.get(settle_url)
        self.assertEqual(settle_get.status_code, 200)
        self.assertIn(
            f'name="paid_date" value="{today.isoformat()}"',
            settle_get.content.decode(),
        )

        custom_date = (today - timedelta(days=2)).isoformat()
        settle_err = self.client.post(
            settle_url,
            {
                'received_amount': '0,00',
                'paid_date': custom_date,
                'late_fee_amount': '0,00',
                'discount_amount': '0,00',
                'payment_method': LoanPayment.METHOD_PIX,
                'notes': '',
            },
        )
        self.assertEqual(settle_err.status_code, 200)
        self.assertIn(f'name="paid_date" value="{custom_date}"', settle_err.content.decode())

    def test_get_views_and_shark_briefing_execute_zero_writes_with_throttled_sync(self):
        cache.clear()
        self.client.login(username='credor_a', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()
        today = timezone.localdate()

        overdue_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )

        # /api/shark/briefing/ e LoanDetailView devem ser 100% somente leitura mesmo com cache frio
        with CaptureQueriesContext(connection) as shark_ctx:
            shark_resp = self.client.get(reverse('shark:briefing'))
        self.assertEqual(shark_resp.status_code, 200)
        shark_writes = [
            q['sql']
            for q in shark_ctx.captured_queries
            if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
        ]
        self.assertEqual(shark_writes, [])
        self.assertLessEqual(len(shark_ctx), 12)

        with CaptureQueriesContext(connection) as detail_ctx:
            detail_resp = self.client.get(reverse('loan-detail', args=(overdue_loan.pk,)))
        self.assertEqual(detail_resp.status_code, 200)
        detail_writes = [
            q['sql']
            for q in detail_ctx.captured_queries
            if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
        ]
        self.assertEqual(detail_writes, [])

        # Primeira visita ao dashboard aquece a janela de throttle da company_a
        self.assertEqual(self.client.get(reverse('loan-dashboard')).status_code, 200)

        # Visitas consecutivas em todas as rotas GET não devem executar nenhum WRITE
        for url in (
            reverse('loan-dashboard'),
            reverse('loan-list'),
            reverse('loan-detail', args=(overdue_loan.pk,)),
            reverse('promissory-list'),
            reverse('shark:briefing'),
        ):
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, msg=f'Falhou em {url}')
            writes = [
                q['sql']
                for q in ctx.captured_queries
                if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
            ]
            self.assertEqual(writes, [], msg=f'Writes inesperados em GET {url}: {writes}')

        # Mesmo com throttle quente, promissória PENDING vencida aparece em tab=overdue (Vencida)
        unsynced_np = self.loan_a.payments.order_by('installment_number').first()
        LoanPayment.objects.filter(pk=unsynced_np.pk).update(
            status=LoanPayment.STATUS_PENDING,
            due_date=today - timedelta(days=3),
        )
        overdue_tab_resp = self.client.get(f"{reverse('promissory-list')}?tab=overdue")
        self.assertEqual(overdue_tab_resp.status_code, 200)
        self.assertEqual(overdue_tab_resp.context['counts']['overdue'], 2)
        self.assertContains(overdue_tab_resp, unsynced_np.display_code)
        self.assertContains(overdue_tab_resp, 'Vencida')

        # Throttle quente de company_a não bloqueia sincronização de company_b
        np_b = self.loan_b.payments.order_by('installment_number').first()
        LoanPayment.objects.filter(pk=np_b.pk).update(
            status=LoanPayment.STATUS_PENDING,
            due_date=today - timedelta(days=4),
        )
        from .services.payments import ensure_overdue_synced

        sync_b = ensure_overdue_synced(self.company_b, reference_date=today)
        self.assertIsNotNone(sync_b)
        self.assertEqual(sync_b['updated_payments'], 1)
        np_b.refresh_from_db()
        self.assertEqual(np_b.status, LoanPayment.STATUS_OVERDUE)

        # Management command sincroniza pendentes restantes e, ao repetir, executa 0 WRITES
        call_command('sync_overdue_promissories')
        with CaptureQueriesContext(connection) as repeat_sync_ctx:
            call_command('sync_overdue_promissories')
        repeat_writes = [
            q['sql']
            for q in repeat_sync_ctx.captured_queries
            if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
        ]
        self.assertEqual(repeat_writes, [])

    def test_bordero_delete_guard_and_formal_cancellation_flow(self):
        self.client.login(username='credor_a', password='password123')
        today = timezone.localdate()

        # Quita a 1ª promissória da loan_a -> exclusão física deve ser bloqueada
        np1, np2 = list(self.loan_a.payments.order_by('installment_number'))
        np2.due_date = today - timedelta(days=5)
        np2.status = LoanPayment.STATUS_OVERDUE
        np2.save(update_fields=['due_date', 'status'])
        PromissoryPaymentService.settle(
            payment=np1,
            received_amount=np1.amount,
            paid_date=today,
            user=self.user_a,
        )

        delete_url = reverse('loan-delete', args=(self.loan_a.pk,))
        del_get = self.client.get(delete_url)
        self.assertEqual(del_get.status_code, 200)
        self.assertContains(del_get, 'Exclusão bloqueada')

        del_post = self.client.post(delete_url)
        self.assertRedirects(del_post, reverse('loan-detail', args=(self.loan_a.pk,)))
        self.assertTrue(Loan.objects.filter(pk=self.loan_a.pk).exists())

        # Cancelamento sem motivo é rejeitado
        cancel_url = reverse('bordero-cancel', args=(self.loan_a.pk,))
        empty_cancel = self.client.post(cancel_url, {'cancellation_reason': '   '})
        self.assertRedirects(empty_cancel, reverse('loan-detail', args=(self.loan_a.pk,)))
        self.loan_a.refresh_from_db()
        self.assertNotEqual(self.loan_a.status, Loan.STATUS_CANCELLED)

        # Cancelamento formal com motivo: preserva NP1 paga e cancela NP2 vencida
        ok_cancel = self.client.post(
            cancel_url,
            {'cancellation_reason': 'Acordo de encerramento antecipado.'},
        )
        self.assertRedirects(ok_cancel, reverse('loan-detail', args=(self.loan_a.pk,)))
        self.loan_a.refresh_from_db()
        np1.refresh_from_db()
        np2.refresh_from_db()
        self.assertEqual(self.loan_a.status, Loan.STATUS_CANCELLED)
        self.assertEqual(self.loan_a.cancellation_reason, 'Acordo de encerramento antecipado.')
        self.assertEqual(self.loan_a.cancelled_by, self.user_a)
        self.assertIsNotNone(self.loan_a.cancelled_at)
        self.assertEqual(self.loan_a.remaining_amount, Decimal('0.00'))
        self.assertEqual(np1.status, LoanPayment.STATUS_PAID)
        self.assertEqual(np2.status, LoanPayment.STATUS_CANCELLED)

        # Promissória cancelada sai dos contadores de atraso e do link público
        dash_resp = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(dash_resp.context['nav_overdue_promissories_count'], 0)
        self.assertEqual(dash_resp.context['stats']['overdue_count'], 0)
        shark_data = self.client.get(reverse('shark:briefing')).json()
        self.assertEqual(shark_data['summary']['overdue_count'], 0)
        self.assertEqual(
            Client().get(reverse('public-promissory-view', args=(np2.public_token,))).status_code,
            404,
        )

        # GET em bordero-cancel deve retornar 405 Method Not Allowed
        self.assertEqual(self.client.get(cancel_url).status_code, 405)

        # Não permite estornar NP paga, editar ou recancelar um borderô já cancelado
        rev_resp = self.client.post(reverse('promissory-reverse', args=(np1.pk,)))
        self.assertRedirects(rev_resp, reverse('loan-detail', args=(self.loan_a.pk,)))
        np1.refresh_from_db()
        self.assertEqual(np1.status, LoanPayment.STATUS_PAID)

        edit_url = reverse('loan-update', args=(self.loan_a.pk,))
        self.assertRedirects(
            self.client.get(edit_url), reverse('loan-detail', args=(self.loan_a.pk,))
        )
        self.assertRedirects(
            self.client.post(edit_url, {'notes': 'edit indevida'}),
            reverse('loan-detail', args=(self.loan_a.pk,)),
        )

        recancel_resp = self.client.post(cancel_url, {'cancellation_reason': 'Repetido'})
        self.assertRedirects(recancel_resp, reverse('loan-detail', args=(self.loan_a.pk,)))

        # WhatsApp e rotação de link em promissória cancelada redirecionam com aviso
        self.assertRedirects(
            self.client.get(reverse('promissory-whatsapp', args=(np2.pk,))),
            reverse('loan-detail', args=(self.loan_a.pk,)),
        )
        old_np2_token = np2.public_token
        self.assertRedirects(
            self.client.post(reverse('promissory-rotate-token', args=(np2.pk,))),
            reverse('loan-detail', args=(self.loan_a.pk,)),
        )
        np2.refresh_from_db()
        self.assertEqual(np2.public_token, old_np2_token)
        self.assertEqual(np2.remaining_amount, Decimal('0.00'))

        # Borderô parcialmente pago e depois cancelado continua protegido contra exclusão física
        partial_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        partial_np = partial_loan.payments.first()
        PromissoryPaymentService.settle(
            payment=partial_np,
            received_amount=Decimal('200.00'),
            paid_date=today,
            user=self.user_a,
        )
        self.client.post(
            reverse('bordero-cancel', args=(partial_loan.pk,)),
            {'cancellation_reason': 'Cancelamento após pagamento parcial'},
        )
        partial_loan.refresh_from_db()
        self.assertFalse(partial_loan.can_be_deleted)
        self.assertRedirects(
            self.client.post(reverse('loan-delete', args=(partial_loan.pk,))),
            reverse('loan-detail', args=(partial_loan.pk,)),
        )
        self.assertTrue(Loan.objects.filter(pk=partial_loan.pk).exists())

        # Borderô já quitado não pode ser cancelado
        paid_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=15),
        )
        PromissoryPaymentService.settle(
            payment=paid_loan.payments.first(),
            received_amount=Decimal('300.00'),
            paid_date=today,
            user=self.user_a,
        )
        paid_loan.refresh_from_db()
        self.assertFalse(paid_loan.can_be_cancelled)
        self.client.post(
            reverse('bordero-cancel', args=(paid_loan.pk,)),
            {'cancellation_reason': 'Tentativa em quitado'},
        )
        paid_loan.refresh_from_db()
        self.assertEqual(paid_loan.status, Loan.STATUS_PAID)

        # Isolamento multi-tenant no cancelamento (IDOR -> 404)
        self.assertEqual(
            self.client.post(
                reverse('bordero-cancel', args=(self.loan_b.pk,)),
                {'cancellation_reason': 'Tentativa indevida'},
            ).status_code,
            404,
        )

        # Borderô sem nenhum pagamento ainda pode ser excluído normalmente
        unpaid_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        del_unpaid = self.client.post(reverse('loan-delete', args=(unpaid_loan.pk,)))
        self.assertRedirects(del_unpaid, reverse('loan-list'))
        self.assertFalse(Loan.objects.filter(pk=unpaid_loan.pk).exists())

    def test_public_promissory_and_whatsapp_do_not_double_charge_recorded_late_fee(self):
        self.client.login(username='credor_a', password='password123')
        today = timezone.localdate()

        overdue_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
            late_fee_percent=Decimal('2.00'),
            daily_interest_percent=Decimal('0.100'),
        )
        np = overdue_loan.payments.first()

        # Antes de qualquer baixa, encargos sugeridos aparecem na via pública e batem com a baixa
        expected_initial_fee = np.suggested_late_fee(today)
        self.assertGreater(expected_initial_fee, Decimal('0.00'))
        pub_before = Client().get(reverse('public-promissory-view', args=(np.public_token,)))
        self.assertEqual(pub_before.status_code, 200)
        self.assertEqual(pub_before.context['suggested_fee'], expected_initial_fee)
        self.assertEqual(
            pub_before.context['estimated_total'],
            (Decimal('500.00') + expected_initial_fee).quantize(Decimal('0.01')),
        )

        # Registra baixa parcial gravando multa de R$ 20,00 -> restante = 500 + 20 - 200 = 320,00
        PromissoryPaymentService.settle(
            payment=np,
            received_amount=Decimal('200.00'),
            paid_date=today,
            late_fee_amount=Decimal('20.00'),
            user=self.user_a,
        )
        np.refresh_from_db()
        self.assertEqual(np.remaining_amount, Decimal('320.00'))
        self.assertEqual(np.pending_suggested_fee(today), Decimal('0.00'))
        self.assertEqual(np.estimated_total_to_pay(today), Decimal('320.00'))

        # Via pública NÃO soma multa novamente e bate com o valor inicial da tela de baixa
        pub_after = Client().get(reverse('public-promissory-view', args=(np.public_token,)))
        self.assertEqual(pub_after.status_code, 200)
        self.assertEqual(pub_after.context['suggested_fee'], Decimal('0.00'))
        self.assertEqual(pub_after.context['estimated_total'], Decimal('320.00'))
        self.assertContains(pub_after, 'Encargos já inclusos no saldo')

        settle_get = self.client.get(reverse('promissory-settle', args=(np.pk,)))
        self.assertEqual(settle_get.context['suggested_fee'], Decimal('0.00'))
        self.assertEqual(settle_get.context['form'].initial['received_amount'], Decimal('320.00'))
        self.assertEqual(settle_get.context['form'].initial['late_fee_amount'], Decimal('20.00'))
        self.assertNotContains(settle_get, 'sugeridas:')
        self.assertContains(settle_get, 'Encargos já registrados e inclusos')

        # Mensagem de cobrança WhatsApp também não duplica encargos já embutidos
        wa_url = np.build_whatsapp_collection_url()
        self.assertIn('320%2C00', wa_url)
        self.assertNotIn('Encargos%20estimados', wa_url)

        # Desconto maior que o valor nominal não deve somar multa após clamp prematuro
        np.paid_amount = None
        np.late_fee_amount = Decimal('0.00')
        np.discount_amount = Decimal('505.00')
        np.status = LoanPayment.STATUS_OVERDUE
        pending_fee = np.pending_suggested_fee(today)
        self.assertEqual(
            np.estimated_total_to_pay(today),
            max(Decimal('0.00'), Decimal('500.00') + pending_fee - Decimal('505.00')).quantize(
                Decimal('0.01')
            ),
        )
        np.discount_amount = Decimal('600.00')
        self.assertEqual(np.estimated_total_to_pay(today), Decimal('0.00'))

    def test_overdue_counters_ignore_payments_of_cancelled_loans_across_views(self):
        self.client.login(username='credor_a', password='password123')
        today = timezone.localdate()

        # Simula um borderô cancelado cujo pagamento ainda ficou com status overdue no banco
        cancelled_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        Loan.objects.filter(pk=cancelled_loan.pk).update(status=Loan.STATUS_CANCELLED)
        cancelled_loan.refresh_from_db()
        self.assertEqual(cancelled_loan.overdue_installments_count, 0)

        proposal = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

        # Sidebar, promissórias, clientes, ficha e fila/análise de pedidos devem reportar 0 atrasos
        prom_resp = self.client.get(f"{reverse('promissory-list')}?tab=overdue")
        self.assertEqual(prom_resp.context['nav_overdue_promissories_count'], 0)
        self.assertEqual(prom_resp.context['counts']['overdue'], 0)
        self.assertEqual(len(prom_resp.context['promissories']), 0)

        prop_list = self.client.get(reverse('proposal-list'))
        listed = next(p for p in prop_list.context['proposals'] if p.pk == proposal.pk)
        self.assertEqual(listed.debtor_overdue_count, 0)

        prop_review = self.client.get(reverse('proposal-review', args=(proposal.pk,)))
        self.assertEqual(prop_review.context['debtor_overdue_count'], 0)

        clients_resp = self.client.get(f"{reverse('customers:client_list')}?status=overdue")
        self.assertNotContains(clients_resp, self.debtor_a.name)

        detail_resp = self.client.get(reverse('customers:client_detail', args=(self.debtor_a.pk,)))
        self.assertEqual(detail_resp.context['summary']['overdue_count'], 0)
        # loan_a (R$ 1.100,00) está em aberto; cancelled_loan (R$ 400,00) NÃO entra no open_balance
        self.assertEqual(detail_resp.context['summary']['open_balance'], Decimal('1100.00'))
        self.assertFalse(
            BonusPolicyService.has_overdue_promissories(self.company_a, self.debtor_a, today)
        )
        self.assertEqual(
            SharkAdvisorService.build_briefing(self.company_a, reference_date=today)['summary'][
                'overdue_count'
            ],
            0,
        )

    def test_dashboard_uses_truncmonth_sql_aggregates_and_stays_under_12_queries(self):
        self.client.login(username='credor_a', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()
        today = timezone.localdate()

        # Popula carteira rica: VIP + risco, atrasado, vencendo em 3 dias, pago no mês e proposta
        vip = Debtor.objects.create(company=self.company_a, name='VIP Dash', trust_score=880)
        risk = Debtor.objects.create(company=self.company_a, name='Risco Dash', trust_score=250)

        overdue_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=risk,
            user=self.user_a,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        # Quita 1ª parcela de loan_a hoje e cria outra vencendo em 3 dias
        np_paid = self.loan_a.payments.order_by('installment_number').first()
        PromissoryPaymentService.settle(
            payment=np_paid,
            received_amount=np_paid.amount,
            paid_date=today,
            user=self.user_a,
        )
        emit_bordero_directly(
            company=self.company_a,
            debtor=vip,
            user=self.user_a,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=3),
        )
        create_proposal(
            company=self.company_a,
            debtor=vip,
            amount_borrowed=Decimal('900.00'),
            interest_rate=Decimal('8.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

        # Primeira visita aquece o throttle de sync; segunda mede o estado estável
        self.assertEqual(self.client.get(reverse('loan-dashboard')).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse('loan-dashboard'))

        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(
            len(ctx), 12, msg=f'Dashboard executou {len(ctx)} queries (limite 12)'
        )
        writes = [
            q['sql']
            for q in ctx.captured_queries
            if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
        ]
        self.assertEqual(writes, [])

        stats = resp.context['stats']
        # Abertos: loan_a NP2 (550) + overdue_loan NP1/NP2 (660) + vip_loan (440) = 1650.00
        self.assertEqual(stats['capital_on_street'], Decimal('1650.00'))
        self.assertEqual(stats['overdue_count'], 1)
        self.assertEqual(
            stats['overdue_total'],
            overdue_loan.payments.order_by('due_date').first().remaining_amount,
        )
        self.assertEqual(stats['received_this_month'], Decimal('550.00'))
        self.assertEqual(stats['total_paid'], Decimal('550.00'))
        self.assertEqual(stats['pending_proposals_count'], 1)
        self.assertEqual(stats['pending_volume'], Decimal('900.00'))
        self.assertEqual(stats['total_active_loans'], 3)
        self.assertEqual(resp.context['nav_pending_proposals_count'], 1)
        self.assertEqual(resp.context['nav_overdue_promissories_count'], 1)

        chart_months = resp.context['chart_months']
        self.assertEqual(len(chart_months), 6)
        current_month_entry = next(m for m in chart_months if m['is_current'])
        self.assertEqual(current_month_entry['received'], Decimal('550.00'))
        self.assertEqual(len(resp.context['top_good_payers']), 1)
        self.assertEqual(len(resp.context['risk_debtors']), 1)
        # Dashboard GET nunca cria CompanyBonusPolicy no banco
        self.assertIsNone(resp.context['bonus_policy'])
        self.assertFalse(CompanyBonusPolicy.objects.filter(company=self.company_a).exists())

        # Pagamento sujo de borderô cancelado não infla expected_by_month
        dirty_cancelled = emit_bordero_directly(
            company=self.company_a,
            debtor=vip,
            user=self.user_a,
            amount_borrowed=Decimal('777.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today,
        )
        Loan.objects.filter(pk=dirty_cancelled.pk).update(status=Loan.STATUS_CANCELLED)
        resp_after_dirty = self.client.get(reverse('loan-dashboard'))
        current_after_dirty = next(
            m for m in resp_after_dirty.context['chart_months'] if m['is_current']
        )
        self.assertEqual(current_after_dirty['expected'], current_month_entry['expected'])

        # Promissória com status OVERDUE e due_date nos próximos 7 dias não duplica em upcoming
        weird_overdue = emit_bordero_directly(
            company=self.company_a,
            debtor=vip,
            user=self.user_a,
            amount_borrowed=Decimal('250.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=2),
        )
        weird_np = weird_overdue.payments.first()
        LoanPayment.objects.filter(pk=weird_np.pk).update(status=LoanPayment.STATUS_OVERDUE)
        resp_weird = self.client.get(reverse('loan-dashboard'))
        upcoming_ids = [p.pk for p in resp_weird.context['upcoming_payments']]
        overdue_ids = [p.pk for p in resp_weird.context['overdue_payments']]
        self.assertIn(weird_np.pk, overdue_ids)
        self.assertNotIn(weird_np.pk, upcoming_ids)

        # Carteira nova vazia: empty state, bonus_policy=None, <=12 queries, 0 writes
        empty_company = Company.objects.create(name='Carteira Nova Vazia')
        CompanyMembership.objects.create(user=self.user_a, company=empty_company, role='owner')
        session = self.client.session
        session['current_company_id'] = str(empty_company.id)  # testa coerção string/int
        session.save()

        self.assertEqual(self.client.get(reverse('loan-dashboard')).status_code, 200)
        with CaptureQueriesContext(connection) as empty_ctx:
            empty_resp = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(empty_resp.status_code, 200)
        self.assertLessEqual(len(empty_ctx), 12)
        self.assertFalse(empty_resp.context['has_debtors'])
        self.assertIsNone(empty_resp.context['bonus_policy'])
        self.assertContains(empty_resp, 'Sua carteira está pronta para operar!')

        # Ao cadastrar apenas um cliente com score neutro (500), empty state desaparece
        Debtor.objects.create(company=empty_company, name='Neutro', trust_score=500)
        neutral_resp = self.client.get(reverse('loan-dashboard'))
        self.assertTrue(neutral_resp.context['has_debtors'])
        self.assertNotContains(neutral_resp, 'Sua carteira está pronta para operar!')

    def test_promissory_and_proposal_pagination_preserves_filters_and_unifies_counts(self):
        self.client.login(username='credor_a', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()
        today = timezone.localdate()

        # Emite borderô com 30 parcelas para forçar paginação (>25) em Promissórias
        emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('3000.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            installment_frequency=Loan.FREQ_WEEKLY,
            num_installments=30,
            loan_date=today,
            first_payment_date=today + timedelta(days=1),
            purpose='Paginação NPs',
        )

        # Aquece throttle e mede queries em promissory_list (5 contadores unificados em 1 query)
        self.assertEqual(self.client.get(reverse('promissory-list')).status_code, 200)
        with CaptureQueriesContext(connection) as prom_unfiltered_ctx:
            self.assertEqual(self.client.get(reverse('promissory-list')).status_code, 200)
        self.assertLessEqual(len(prom_unfiltered_ctx), 6)

        with CaptureQueriesContext(connection) as prom_ctx:
            prom_p1 = self.client.get(
                reverse('promissory-list'),
                {'tab': 'open', 'search': 'Sacado A'},
            )
        self.assertEqual(prom_p1.status_code, 200)
        self.assertLessEqual(len(prom_ctx), 7)
        self.assertTrue(prom_p1.context['is_paginated'])
        self.assertEqual(len(prom_p1.context['promissories']), 25)
        self.assertEqual(prom_p1.context['page_obj'].paginator.count, 32)
        self.assertEqual(prom_p1.context['counts']['open'], 32)
        # Link Próxima preserva tab e search via url_replace
        p1_html = prom_p1.content.decode()
        self.assertIn('tab=open', p1_html)
        self.assertIn('search=Sacado+A', p1_html)
        self.assertIn('page=2', p1_html)

        prom_p2 = self.client.get(
            reverse('promissory-list'),
            {'tab': 'open', 'search': 'Sacado A', 'page': '2'},
        )
        self.assertEqual(prom_p2.status_code, 200)
        self.assertEqual(len(prom_p2.context['promissories']), 7)

        # Páginas inválidas ou fora da faixa fazem fallback seguro sem erro 404/500
        for bad_page in ('abc', '0', '-2', '999'):
            bad_resp = self.client.get(reverse('promissory-list'), {'page': bad_page})
            self.assertEqual(bad_resp.status_code, 200)

        # Cria 27 pedidos pendentes para forçar paginação (>25) em Pedidos
        for i in range(27):
            create_proposal(
                company=self.company_a,
                debtor=self.debtor_a,
                amount_borrowed=Decimal('100.00'),
                interest_rate=Decimal('5.00'),
                num_installments=1,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
                purpose=f'Pedido #{i}',
            )

        with CaptureQueriesContext(connection) as prop_ctx:
            prop_p1 = self.client.get(reverse('proposal-list'), {'tab': 'pending'})
        self.assertEqual(prop_p1.status_code, 200)
        self.assertLessEqual(len(prop_ctx), 6)
        self.assertTrue(prop_p1.context['is_paginated'])
        self.assertEqual(len(prop_p1.context['proposals']), 25)
        self.assertEqual(prop_p1.context['pending_count'], 27)
        self.assertIn('tab=pending', prop_p1.content.decode())
        self.assertIn('page=2', prop_p1.content.decode())

        prop_p2 = self.client.get(reverse('proposal-list'), {'tab': 'pending', 'page': '2'})
        self.assertEqual(prop_p2.status_code, 200)
        self.assertEqual(len(prop_p2.context['proposals']), 2)
        self.assertEqual(
            self.client.get(reverse('proposal-list'), {'page': 'abc'}).status_code, 200
        )

        # LoanListView (20/página) preserva debtor + status + search na paginação via url_replace
        for i in range(21):
            emit_bordero_directly(
                company=self.company_a,
                debtor=self.debtor_a,
                user=self.user_a,
                amount_borrowed=Decimal('200.00'),
                interest_rate=Decimal('5.00'),
                num_installments=1,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
                purpose=f'FiltroBordero {i:02d}',
            )
        loans_p1 = self.client.get(
            reverse('loan-list'),
            {
                'debtor': str(self.debtor_a.pk),
                'status': Loan.STATUS_ACTIVE,
                'search': 'FiltroBordero',
            },
        )
        self.assertEqual(loans_p1.status_code, 200)
        self.assertTrue(loans_p1.context['is_paginated'])
        self.assertEqual(len(loans_p1.context['loans']), 20)
        loans_p1_html = loans_p1.content.decode()
        self.assertIn(f'debtor={self.debtor_a.pk}', loans_p1_html)
        self.assertIn('status=active', loans_p1_html)
        self.assertIn('search=FiltroBordero', loans_p1_html)
        self.assertIn('page=2', loans_p1_html)
        loans_p2 = self.client.get(
            reverse('loan-list'),
            {
                'debtor': str(self.debtor_a.pk),
                'status': Loan.STATUS_ACTIVE,
                'search': 'FiltroBordero',
                'page': '2',
            },
        )
        self.assertEqual(loans_p2.status_code, 200)
        self.assertEqual(len(loans_p2.context['loans']), 1)

    def test_composite_performance_indexes_exist_in_database_schema(self):
        from apps.customers.models import TrustScoreEvent

        expected_by_model = {
            Loan: {
                'loan_company_status_idx',
                'loan_company_loan_date_idx',
                'loan_company_debtor_idx',
            },
            LoanPayment: {
                'lp_status_due_date_idx',
                'lp_loan_status_idx',
                'lp_paid_date_idx',
                'lp_due_date_idx',
            },
            Debtor: {
                'debtor_comp_score_idx',
                'debtor_comp_tier_idx',
            },
            TrustScoreEvent: {
                'tse_company_created_idx',
                'tse_debtor_created_idx',
                'tse_payment_type_idx',
            },
        }
        with connection.cursor() as cursor:
            for model, expected_names in expected_by_model.items():
                constraints = connection.introspection.get_constraints(
                    cursor, model._meta.db_table
                )
                present_indexes = {
                    name for name, info in constraints.items() if info.get('index')
                }
                self.assertTrue(
                    expected_names.issubset(present_indexes),
                    msg=(
                        f'Índices ausentes em {model._meta.db_table}: '
                        f'{expected_names - present_indexes}'
                    ),
                )

    def test_htmx_simulator_skips_sidebar_queries_and_caches_nav_counts(self):
        self.client.login(username='credor_a', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()
        today = timezone.localdate()

        # Requisição HTMX parcial ao simulador não deve consultar badges da sidebar
        with CaptureQueriesContext(connection) as hx_ctx:
            sim_resp = self.client.post(
                reverse('loan-simulate'),
                {
                    'debtor': self.debtor_a.pk,
                    'amount_borrowed': '1.000,00',
                    'interest_rate': '8,00',
                    'interest_type': Loan.INTEREST_FIXED_PERCENT,
                    'installment_frequency': Loan.FREQ_MONTHLY,
                    'num_installments': '2',
                    'loan_date': today.isoformat(),
                    'first_payment_date': (today + timedelta(days=30)).isoformat(),
                },
                HTTP_HX_REQUEST='true',
            )
        self.assertEqual(sim_resp.status_code, 200)
        nav_count_queries = [
            q['sql']
            for q in hx_ctx.captured_queries
            if 'COUNT(' in q['sql'].upper() and 'loans_loan' in q['sql'].lower()
        ]
        self.assertEqual(nav_count_queries, [])

        # Página normal aquece cache de badges; visita seguinte evita queries de contagem na sidebar
        detail_url = reverse('loan-detail', args=(self.loan_a.pk,))
        resp_cold = self.client.get(detail_url)
        self.assertEqual(resp_cold.status_code, 200)
        self.assertEqual(resp_cold.context['nav_pending_proposals_count'], 0)

        with CaptureQueriesContext(connection) as warm_ctx:
            resp_warm = self.client.get(detail_url)
        self.assertEqual(resp_warm.status_code, 200)
        sidebar_count_queries = [
            q['sql']
            for q in warm_ctx.captured_queries
            if 'COUNT(' in q['sql'].upper() and 'loans_loan' in q['sql'].lower()
        ]
        self.assertEqual(sidebar_count_queries, [])

        # Mutação (novo pedido) invalida o cache dos badges imediatamente
        proposal = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        resp_after_create = self.client.get(detail_url)
        self.assertEqual(resp_after_create.context['nav_pending_proposals_count'], 1)

        reject_proposal(proposal, user=self.user_a, reason='Cancelado no teste')
        resp_after_reject = self.client.get(detail_url)
        self.assertEqual(resp_after_reject.context['nav_pending_proposals_count'], 0)

    def test_generate_bordero_code_handles_over_9999_and_non_numeric_codes_in_single_lookup(self):
        from .services.calculator import generate_bordero_code

        today = timezone.localdate()
        prefix = f'BRD-{today.year}-'

        # Insere código legado não-numérico longo e código 9999 para testar ordenação Length+code
        Loan.objects.create(
            company=self.company_a,
            debtor=self.debtor_a,
            code=f'{prefix}CUSTOM-SPECIAL-999999',
            amount_borrowed=Decimal('100.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            status=Loan.STATUS_ACTIVE,
        )
        Loan.objects.create(
            company=self.company_a,
            debtor=self.debtor_a,
            code=f'{prefix}9999',
            amount_borrowed=Decimal('100.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            status=Loan.STATUS_ACTIVE,
        )

        with CaptureQueriesContext(connection) as ctx:
            next_code = generate_bordero_code(self.company_a, reference_date=today)
        self.assertEqual(next_code, f'{prefix}10000')
        loan_selects = [q['sql'] for q in ctx.captured_queries if 'loans_loan' in q['sql'].lower()]
        self.assertEqual(len(loan_selects), 1)
        self.assertIn('LIMIT 1', loan_selects[0].upper())

        # Confirma que após 10000 o próximo é 10001 (não volta para 9999)
        Loan.objects.create(
            company=self.company_a,
            debtor=self.debtor_a,
            code=next_code,
            amount_borrowed=Decimal('100.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            status=Loan.STATUS_ACTIVE,
        )
        self.assertEqual(
            generate_bordero_code(self.company_a, reference_date=today),
            f'{prefix}10001',
        )

    def test_settlement_row_lock_stale_instance_and_double_click_idempotency(self):
        from apps.customers.models import TrustScoreEvent

        from .services.payments import DuplicateSettlementError

        today = timezone.localdate()
        np1 = self.loan_a.payments.order_by('installment_number').first()
        # Simula segunda requisição carregando instância obsoleta antes da primeira quitação
        stale_np1 = LoanPayment.objects.select_related('loan', 'loan__debtor').get(pk=np1.pk)

        PromissoryPaymentService.settle(
            payment=np1,
            received_amount=np1.amount,
            paid_date=today,
            user=self.user_a,
        )
        # Segunda chamada com instância stale DEVE recarregar linha travada e rejeitar sem duplicar
        with self.assertRaises(ValidationError):
            PromissoryPaymentService.settle(
                payment=stale_np1,
                received_amount=np1.amount,
                paid_date=today,
                user=self.user_a,
            )
        self.assertEqual(
            TrustScoreEvent.objects.filter(
                payment=np1,
                event_type__in=[
                    TrustScoreEvent.EVENT_EARLY_PAYMENT,
                    TrustScoreEvent.EVENT_ON_TIME_PAYMENT,
                    TrustScoreEvent.EVENT_LATE_PAYMENT,
                ],
            ).count(),
            1,
        )

        # Estorno libera chave de idempotência para nova quitação pontuar normalmente
        self.debtor_a.refresh_from_db()
        score_after_first_settle = self.debtor_a.trust_score
        PromissoryPaymentService.reverse(payment=np1, user=self.user_a)
        np1.refresh_from_db()
        self.debtor_a.refresh_from_db()
        self.assertEqual(np1.status, LoanPayment.STATUS_PENDING)
        self.assertLess(self.debtor_a.trust_score, score_after_first_settle)

        # Duplo clique em baixa parcial com mesma idempotency_key bloqueia duplicação
        PromissoryPaymentService.settle(
            payment=np1,
            received_amount=Decimal('200.00'),
            paid_date=today,
            user=self.user_a,
            idempotency_key='click-abc-123',
        )
        with self.assertRaises(DuplicateSettlementError):
            PromissoryPaymentService.settle(
                payment=np1,
                received_amount=Decimal('200.00'),
                paid_date=today,
                user=self.user_a,
                idempotency_key='click-abc-123',
            )
        np1.refresh_from_db()
        self.assertEqual(np1.paid_amount, Decimal('200.00'))

        # Mesmo fluxo via HTTP POST com idempotency_token do formulário (+ header anti-bfcache)
        self.client.login(username='credor_a', password='password123')
        settle_url = reverse('promissory-settle', args=(np1.pk,))
        get_resp = self.client.get(settle_url)
        self.assertIn('no-store', get_resp.headers.get('Cache-Control', ''))
        token = get_resp.context['form'].initial['idempotency_token']
        self.assertTrue(token)

        payload = {
            'received_amount': '100,00',
            'paid_date': today.isoformat(),
            'late_fee_amount': '0,00',
            'discount_amount': '0,00',
            'payment_method': LoanPayment.METHOD_PIX,
            'notes': 'Parcial HTTP',
            'idempotency_token': token,
        }
        first_post = self.client.post(settle_url, payload)
        self.assertRedirects(first_post, reverse('loan-detail', args=(self.loan_a.pk,)))
        dup_post = self.client.post(settle_url, payload)
        self.assertRedirects(dup_post, reverse('loan-detail', args=(self.loan_a.pk,)))

        np1.refresh_from_db()
        self.assertEqual(np1.paid_amount, Decimal('300.00'))

        # Conclui a re-quitação restante (R$ 250,00) e valida novo evento e score restaurado
        res_resettle = PromissoryPaymentService.settle(
            payment=np1,
            received_amount=Decimal('250.00'),
            paid_date=today,
            user=self.user_a,
        )
        self.assertTrue(res_resettle.was_fully_paid)
        self.debtor_a.refresh_from_db()
        self.assertEqual(self.debtor_a.trust_score, score_after_first_settle)
        self.assertEqual(
            TrustScoreEvent.objects.filter(
                payment=np1,
                event_type__in=[
                    TrustScoreEvent.EVENT_EARLY_PAYMENT,
                    TrustScoreEvent.EVENT_ON_TIME_PAYMENT,
                    TrustScoreEvent.EVENT_LATE_PAYMENT,
                ],
            ).count(),
            2,
        )

    def test_settings_config_supports_optional_redis_url_and_conn_max_age(self):
        from core.config import Settings

        local_cfg = Settings(SECRET_KEY='test', REDIS_URL='', DB_CONN_MAX_AGE='')
        self.assertFalse(local_cfg.use_redis)
        self.assertIsNone(local_cfg.REDIS_URL)
        self.assertEqual(local_cfg.DB_CONN_MAX_AGE, 60)

        prod_cfg = Settings(
            SECRET_KEY='test',
            REDIS_URL='redis://redis:6379/1',
            DB_CONN_MAX_AGE='120',
            DB_NAME='djangiota',
        )
        self.assertTrue(prod_cfg.use_redis)
        self.assertTrue(prod_cfg.use_postgres)
        self.assertEqual(prod_cfg.DB_CONN_MAX_AGE, 120)

    def test_loan_detail_list_and_operations_consolidate_queries_and_avoid_double_calc(self):
        from unittest.mock import patch

        self.client.login(username='credor_a', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()
        today = timezone.localdate()

        # 1) LoanDetailView: <= 9 queries mesmo em cache frio e <= 6 em cache quente (inclui ledger)
        detail_url = reverse('loan-detail', args=(self.loan_a.pk,))
        with CaptureQueriesContext(connection) as cold_detail_ctx:
            cold_resp = self.client.get(detail_url)
        self.assertEqual(cold_resp.status_code, 200)
        self.assertLessEqual(len(cold_detail_ctx), 9)
        self.assertTrue(cold_resp.context['can_be_deleted'])

        with CaptureQueriesContext(connection) as warm_detail_ctx:
            warm_resp = self.client.get(detail_url)
        self.assertEqual(warm_resp.status_code, 200)
        self.assertLessEqual(len(warm_detail_ctx), 6)
        self.assertEqual(warm_resp.context['paid_amount'], Decimal('0.00'))
        self.assertEqual(warm_resp.context['remaining_amount'], Decimal('1100.00'))

        # 2) LoanListView consolida agregações de Loan em 1 query (<= 7 queries no total)
        self.assertEqual(self.client.get(reverse('loan-list')).status_code, 200)
        with CaptureQueriesContext(connection) as list_ctx:
            list_resp = self.client.get(reverse('loan-list'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertLessEqual(len(list_ctx), 7)
        self.assertEqual(list_resp.context['total_borrowed'], Decimal('1000.00'))
        self.assertEqual(list_resp.context['total_with_interest'], Decimal('1100.00'))
        self.assertEqual(list_resp.context['active_loans'], 1)

        # 3) emit_bordero_directly, approve_proposal e LoanUpdateView calculam juros apenas 1x
        with patch.object(
            BorderoCalculatorService, 'calculate', wraps=BorderoCalculatorService.calculate
        ) as mock_calc:
            emitted = emit_bordero_directly(
                company=self.company_a,
                debtor=self.debtor_a,
                user=self.user_a,
                amount_borrowed=Decimal('800.00'),
                interest_rate=Decimal('10.00'),
                num_installments=2,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
            )
            self.assertEqual(mock_calc.call_count, 1)

            proposal = create_proposal(
                company=self.company_a,
                debtor=self.debtor_a,
                amount_borrowed=Decimal('600.00'),
                interest_rate=Decimal('8.00'),
                num_installments=2,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
            )
            mock_calc.reset_mock()
            approve_proposal(proposal, user=self.user_a)
            self.assertEqual(mock_calc.call_count, 1)

            # Edição via regenerate_unpaid_promissories também calcula 1x
            mock_calc.reset_mock()
            from .services.operations import regenerate_unpaid_promissories

            emitted.amount_borrowed = Decimal('900.00')
            regenerate_unpaid_promissories(emitted)
            self.assertEqual(mock_calc.call_count, 1)
            emitted.refresh_from_db()
            self.assertEqual(emitted.amount_borrowed, Decimal('900.00'))

    def test_quick_settle_modal_batch_settle_live_proposal_and_alpine_confirm_modals(self):
        self.client.login(username='credor_a', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()
        today = timezone.localdate()

        np1, np2 = list(self.loan_a.payments.order_by('installment_number'))
        np_b = self.loan_b.payments.first()

        # 1) Modal HTMX de baixa rápida (GET -> partial sem base.html, com atalhos e config JSON)
        settle_url = reverse('promissory-settle', args=(np1.pk,))
        modal_get = self.client.get(
            f'{settle_url}?modal=1&next={reverse("promissory-list")}?tab=open',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(modal_get.status_code, 200)
        modal_html = modal_get.content.decode()
        self.assertNotIn('<!DOCTYPE html>', modal_html)
        self.assertIn('settle-config-data', modal_html)
        self.assertIn('Quitar total', modal_html)
        self.assertIn('Zerar multa', modal_html)
        self.assertIn('50% (parcial)', modal_html)

        # POST inválido no modal retorna 200 com erro inline no partial (sem redirecionar)
        bad_modal_post = self.client.post(
            settle_url,
            {
                'modal': '1',
                'next': f'{reverse("promissory-list")}?tab=open',
                'received_amount': '0,00',
                'paid_date': today.isoformat(),
                'late_fee_amount': '0,00',
                'discount_amount': '0,00',
                'payment_method': LoanPayment.METHOD_PIX,
                'notes': '',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(bad_modal_post.status_code, 200)
        self.assertNotIn('HX-Redirect', bad_modal_post.headers)

        # POST válido no modal retorna 204 + HX-Redirect seguro (bloqueando open redirect)
        ok_modal_post = self.client.post(
            settle_url,
            {
                'modal': '1',
                'next': 'https://evil.example.com/steal',
                'received_amount': '550,00',
                'paid_date': today.isoformat(),
                'late_fee_amount': '0,00',
                'discount_amount': '0,00',
                'payment_method': LoanPayment.METHOD_PIX,
                'notes': 'Baixa via modal',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(ok_modal_post.status_code, 204)
        self.assertEqual(ok_modal_post.headers['HX-Redirect'], reverse('promissory-list'))
        np1.refresh_from_db()
        self.assertEqual(np1.status, LoanPayment.STATUS_PAID)

        # GET no modal após quitada exibe aviso amigável sem erro
        closed_modal = self.client.get(f'{settle_url}?modal=1', HTTP_HX_REQUEST='true')
        self.assertEqual(closed_modal.status_code, 200)
        self.assertContains(closed_modal, 'não está mais em aberto')

        # 2) Baixa em lote: rejeita GET (405), aplica multa sugerida opcional e isola multi-tenant
        batch_url = reverse('promissory-batch-settle')
        self.assertEqual(self.client.get(batch_url).status_code, 405)

        overdue_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
            late_fee_percent=Decimal('2.00'),
            daily_interest_percent=Decimal('0.100'),
        )
        overdue_np = overdue_loan.payments.first()
        expected_overdue_total = overdue_np.estimated_total_to_pay(today)
        self.assertGreater(expected_overdue_total, Decimal('500.00'))

        batch_resp = self.client.post(
            batch_url,
            {
                'payment_ids': [str(np2.pk), str(overdue_np.pk), str(np_b.pk)],
                'paid_date': today.isoformat(),
                'payment_method': LoanPayment.METHOD_PIX,
                'apply_suggested_fees': 'on',
                'next': f'{reverse("promissory-list")}?tab=open',
            },
        )
        self.assertRedirects(batch_resp, f'{reverse("promissory-list")}?tab=open')
        np2.refresh_from_db()
        overdue_np.refresh_from_db()
        np_b.refresh_from_db()
        self.assertEqual(np2.status, LoanPayment.STATUS_PAID)
        self.assertEqual(overdue_np.status, LoanPayment.STATUS_PAID)
        self.assertEqual(overdue_np.paid_amount, expected_overdue_total)
        # Promissória de outra empresa (company_b) NUNCA pode ser alterada pelo lote
        self.assertEqual(np_b.status, LoanPayment.STATUS_PENDING)

        # Baixa em lote sem multa sugerida + proteção contra open redirect + limite de 100 itens
        overdue_loan_2 = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
            late_fee_percent=Decimal('5.00'),
            daily_interest_percent=Decimal('0.100'),
        )
        overdue_np_2 = overdue_loan_2.payments.first()
        no_fee_resp = self.client.post(
            batch_url,
            {
                'payment_ids': [str(overdue_np_2.pk)],
                'paid_date': today.isoformat(),
                'payment_method': LoanPayment.METHOD_PIX,
                'next': 'https://evil.example.com/phish',
            },
        )
        self.assertRedirects(no_fee_resp, reverse('promissory-list'))
        overdue_np_2.refresh_from_db()
        self.assertEqual(overdue_np_2.status, LoanPayment.STATUS_PAID)
        self.assertEqual(overdue_np_2.paid_amount, Decimal('400.00'))
        self.assertEqual(overdue_np_2.late_fee_amount, Decimal('0.00'))

        too_many_resp = self.client.post(
            batch_url,
            {
                'payment_ids': [str(i) for i in range(1, 102)],
                'paid_date': today.isoformat(),
                'payment_method': LoanPayment.METHOD_PIX,
            },
        )
        self.assertRedirects(too_many_resp, reverse('promissory-list'))

        # 3) proposal_review conecta simulador HTMX ao vivo e ignora debtor adulterado no POST
        other_debtor = Debtor.objects.create(company=self.company_a, name='Outro Sacado')
        proposal = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('700.00'),
            interest_rate=Decimal('8.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        review_url = reverse('proposal-review', args=(proposal.pk,))
        review_resp = self.client.get(review_url)
        self.assertEqual(review_resp.status_code, 200)
        review_html = review_resp.content.decode()
        self.assertIn('id="proposal-approve-form"', review_html)
        self.assertIn(f'name="debtor" value="{self.debtor_a.pk}"', review_html)
        self.assertIn(f'hx-post="{reverse("loan-simulate")}"', review_html)
        self.assertIn('hx-include="#proposal-approve-form"', review_html)

        approve_tampered = self.client.post(
            review_url,
            {
                'action': 'approve',
                'debtor': str(other_debtor.pk),
                'amount_borrowed': '700,00',
                'interest_rate': '8.00',
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '2',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'purpose': '',
                'notes': '',
            },
        )
        self.assertRedirects(approve_tampered, reverse('loan-detail', args=(proposal.pk,)))
        proposal.refresh_from_db()
        self.assertEqual(proposal.debtor_id, self.debtor_a.pk)

        create_form_resp = self.client.get(reverse('loan-create'))
        self.assertEqual(create_form_resp.status_code, 200)
        create_html = create_form_resp.content.decode()
        self.assertIn('debtor-options-data', create_html)
        self.assertIn('djangiotaDebtorCombobox', create_html)
        self.assertIn(reverse('customers:client_quick_create'), create_html)

        # POST inválido com aspas em debtor NÃO injeta expressão dentro de x-data
        xss_attempt = self.client.post(
            reverse('loan-create'),
            {
                'debtor': "1',x:alert(1),y:'",
                'amount_borrowed': '500,00',
                'interest_rate': '5.00',
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '1',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
            },
        )
        self.assertEqual(xss_attempt.status_code, 200)
        xss_html = xss_attempt.content.decode()
        self.assertNotIn("initialId: '1'", xss_html)
        self.assertIn('data-initial-id="1&#x27;,x:alert(1),y:&#x27;"', xss_html)

        # 4) loan_detail substitui confirm() nativo por modal Alpine acessível
        detail_resp = self.client.get(reverse('loan-detail', args=(self.loan_a.pk,)))
        self.assertEqual(detail_resp.status_code, 200)
        detail_html = detail_resp.content.decode()
        self.assertNotIn('return confirm(', detail_html)
        self.assertIn('djangiotaConfirmModal', detail_html)
        self.assertIn('open-confirm-action', detail_html)


class UX06PolishTests(TestCase):
    """Testes para UX-06 (#31): filtro |brl, gráfico SVG + drill-down, mobile e Ctrl+K."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user_a = User.objects.create_user(username='ux06_a', password='password123')
        self.company_a = Company.objects.create(name='Carteira UX06 A')
        CompanyMembership.objects.create(
            user=self.user_a, company=self.company_a, role='owner'
        )
        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Marina Oliveira',
            document='12345678901',
            whatsapp='11988887777',
        )

        self.user_b = User.objects.create_user(username='ux06_b', password='password123')
        self.company_b = Company.objects.create(name='Carteira UX06 B')
        CompanyMembership.objects.create(
            user=self.user_b, company=self.company_b, role='owner'
        )
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Marina Secreta B',
            document='99988877766',
        )

        today = date.today()
        self.loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('12500.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=15),
            purpose='Capital de giro loja',
        )
        self.loan_b = emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('9900.00'),
            interest_rate=Decimal('5.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=10),
            purpose='Operacao confidencial B',
        )

    def test_currency_filters_and_templates_format_brl_with_thousands(self):
        from apps.loans.templatetags.currency_tags import (
            brl_compact_filter,
            brl_filter,
            brl_number_filter,
        )

        self.assertEqual(brl_filter(Decimal('12500.00')), 'R$ 12.500,00')
        self.assertEqual(brl_filter(Decimal('-1234.56')), '-R$ 1.234,56')
        self.assertEqual(brl_filter(Decimal('-0.001')), 'R$ 0,00')
        self.assertEqual(brl_filter('1.250,50'), 'R$ 1.250,50')
        self.assertEqual(brl_filter(None), 'R$ 0,00')
        self.assertEqual(brl_filter('invalido'), 'R$ 0,00')
        self.assertEqual(brl_filter(Decimal('NaN')), 'R$ 0,00')
        self.assertEqual(brl_filter(Decimal('Infinity')), 'R$ 0,00')
        self.assertEqual(brl_filter(float('nan')), 'R$ 0,00')
        self.assertEqual(brl_filter(float('inf')), 'R$ 0,00')
        self.assertEqual(brl_filter('Infinity'), 'R$ 0,00')
        self.assertEqual(brl_filter('1e30'), 'R$ 0,00')
        self.assertEqual(brl_filter(True), 'R$ 0,00')
        self.assertEqual(brl_number_filter(Decimal('12500.50')), '12.500,50')
        self.assertEqual(brl_number_filter('1e30'), '0,00')
        self.assertEqual(brl_compact_filter(Decimal('0.00')), 'R$ 0')
        self.assertEqual(brl_compact_filter(Decimal('500.00')), 'R$ 500')
        self.assertEqual(brl_compact_filter(Decimal('999.90')), 'R$ 1k')
        self.assertEqual(brl_compact_filter(Decimal('-999.90')), '-R$ 1k')
        self.assertEqual(brl_compact_filter(Decimal('12500.00')), 'R$ 12,5k')
        self.assertEqual(brl_compact_filter(Decimal('10000.00')), 'R$ 10k')
        self.assertEqual(brl_compact_filter(Decimal('999950.00')), 'R$ 1M')
        self.assertEqual(brl_compact_filter(Decimal('1500000.00')), 'R$ 1,5M')
        self.assertEqual(brl_compact_filter(Decimal('NaN')), 'R$ 0')
        self.assertEqual(brl_compact_filter('1e30'), 'R$ 0')

        self.client.login(username='ux06_a', password='password123')
        dash_html = self.client.get(reverse('loan-dashboard')).content.decode()
        self.assertIn('R$ 13.750,00', dash_html)
        self.assertIn('R$ 1.250,00', dash_html)

        loan_list_html = self.client.get(reverse('loan-list')).content.decode()
        self.assertIn('R$ 12.500,00', loan_list_html)
        self.assertIn('R$ 13.750,00', loan_list_html)

        first_np = self.loan_a.payments.order_by('installment_number').first()
        # POST com 'Infinity' em promissory_settle deve retornar 200 (erro de form), nunca 500
        inf_resp = self.client.post(
            reverse('promissory-settle', args=(first_np.pk,)),
            {
                'received_amount': 'Infinity',
                'paid_date': date.today().isoformat(),
                'late_fee_amount': '0,00',
                'discount_amount': '0,00',
                'payment_method': LoanPayment.METHOD_PIX,
            },
        )
        self.assertEqual(inf_resp.status_code, 200)
        pub_html = self.client.get(
            reverse('public-promissory-view', args=(first_np.public_token,))
        ).content.decode()
        self.assertIn('R$ 12.500,00', pub_html)
        self.assertIn('R$ 6.875,00', pub_html)

        print_html = self.client.get(
            reverse('bordero-print', args=(self.loan_a.pk,))
        ).content.decode()
        self.assertIn('R$ 12.500,00', print_html)
        self.assertIn('R$ 13.750,00', print_html)

    def test_dashboard_svg_chart_and_promissory_month_drilldown(self):
        self.client.login(username='ux06_a', password='password123')
        today = date.today()
        prev_month = add_months(today.replace(day=1), -1)
        prev_month_key = f'{prev_month.year:04d}-{prev_month.month:02d}'

        # Cria título vencido e quitado no mês anterior para validar drill-down histórico
        past_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=prev_month,
            first_payment_date=prev_month + timedelta(days=5),
        )
        past_np = past_loan.payments.first()
        PromissoryPaymentService.settle(
            payment=past_np,
            received_amount=past_np.amount,
            paid_date=prev_month + timedelta(days=5),
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )

        # Cria título vencido fora do mês filtrado para conferir que o badge global não vaza
        overdue_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today - timedelta(days=10),
            first_payment_date=today - timedelta(days=3),
        )
        self.assertIsNotNone(overdue_loan.pk)

        dash_resp = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(dash_resp.status_code, 200)
        dash_html = dash_resp.content.decode()
        self.assertIn('dashboard-chart-data', dash_html)
        self.assertIn('djangiotaCashflowChart', dash_html)
        self.assertIn(f'?month={prev_month_key}', dash_html)
        # Coordenadas SVG devem usar ponto decimal mesmo sob LANGUAGE_CODE='pt-br'
        self.assertNotRegex(dash_html, r'<rect[^>]+(x|y|width|height)="[0-9]+,[0-9]+"')
        self.assertEqual(len(dash_resp.context['chart_y_ticks']), 5)
        self.assertEqual(len(dash_resp.context['chart_months']), 6)

        # Drill-down sem ?tab abre automaticamente em tab='all' e exibe o título pago
        drill_resp = self.client.get(
            f"{reverse('promissory-list')}?month={prev_month_key}"
        )
        self.assertEqual(drill_resp.status_code, 200)
        self.assertEqual(drill_resp.context['tab'], 'all')
        self.assertEqual(drill_resp.context['month_filter'], prev_month_key)
        drill_pks = {p.pk for p in drill_resp.context['promissories']}
        self.assertIn(past_np.pk, drill_pks)
        drill_html = drill_resp.content.decode()
        self.assertIn('Período:', drill_html)
        self.assertIn('Todas do período', drill_html)
        # Sidebar mantém contagem global de atrasadas (não zerada pelo mês filtrado)
        self.assertEqual(drill_resp.context['nav_overdue_promissories_count'], 1)

        # Parâmetros ?month inválidos ou extremos (0000-01 / 9999-12) são ignorados sem erro 500
        for bad_month in ('2026-99', '0000-01', '9999-12'):
            bad_resp = self.client.get(f"{reverse('promissory-list')}?month={bad_month}")
            self.assertEqual(bad_resp.status_code, 200)
            self.assertEqual(bad_resp.context['month_filter'], '')
            self.assertEqual(bad_resp.context['tab'], 'open')

    def test_mobile_drawer_active_states_and_stacked_cards(self):
        self.client.login(username='ux06_a', password='password123')
        first_np = self.loan_a.payments.order_by('installment_number').first()

        # Sub-rotas destacam drawer mobile + desktop com aria-current="page"
        detail_html = self.client.get(
            reverse('loan-detail', args=(self.loan_a.pk,))
        ).content.decode()
        self.assertGreaterEqual(detail_html.count('aria-current="page"'), 2)

        settle_html = self.client.get(
            reverse('promissory-settle', args=(first_np.pk,))
        ).content.decode()
        self.assertGreaterEqual(settle_html.count('aria-current="page"'), 2)

        # Listagens possuem cards mobile (sm:hidden) + tabela desktop (hidden sm:block)
        for url_name in ('promissory-list', 'loan-list', 'customers:client_list'):
            html = self.client.get(reverse(url_name)).content.decode()
            self.assertIn('sm:hidden', html)
            self.assertIn('hidden sm:block', html)

    def test_global_search_command_palette_and_tenant_isolation(self):
        self.client.login(username='ux06_a', password='password123')
        search_url = reverse('global-search')

        # 1) Command Palette presente no layout autenticado com empresa ativa
        dash_html = self.client.get(reverse('loan-dashboard')).content.decode()
        self.assertIn('djangiotaCommandPalette', dash_html)
        self.assertIn('open-command-palette', dash_html)
        self.assertIn(search_url, dash_html)

        # 2) Query vazia retorna atalhos rápidos sem consultar clientes/borderôs/promissórias
        with CaptureQueriesContext(connection) as ctx:
            empty_resp = self.client.get(search_url)
        self.assertEqual(empty_resp.status_code, 200)
        business_queries = [
            q['sql']
            for q in ctx.captured_queries
            if any(
                tbl in q['sql']
                for tbl in ('customers_debtor', 'loans_loan', 'loans_loanpayment')
            )
        ]
        self.assertEqual(len(business_queries), 0)
        empty_html = empty_resp.content.decode()
        self.assertIn('Atalhos rápidos', empty_html)
        self.assertIn('Emitir novo borderô', empty_html)

        # 3) Busca por nome retorna resultados da carteira A em <= 3 queries e NUNCA vaza carteira B
        with CaptureQueriesContext(connection) as qctx:
            resp_name = self.client.get(search_url, {'q': 'Marina'}, HTTP_HX_REQUEST='true')
        self.assertEqual(resp_name.status_code, 200)
        self.assertIn('no-store', resp_name.headers.get('Cache-Control', ''))
        search_business_queries = [
            q['sql']
            for q in qctx.captured_queries
            if any(
                tbl in q['sql']
                for tbl in ('customers_debtor', 'loans_loan', 'loans_loanpayment')
            )
        ]
        self.assertLessEqual(len(search_business_queries), 3)
        html_name = resp_name.content.decode()
        self.assertIn('Marina Oliveira', html_name)
        self.assertIn(self.loan_a.display_code, html_name)
        first_np = self.loan_a.payments.order_by('installment_number').first()
        self.assertIn(first_np.display_code, html_name)
        self.assertNotIn('Marina Secreta B', html_name)
        self.assertNotIn(f'cmd-loan-{self.loan_b.pk}', html_name)
        self.assertNotIn(f'cmd-debtor-{self.debtor_b.pk}', html_name)

        # 4) Busca por CPF formatado localiza cliente
        resp_doc = self.client.get(search_url, {'q': '123.456.789-01'})
        self.assertEqual(resp_doc.status_code, 200)
        self.assertIn('Marina Oliveira', resp_doc.content.decode())

        # 5) Busca por finalidade/cliente exclusivos da carteira B não retorna nada para usuário A
        resp_cross = self.client.get(search_url, {'q': 'Operacao confidencial B'})
        self.assertEqual(resp_cross.status_code, 200)
        self.assertIn('Nenhum resultado', resp_cross.content.decode())
        self.assertNotIn('Marina Secreta B', resp_cross.content.decode())

        # 6) Promissórias canceladas não aparecem na busca global
        cancel_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=date.today(),
            first_payment_date=date.today() + timedelta(days=10),
        )
        cancelled_np = cancel_loan.payments.first()
        cancel_bordero(cancel_loan, user=self.user_a, reason='Cancelado teste')
        resp_cancelled = self.client.get(search_url, {'q': cancelled_np.display_code})
        self.assertEqual(resp_cancelled.status_code, 200)
        cancelled_html = resp_cancelled.content.decode()
        self.assertIn('Nenhum resultado', cancelled_html)
        self.assertNotIn(f'cmd-payment-{cancelled_np.pk}', cancelled_html)


class PixEmvAndPublicPromissoryTests(TestCase):
    """Testes para FEAT-01 (#32): BR Code EMV, CRC16-CCITT, QR SVG, Via Pública e WhatsApp."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user_a = User.objects.create_user(username='pix_loan_a', password='password123')
        self.company_a = Company.objects.create(
            name='Tubarão Crédito & Fomento',
            pix_key_type=Company.PIX_KEY_CPF,
            pix_key='52998224725',
            pix_beneficiary_name='TUBARAO CREDITO FOMENTO',
            pix_city='SAO PAULO',
        )
        CompanyMembership.objects.create(user=self.user_a, company=self.company_a, role='owner')
        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Carlos Pagador',
            document='52998224725',
            whatsapp='11999998888',
        )

        self.user_b = User.objects.create_user(username='pix_loan_b', password='password123')
        self.company_b = Company.objects.create(name='Carteira Sem PIX')
        CompanyMembership.objects.create(user=self.user_b, company=self.company_b, role='owner')
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Joana Sem Pix',
            whatsapp='11977776666',
        )

    def test_crc16_ccitt_and_emv_brcode_payload_normalization(self):
        import base64

        from apps.loans.services.pix import (
            PIX_KEY_PHONE,
            build_pix_brcode,
            crc16_ccitt,
            format_pix_key_display,
            generate_qr_svg_data_uri,
            sanitize_bacen_text,
            sanitize_txid,
            verify_crc16,
        )

        # Telefone internacional não-BR preserva código original (não formata como BR)
        self.assertEqual(
            format_pix_key_display(PIX_KEY_PHONE, '+14155552671'),
            '+14155552671',
        )
        self.assertEqual(
            format_pix_key_display(PIX_KEY_PHONE, '+5511987654321'),
            '+55 (11) 98765-4321',
        )

        # build_pix_brcode rejeita caracteres de controle, espaços, valor negativo e não-numérico
        with self.assertRaises(ValueError):
            build_pix_brcode(
                pix_key='52998224725\n',
                beneficiary_name='TESTE',
                city='SAO PAULO',
            )
        with self.assertRaises(ValueError):
            build_pix_brcode(
                pix_key='529 98224725',
                beneficiary_name='TESTE',
                city='SAO PAULO',
            )
        with self.assertRaises(ValueError):
            build_pix_brcode(
                pix_key='52998224725',
                beneficiary_name='TESTE',
                city='SAO PAULO',
                amount=Decimal('-10.00'),
            )
        with self.assertRaises(ValueError):
            build_pix_brcode(
                pix_key='52998224725',
                beneficiary_name='TESTE',
                city='SAO PAULO',
                amount='invalido',
            )

        # Vetor de teste oficial CRC-16/CCITT-FALSE ("123456789" -> 0x29B1)
        self.assertEqual(crc16_ccitt('123456789'), '29B1')

        # Normalização de acentos e limites BACEN (25 nome, 15 cidade, 25 alnum txid)
        self.assertEqual(
            sanitize_bacen_text('João & Cia Crédito Especial Muito Longo', max_len=25),
            'JOAO CIA CREDITO ESPECIAL',
        )
        self.assertEqual(
            sanitize_bacen_text('São José dos Campos', max_len=15),
            'SAO JOSE DOS CA',
        )
        self.assertEqual(sanitize_txid('NP-2026-0012-02/03'), 'NP202600120203')
        self.assertEqual(sanitize_txid('---'), '***')

        payload = build_pix_brcode(
            pix_key='52998224725',
            beneficiary_name='Tubarão Crédito Ação',
            city='São Paulo',
            amount=Decimal('1250.50'),
            txid='NP-2026-0012-01/03',
        )
        self.assertTrue(payload.startswith('000201'))
        self.assertIn('0014br.gov.bcb.pix011152998224725', payload)
        self.assertIn('52040000', payload)
        self.assertIn('5303986', payload)
        self.assertIn('54071250.50', payload)
        self.assertIn('5802BR', payload)
        self.assertIn('5920TUBARAO CREDITO ACAO', payload)
        self.assertIn('6009SAO PAULO', payload)
        self.assertIn('62180514NP202600120103', payload)
        self.assertTrue(verify_crc16(payload))

        # Alterar 1 caractere invalida o CRC16
        tampered = payload[:-5] + ('0' if payload[-5] != '0' else '1') + payload[-4:]
        self.assertFalse(verify_crc16(tampered))

        # QR Code SVG vetorial em data URI base64 (sem |safe)
        qr_uri = generate_qr_svg_data_uri(payload)
        self.assertTrue(qr_uri.startswith('data:image/svg+xml;base64,'))
        svg_xml = base64.b64decode(qr_uri.split(',', 1)[1]).decode('utf-8')
        self.assertIn('<svg', svg_xml)
        self.assertIn('viewBox=', svg_xml)

    def test_public_promissory_renders_pix_only_when_open_and_configured(self):
        from apps.loans.services.pix import verify_crc16

        today = date.today()
        # Empréstimo com 1ª parcela atrasada (gera multa/mora sugerida) e 2ª a vencer
        loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=5),
            late_fee_percent=Decimal('2.00'),
            daily_interest_percent=Decimal('0.100'),
        )
        overdue_np = loan_a.payments.order_by('installment_number').first()

        # 1) Parcela atrasada aberta com PIX configurado -> 1 única query SQL e exibe card PIX
        with self.assertNumQueries(1):
            resp_open = self.client.get(
                reverse('public-promissory-view', args=(overdue_np.public_token,))
            )
        self.assertEqual(resp_open.status_code, 200)
        pix_charge = resp_open.context['pix_charge']
        self.assertIsNotNone(pix_charge)
        expected_total = overdue_np.estimated_total_to_pay(today)
        self.assertEqual(pix_charge.amount, expected_total)
        self.assertTrue(pix_charge.includes_estimated_fees)
        self.assertTrue(verify_crc16(pix_charge.payload))
        self.assertIn(f'{expected_total:.2f}', pix_charge.payload)

        html_open = resp_open.content.decode()
        self.assertIn('Pagar via PIX', html_open)
        self.assertIn('Copiar PIX Copia e Cola', html_open)
        self.assertIn('data:image/svg+xml;base64,', html_open)
        self.assertIn(pix_charge.payload, html_open)

        # 2) Baixa parcial atualiza o valor do PIX para o saldo restante
        PromissoryPaymentService.settle(
            payment=overdue_np,
            received_amount=Decimal('200.00'),
            paid_date=today,
            late_fee_amount=Decimal('10.00'),
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        overdue_np.refresh_from_db()
        resp_partial = self.client.get(
            reverse('public-promissory-view', args=(overdue_np.public_token,))
        )
        self.assertEqual(resp_partial.context['pix_charge'].amount, Decimal('310.00'))

        # 3) Após quitação total -> card PIX desaparece da Via Pública
        PromissoryPaymentService.settle(
            payment=overdue_np,
            received_amount=Decimal('310.00'),
            paid_date=today,
            late_fee_amount=Decimal('10.00'),
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        resp_paid = self.client.get(
            reverse('public-promissory-view', args=(overdue_np.public_token,))
        )
        self.assertEqual(resp_paid.status_code, 200)
        self.assertIsNone(resp_paid.context['pix_charge'])
        self.assertNotIn('Pagar via PIX', resp_paid.content.decode())

        # 4) Empresa B sem PIX configurado -> não exibe card PIX nem vaza PIX da empresa A
        loan_b = emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=10),
        )
        np_b = loan_b.payments.first()
        resp_no_pix = self.client.get(
            reverse('public-promissory-view', args=(np_b.public_token,))
        )
        self.assertEqual(resp_no_pix.status_code, 200)
        self.assertIsNone(resp_no_pix.context['pix_charge'])
        html_no_pix = resp_no_pix.content.decode()
        self.assertNotIn('Pagar via PIX', html_no_pix)
        self.assertNotIn('52998224725', html_no_pix)

    def test_whatsapp_collection_includes_pix_brcode_when_configured(self):
        from urllib.parse import unquote

        today = date.today()
        loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=5),
        )
        np_a = loan_a.payments.first()

        self.client.login(username='pix_loan_a', password='password123')
        with CaptureQueriesContext(connection) as wa_ctx:
            wa_resp = self.client.get(reverse('promissory-whatsapp', args=(np_a.pk,)))
        self.assertEqual(wa_resp.status_code, 302)
        wa_business_queries = [
            q['sql']
            for q in wa_ctx.captured_queries
            if 'loans_loanpayment' in q['sql'] or 'loans_loan' in q['sql']
        ]
        self.assertEqual(len(wa_business_queries), 1)
        decoded_url = unquote(wa_resp['Location'])
        self.assertIn('Pagamento via PIX (R$ 600,00)', decoded_url)
        self.assertIn('529.982.247-25', decoded_url)
        self.assertIn('0014br.gov.bcb.pix011152998224725', decoded_url)

        # Carteira sem PIX não inclui bloco PIX na cobrança WhatsApp
        loan_b = emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=5),
        )
        np_b = loan_b.payments.first()
        self.client.login(username='pix_loan_b', password='password123')
        wa_resp_b = self.client.get(reverse('promissory-whatsapp', args=(np_b.pk,)))
        self.assertEqual(wa_resp_b.status_code, 302)
        self.assertNotIn('br.gov.bcb.pix', unquote(wa_resp_b['Location']))


class PaymentTransactionLedgerTests(TestCase):
    """Testes para FEAT-02 (#33): Ledger de recebimentos, recibos, comprovante e estorno."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user_a = User.objects.create_user(username='ledger_a', password='password123')
        self.company_a = Company.objects.create(name='Carteira Ledger A')
        CompanyMembership.objects.create(user=self.user_a, company=self.company_a, role='owner')
        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Fernanda Ledger',
            document='52998224725',
            whatsapp='11988881111',
        )

        self.user_b = User.objects.create_user(username='ledger_b', password='password123')
        self.company_b = Company.objects.create(name='Carteira Ledger B')
        CompanyMembership.objects.create(user=self.user_b, company=self.company_b, role='owner')

        today = date.today()
        self.loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=add_months(today.replace(day=1), -1),
            first_payment_date=today + timedelta(days=5),
        )
        self.payment_a = self.loan_a.payments.first()

    def test_partial_payments_across_months_dashboard_cashflow_and_granular_reversal(self):
        from apps.loans.models import PaymentTransaction

        today = date.today()
        prev_month = add_months(today.replace(day=1), -1)
        prev_pay_date = prev_month + timedelta(days=4)
        curr_pay_date = today

        # Baixa parcial 1 no mês passado via PIX (R$ 400,00)
        res1 = PromissoryPaymentService.settle(
            payment=self.payment_a,
            received_amount=Decimal('400.00'),
            paid_date=prev_pay_date,
            payment_method=LoanPayment.METHOD_PIX,
            notes='Entrada parcial PIX',
            user=self.user_a,
        )
        tx1 = res1.transaction
        self.assertIsNotNone(tx1)
        self.assertTrue(tx1.receipt_code.startswith(f'REC-{prev_pay_date.year}-'))

        # Baixa parcial 2 no mês atual em Dinheiro (R$ 600,00) -> quita a NP e o Borderô
        res2 = PromissoryPaymentService.settle(
            payment=self.payment_a,
            received_amount=Decimal('600.00'),
            paid_date=curr_pay_date,
            payment_method=LoanPayment.METHOD_CASH,
            notes='Saldo restante dinheiro',
            user=self.user_a,
        )
        tx2 = res2.transaction
        self.assertIsNotNone(tx2)
        self.assertNotEqual(tx1.receipt_code, tx2.receipt_code)

        self.payment_a.refresh_from_db()
        self.loan_a.refresh_from_db()
        self.debtor_a.refresh_from_db()
        self.assertEqual(self.payment_a.status, LoanPayment.STATUS_PAID)
        self.assertEqual(self.payment_a.paid_amount, Decimal('1000.00'))
        self.assertEqual(self.loan_a.status, Loan.STATUS_PAID)
        score_after_full = self.debtor_a.trust_score
        self.assertGreater(score_after_full, 500)

        # Dashboard contabiliza R$ 400 no mês anterior e R$ 600 no mês atual (não R$ 1.000 no atual)
        self.client.login(username='ledger_a', password='password123')
        dash_resp = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertEqual(dash_resp.context['stats']['received_this_month'], Decimal('600.00'))
        months_by_key = {m['month_key']: m for m in dash_resp.context['chart_months']}
        prev_key = f'{prev_month.year:04d}-{prev_month.month:02d}'
        curr_key = f'{today.year:04d}-{today.month:02d}'
        self.assertEqual(months_by_key[prev_key]['received'], Decimal('400.00'))
        self.assertEqual(months_by_key[curr_key]['received'], Decimal('600.00'))

        # Drill-down por mês encontra a promissória em AMBOS os meses sem duplicar contagem
        prev_drill = self.client.get(f"{reverse('promissory-list')}?month={prev_key}")
        self.assertEqual(prev_drill.context['counts']['all'], 1)
        curr_drill = self.client.get(f"{reverse('promissory-list')}?month={curr_key}")
        self.assertEqual(curr_drill.context['counts']['all'], 1)

        # Estorno granular APENAS do lançamento 2 (R$ 600) via POST
        rev_resp = self.client.post(reverse('receipt-reverse', args=(tx2.pk,)))
        self.assertRedirects(rev_resp, reverse('loan-detail', args=(self.loan_a.pk,)))

        tx1.refresh_from_db()
        tx2.refresh_from_db()
        self.payment_a.refresh_from_db()
        self.loan_a.refresh_from_db()
        self.debtor_a.refresh_from_db()

        self.assertTrue(tx1.is_active)
        self.assertTrue(tx2.is_reversed)
        self.assertEqual(tx2.reversed_by, self.user_a)
        self.assertEqual(self.payment_a.status, LoanPayment.STATUS_PARTIALLY_PAID)
        self.assertEqual(self.payment_a.paid_amount, Decimal('400.00'))
        self.assertEqual(self.payment_a.paid_date, prev_pay_date)
        self.assertEqual(self.payment_a.payment_method, LoanPayment.METHOD_PIX)
        self.assertEqual(self.loan_a.status, Loan.STATUS_ACTIVE)
        # Pontos da quitação foram revertidos ao reabrir a parcela
        self.assertEqual(self.debtor_a.trust_score, 500)

        # Dashboard após estorno granular: mês atual volta a R$ 0,00; mês anterior mantém R$ 400,00
        dash_after = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(dash_after.context['stats']['received_this_month'], Decimal('0.00'))
        months_after = {m['month_key']: m for m in dash_after.context['chart_months']}
        self.assertEqual(months_after[prev_key]['received'], Decimal('400.00'))

        # Re-estornar tx2 falha com ValidationError
        with self.assertRaises(ValidationError):
            PromissoryPaymentService.reverse_transaction(tx=tx2, user=self.user_a)

        # Ambas as transações permanecem na trilha de auditoria do banco
        self.assertEqual(PaymentTransaction.objects.filter(payment=self.payment_a).count(), 2)

    def test_proof_file_upload_validation_secure_serving_and_digital_receipts(self):
        import tempfile
        from urllib.parse import unquote

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from apps.loans.models import PaymentTransaction

        valid_png = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
        spoofed_png = b'<html><script>alert(1)</script></html>'

        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                self.client.login(username='ledger_a', password='password123')
                settle_url = reverse('promissory-settle', args=(self.payment_a.pk,))

                # 1) Arquivo .png adulterado (magic bytes HTML) é rejeitado
                bad_resp = self.client.post(
                    settle_url,
                    {
                        'received_amount': '300,00',
                        'paid_date': date.today().isoformat(),
                        'late_fee_amount': '0,00',
                        'discount_amount': '0,00',
                        'payment_method': LoanPayment.METHOD_PIX,
                        'proof_file': SimpleUploadedFile(
                            'fake.png', spoofed_png, content_type='image/png'
                        ),
                    },
                )
                self.assertEqual(bad_resp.status_code, 200)
                self.assertIn('proof_file', bad_resp.context['form'].errors)
                self.assertEqual(PaymentTransaction.objects.count(), 0)

                # 2) Extensão proibida (.svg) é rejeitada
                svg_resp = self.client.post(
                    settle_url,
                    {
                        'received_amount': '300,00',
                        'paid_date': date.today().isoformat(),
                        'late_fee_amount': '0,00',
                        'discount_amount': '0,00',
                        'payment_method': LoanPayment.METHOD_PIX,
                        'proof_file': SimpleUploadedFile(
                            'x.svg', b'<svg></svg>', content_type='image/svg+xml'
                        ),
                    },
                )
                self.assertEqual(svg_resp.status_code, 200)
                self.assertIn('proof_file', svg_resp.context['form'].errors)

                # 3) Comprovante PNG válido é salvo e redireciona com banner de recibo
                ok_resp = self.client.post(
                    settle_url,
                    {
                        'received_amount': '300,00',
                        'paid_date': date.today().isoformat(),
                        'late_fee_amount': '0,00',
                        'discount_amount': '0,00',
                        'payment_method': LoanPayment.METHOD_PIX,
                        'notes': 'Comprovante enviado',
                        'proof_file': SimpleUploadedFile(
                            'comprovante.png', valid_png, content_type='image/png'
                        ),
                    },
                )
                self.assertRedirects(
                    ok_resp,
                    reverse('loan-detail', args=(self.loan_a.pk,)),
                    fetch_redirect_response=False,
                )
                tx = PaymentTransaction.objects.get(payment=self.payment_a)
                self.assertTrue(bool(tx.proof_file.name))

                # Banner pós-baixa aparece no detalhe do borderô com botão de WhatsApp do recibo
                detail_resp = self.client.get(reverse('loan-detail', args=(self.loan_a.pk,)))
                detail_html = detail_resp.content.decode()
                self.assertIn('Recibo Digital pronto para envio', detail_html)
                self.assertIn(tx.display_code, detail_html)
                self.assertIn(reverse('receipt-proof', args=(tx.pk,)), detail_html)
                # 2º GET não repete o banner one-shot
                detail_resp_2 = self.client.get(reverse('loan-detail', args=(self.loan_a.pk,)))
                self.assertNotIn('Recibo Digital pronto para envio', detail_resp_2.content.decode())

                # Download autenticado do comprovante pela empresa A funciona com headers seguros
                proof_resp = self.client.get(reverse('receipt-proof', args=(tx.pk,)))
                self.assertEqual(proof_resp.status_code, 200)
                self.assertEqual(proof_resp['Content-Type'], 'image/png')
                self.assertEqual(proof_resp['X-Content-Type-Options'], 'nosniff')
                self.assertIn('no-store', proof_resp['Cache-Control'])
                proof_resp.close()

                # Recibo A4 + WhatsApp funcionam para a empresa A
                print_resp = self.client.get(reverse('receipt-print', args=(tx.pk,)))
                self.assertEqual(print_resp.status_code, 200)
                self.assertIn(tx.display_code, print_resp.content.decode())
                self.assertIn('R$ 300,00', print_resp.content.decode())

                wa_resp = self.client.get(reverse('receipt-whatsapp', args=(tx.pk,)))
                self.assertEqual(wa_resp.status_code, 302)
                decoded_wa = unquote(wa_resp['Location'])
                self.assertIn(tx.display_code, decoded_wa)
                self.assertIn(reverse('public-receipt-view', args=(tx.public_token,)), decoded_wa)

                # Isolamento multi-tenant: usuário B recebe 404 em comprovante, recibo e estorno
                self.client.login(username='ledger_b', password='password123')
                self.assertEqual(
                    self.client.get(reverse('receipt-proof', args=(tx.pk,))).status_code, 404
                )
                self.assertEqual(
                    self.client.get(reverse('receipt-print', args=(tx.pk,))).status_code, 404
                )
                self.assertEqual(
                    self.client.post(reverse('receipt-reverse', args=(tx.pk,))).status_code, 404
                )

                # Via Pública do Recibo (/recibo/<token>/) acessível anonimamente com LGPD
                self.client.logout()
                pub_resp = self.client.get(
                    reverse('public-receipt-view', args=(tx.public_token,))
                )
                self.assertEqual(pub_resp.status_code, 200)
                self.assertIn('noindex', pub_resp['X-Robots-Tag'])
                self.assertIn('no-store', pub_resp['Cache-Control'])
                self.assertEqual(pub_resp['Referrer-Policy'], 'no-referrer')
                pub_html = pub_resp.content.decode()
                self.assertIn(tx.display_code, pub_html)
                self.assertIn('R$ 300,00', pub_html)
                self.assertIn('***.982.247-**', pub_html)
                self.assertNotIn('52998224725', pub_html)
                self.assertNotIn('comprovante', pub_html.lower().split('comprovante oficial')[0])

    def test_backfill_migration_creates_transactions_idempotently(self):
        from importlib import import_module

        from django.apps import apps as django_apps

        from apps.loans.models import PaymentTransaction

        backfill_mod = import_module('apps.loans.migrations.0007_backfill_payment_transactions')
        today = date.today()

        # Simula pagamento legado já marcado como pago sem PaymentTransaction
        self.payment_a.status = LoanPayment.STATUS_PAID
        self.payment_a.paid_amount = Decimal('1000.00')
        self.payment_a.paid_date = today
        self.payment_a.payment_method = LoanPayment.METHOD_TRANSFER
        self.payment_a.save()
        self.assertEqual(PaymentTransaction.objects.filter(payment=self.payment_a).count(), 0)

        backfill_mod.backfill_payment_transactions(django_apps, None)
        txs = list(PaymentTransaction.objects.filter(payment=self.payment_a))
        self.assertEqual(len(txs), 1)
        self.assertEqual(txs[0].amount, Decimal('1000.00'))
        self.assertEqual(txs[0].payment_method, LoanPayment.METHOD_TRANSFER)
        self.assertTrue(txs[0].receipt_code.startswith(f'REC-{today.year}-'))

        # Reexecutar backfill é 100% idempotente (não duplica registros)
        backfill_mod.backfill_payment_transactions(django_apps, None)
        self.assertEqual(PaymentTransaction.objects.filter(payment=self.payment_a).count(), 1)

    def test_granular_reversal_edge_cases_fee_waiver_re_settlement_and_cancelled_receipt(self):
        from apps.loans.models import PaymentTransaction

        today = date.today()

        # 1) Regressão contábil: tx1 (+50 multa) -> tx2 (-50 zerou multa) -> estorna tx1 ->
        #    tx3 (+20 nova multa) NÃO pode ser engolida pelo -50 da tx2
        tx1 = PromissoryPaymentService.settle(
            payment=self.payment_a,
            received_amount=Decimal('400.00'),
            paid_date=today,
            late_fee_amount=Decimal('50.00'),
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        ).transaction
        tx2 = PromissoryPaymentService.settle(
            payment=self.payment_a,
            received_amount=Decimal('200.00'),
            paid_date=today,
            late_fee_amount=Decimal('0.00'),
            payment_method=LoanPayment.METHOD_CASH,
            user=self.user_a,
        ).transaction
        self.payment_a.refresh_from_db()
        self.assertEqual(self.payment_a.late_fee_amount, Decimal('0.00'))

        # Estornar tx2 que zerou multa restaura multa de R$ 50 da tx1
        PromissoryPaymentService.reverse_transaction(tx=tx2, user=self.user_a)
        self.payment_a.refresh_from_db()
        self.assertEqual(self.payment_a.late_fee_amount, Decimal('50.00'))
        self.assertEqual(self.payment_a.paid_amount, Decimal('400.00'))

        # Refaz tx2b zerando multa, depois estorna tx1 e aplica tx3 com nova multa de R$ 20
        tx2b = PromissoryPaymentService.settle(
            payment=self.payment_a,
            received_amount=Decimal('200.00'),
            paid_date=today,
            late_fee_amount=Decimal('0.00'),
            payment_method=LoanPayment.METHOD_CASH,
            user=self.user_a,
        ).transaction
        PromissoryPaymentService.reverse_transaction(tx=tx1, user=self.user_a)
        PromissoryPaymentService.settle(
            payment=self.payment_a,
            received_amount=Decimal('100.00'),
            paid_date=today,
            late_fee_amount=Decimal('20.00'),
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        self.payment_a.refresh_from_db()
        self.assertEqual(self.payment_a.late_fee_amount, Decimal('20.00'))
        self.assertEqual(self.payment_a.paid_amount, Decimal('300.00'))

        # 2) Re-quitação após estorno parcial restaura PAID + score
        PromissoryPaymentService.settle(
            payment=self.payment_a,
            received_amount=Decimal('720.00'),
            paid_date=today,
            late_fee_amount=Decimal('20.00'),
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        self.payment_a.refresh_from_db()
        self.loan_a.refresh_from_db()
        self.debtor_a.refresh_from_db()
        self.assertEqual(self.payment_a.status, LoanPayment.STATUS_PAID)
        self.assertEqual(self.loan_a.status, Loan.STATUS_PAID)
        self.assertGreater(self.debtor_a.trust_score, 500)

        # 3) Estorno da única transação de uma parcela devolve status PENDING/OVERDUE limpo
        single_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=10),
        )
        single_np = single_loan.payments.first()
        only_tx = PromissoryPaymentService.settle(
            payment=single_np,
            received_amount=Decimal('200.00'),
            paid_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        ).transaction
        PromissoryPaymentService.reverse_transaction(tx=only_tx, user=self.user_a)
        single_np.refresh_from_db()
        self.assertEqual(single_np.status, LoanPayment.STATUS_PENDING)
        self.assertIsNone(single_np.paid_amount)
        self.assertIsNone(single_np.paid_date)
        self.assertEqual(single_np.payment_method, '')

        # Recibo público de lançamento estornado exibe alerta de estorno e WA bloqueia envio
        pub_rev_html = self.client.get(
            reverse('public-receipt-view', args=(only_tx.public_token,))
        ).content.decode()
        self.assertIn('RECIBO ESTORNADO', pub_rev_html)
        self.assertIn('Valor estornado', pub_rev_html)

        self.client.login(username='ledger_a', password='password123')
        wa_rev = self.client.get(reverse('receipt-whatsapp', args=(only_tx.pk,)))
        self.assertRedirects(wa_rev, reverse('loan-detail', args=(single_loan.pk,)))

        # Isolamento multi-tenant em receipt-whatsapp
        self.client.login(username='ledger_b', password='password123')
        self.assertEqual(
            self.client.get(reverse('receipt-whatsapp', args=(tx2b.pk,))).status_code, 404
        )

        # 4) Cancelar borderô com pagamento parcial bloqueia estorno e recibo público mostra
        #    "Parcela cancelada" (nunca "Parcela 100% quitada")
        cancel_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=10),
        )
        cancel_np = cancel_loan.payments.first()
        cancel_tx = PromissoryPaymentService.settle(
            payment=cancel_np,
            received_amount=Decimal('250.00'),
            paid_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        ).transaction
        cancel_bordero(cancel_loan, user=self.user_a, reason='Cancelamento teste')

        with self.assertRaises(ValidationError):
            PromissoryPaymentService.reverse_transaction(tx=cancel_tx, user=self.user_a)

        pub_cancel_html = self.client.get(
            reverse('public-receipt-view', args=(cancel_tx.public_token,))
        ).content.decode()
        self.assertIn('Parcela cancelada', pub_cancel_html)
        self.assertNotIn('Parcela 100% quitada', pub_cancel_html)

        # 5) Baixa em lote gera PaymentTransaction no ledger para cada parcela liquidada
        batch_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=5),
        )
        batch_ids = [str(p.pk) for p in batch_loan.payments.all()]
        self.client.login(username='ledger_a', password='password123')
        self.client.post(
            reverse('promissory-batch-settle'),
            {
                'payment_ids': batch_ids,
                'paid_date': today.isoformat(),
                'payment_method': LoanPayment.METHOD_PIX,
                'apply_suggested_fees': 'on',
            },
        )
        self.assertEqual(
            PaymentTransaction.objects.filter(
                payment__loan=batch_loan, reversed_at__isnull=True
            ).count(),
            2,
        )

    def test_proof_validator_limits_formats_and_byte_integrity(self):
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from apps.loans.validators import MAX_PROOF_FILE_SIZE_BYTES, validate_proof_file

        # Arquivo vazio (0 bytes) e > 5 MB rejeitados
        with self.assertRaises(ValidationError):
            validate_proof_file(
                SimpleUploadedFile('vazio.pdf', b'', content_type='application/pdf')
            )
        oversized = b'%PDF-1.4' + (b'0' * MAX_PROOF_FILE_SIZE_BYTES)
        with self.assertRaises(ValidationError):
            validate_proof_file(
                SimpleUploadedFile('grande.pdf', oversized, content_type='application/pdf')
            )

        # JPG, WEBP e PDF válidos passam validação e preservam bytes exatos após cursor reset
        valid_samples = [
            ('foto.jpg', b'\xff\xd8\xff\xe0' + b'A' * 32, 'image/jpeg'),
            ('recibo.webp', b'RIFF\x24\x00\x00\x00WEBP' + b'B' * 24, 'image/webp'),
            ('comprovante.pdf', b'%PDF-1.4\n%test-pdf-payload', 'application/pdf'),
        ]
        for fname, payload, ctype in valid_samples:
            fobj = SimpleUploadedFile(fname, payload, content_type=ctype)
            validate_proof_file(fobj)
            self.assertEqual(fobj.read(), payload)

        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                pdf_bytes = b'%PDF-1.4\n%comprovante-exato-bytes'
                tx = PromissoryPaymentService.settle(
                    payment=self.payment_a,
                    received_amount=Decimal('250.00'),
                    paid_date=date.today(),
                    payment_method=LoanPayment.METHOD_PIX,
                    proof_file=SimpleUploadedFile(
                        'comp.pdf', pdf_bytes, content_type='application/pdf'
                    ),
                    user=self.user_a,
                ).transaction
                self.client.login(username='ledger_a', password='password123')
                resp = self.client.get(reverse('receipt-proof', args=(tx.pk,)))
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp['Content-Type'], 'application/pdf')
                served_bytes = b''.join(resp.streaming_content)
                resp.close()
                self.assertEqual(served_bytes, pdf_bytes)


class BorderoRenegotiationTests(TestCase):
    """Testes completos do fluxo formal de renegociação / refinanciamento (Issue #34 / FEAT-03)."""

    def setUp(self):
        self.company_a = Company.objects.create(name='Carteira Reneg A')
        self.company_b = Company.objects.create(name='Carteira Reneg B')
        self.user_a = User.objects.create_user(username='reneg_a', password='password123')
        self.user_b = User.objects.create_user(username='reneg_b', password='password123')
        CompanyMembership.objects.create(user=self.user_a, company=self.company_a, role='owner')
        CompanyMembership.objects.create(user=self.user_b, company=self.company_b, role='owner')
        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Carlos Renegociado',
            whatsapp='11988887777',
            trust_score=600,
        )
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Outro Cliente B',
        )
        today = date.today()
        self.loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=3,
            loan_date=today - timedelta(days=45),
            first_payment_date=today - timedelta(days=15),
        )

    def test_renegotiate_without_entry_updates_statuses_links_and_trust_score(self):
        from apps.customers.models import TrustScoreEvent

        payments = list(self.loan_a.payments.order_by('installment_number'))
        # Quita a 1ª parcela antes da renegociação
        PromissoryPaymentService.settle(
            payment=payments[0],
            received_amount=payments[0].amount,
            paid_date=payments[0].due_date,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        self.debtor_a.refresh_from_db()
        score_before = self.debtor_a.trust_score
        expected_open = payments[1].remaining_amount + payments[2].remaining_amount

        self.client.login(username='reneg_a', password='password123')
        today = date.today()
        resp = self.client.post(
            reverse('bordero-renegotiate', args=(self.loan_a.pk,)),
            data={
                'loan_date': today.isoformat(),
                'charges_amount': '0,00',
                'discount_amount': '0,00',
                'entry_amount': '0,00',
                'entry_payment_method': LoanPayment.METHOD_PIX,
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '5.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': 4,
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'notes': 'Acordo em 4x sem entrada.',
            },
        )
        self.assertEqual(resp.status_code, 302)

        self.loan_a.refresh_from_db()
        self.assertEqual(self.loan_a.status, Loan.STATUS_RENEGOTIATED)
        self.assertIsNotNone(self.loan_a.renegotiated_at)
        self.assertEqual(self.loan_a.renegotiated_by, self.user_a)
        self.assertEqual(self.loan_a.remaining_amount, Decimal('0.00'))

        # Parcela 1 permanece paga; parcelas 2 e 3 viram canceladas
        refreshed = list(self.loan_a.payments.order_by('installment_number'))
        self.assertEqual(refreshed[0].status, LoanPayment.STATUS_PAID)
        self.assertEqual(refreshed[1].status, LoanPayment.STATUS_CANCELLED)
        self.assertEqual(refreshed[2].status, LoanPayment.STATUS_CANCELLED)

        # Novo borderô vinculado criado
        new_loan = self.loan_a.renegotiations.get()
        self.assertEqual(new_loan.origin_type, Loan.ORIGIN_RENEGOTIATION)
        self.assertEqual(new_loan.parent_loan_id, self.loan_a.pk)
        self.assertEqual(new_loan.amount_borrowed, expected_open)
        self.assertEqual(new_loan.entry_amount, Decimal('0.00'))
        self.assertEqual(new_loan.payments.count(), 4)
        self.assertTrue(new_loan.code.startswith('BRD-'))
        self.assertNotEqual(new_loan.code, self.loan_a.code)

        # Evento neutro e auditável no TrustScore (sem punir injustamente)
        self.debtor_a.refresh_from_db()
        self.assertEqual(self.debtor_a.trust_score, score_before)
        event = TrustScoreEvent.objects.get(
            debtor=self.debtor_a,
            event_type=TrustScoreEvent.EVENT_RENEGOTIATION,
        )
        self.assertEqual(event.points_delta, 0)
        self.assertEqual(event.loan_id, new_loan.pk)

        # Links bidirecionais nos detalhes dos dois borderôs
        detail_new = self.client.get(reverse('loan-detail', args=(new_loan.pk,)))
        self.assertEqual(detail_new.status_code, 200)
        self.assertContains(detail_new, self.loan_a.display_code)
        detail_old = self.client.get(reverse('loan-detail', args=(self.loan_a.pk,)))
        self.assertEqual(detail_old.status_code, 200)
        self.assertContains(detail_old, new_loan.display_code)
        self.assertContains(detail_old, 'Renegociado')

    def test_renegotiate_with_charges_discount_and_entry_records_ledger_receipt_and_cashflow(self):
        self.client.login(username='reneg_a', password='password123')
        today = date.today()
        open_balance = sum(p.remaining_amount for p in self.loan_a.payments.all())

        resp = self.client.post(
            reverse('bordero-renegotiate', args=(self.loan_a.pk,)),
            data={
                'loan_date': today.isoformat(),
                'charges_amount': '50,00',
                'discount_amount': '20,00',
                'entry_amount': '200,00',
                'entry_payment_method': LoanPayment.METHOD_PIX,
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '0.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': 5,
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'notes': 'Entrada PIX de 200 + desconto de 20.',
            },
        )
        self.assertEqual(resp.status_code, 302)

        new_loan = self.loan_a.renegotiations.get()
        expected_principal = open_balance + Decimal('50.00') - Decimal('20.00') - Decimal('200.00')
        self.assertEqual(new_loan.amount_borrowed, expected_principal)
        self.assertEqual(new_loan.final_amount, expected_principal)
        self.assertEqual(new_loan.entry_amount, Decimal('200.00'))

        # Entrada registrada no PaymentTransaction com recibo oficial e no paid_amount
        from apps.loans.models import PaymentTransaction

        entry_tx = PaymentTransaction.objects.get(
            company=self.company_a,
            payment__loan=self.loan_a,
        )
        self.assertEqual(entry_tx.amount, Decimal('200.00'))
        self.assertTrue(entry_tx.receipt_code.startswith('REC-'))
        self.assertEqual(entry_tx.payment.paid_amount, Decimal('200.00'))
        self.assertEqual(entry_tx.payment.status, LoanPayment.STATUS_CANCELLED)

        # Banner pós-renegociação no novo borderô exibe o recibo da entrada
        new_detail = self.client.get(reverse('loan-detail', args=(new_loan.pk,)))
        self.assertEqual(new_detail.status_code, 200)
        self.assertEqual(new_detail.context['recent_receipt_tx'], entry_tx)
        self.assertContains(new_detail, entry_tx.display_code)

        # Recibo público e A4 identificam a parcela como renegociada em acordo
        pub_resp = self.client.get(reverse('public-receipt-view', args=(entry_tx.public_token,)))
        self.assertEqual(pub_resp.status_code, 200)
        self.assertContains(pub_resp, 'Parcela renegociada em acordo')

        # Dashboard contabiliza a entrada no caixa real do mês
        dash_resp = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertEqual(dash_resp.context['stats']['received_this_month'], Decimal('200.00'))
        self.assertEqual(dash_resp.context['stats']['total_paid'], Decimal('200.00'))

    def test_dashboard_loan_list_and_debtor_detail_separate_origination_volumes(self):
        from apps.loans.services.operations import renegotiate_bordero

        today = date.today()
        # Segundo contrato original (originação nova de R$ 500,00)
        emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        # Renegocia o primeiro contrato (R$ 1.100,00 de saldo aberto -> acordo de R$ 1.100,00)
        reneg_res = renegotiate_bordero(
            self.loan_a,
            user=self.user_a,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            interest_rate=Decimal('5.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=4,
        )
        self.assertEqual(reneg_res.new_loan.amount_borrowed, Decimal('1100.00'))

        self.client.login(username='reneg_a', password='password123')

        # Dashboard: originação nova = 1000 + 500 = 1500 (sem duplicar!), renegociado = 1100
        dash = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(dash.status_code, 200)
        stats = dash.context['stats']
        self.assertEqual(stats['new_origination_volume'], Decimal('1500.00'))
        self.assertEqual(stats['new_origination_count'], 2)
        self.assertEqual(stats['renegotiated_volume'], Decimal('1100.00'))
        self.assertEqual(stats['renegotiated_count'], 1)
        self.assertEqual(stats['active_renegotiated_loans'], 1)

        # Lista de borderôs + filtros ?origin= e ?status=renegotiated
        list_all = self.client.get(reverse('loan-list'))
        self.assertEqual(list_all.context['total_borrowed'], Decimal('1500.00'))
        self.assertEqual(list_all.context['total_renegotiated'], Decimal('1100.00'))

        list_reneg = self.client.get(reverse('loan-list') + '?origin=renegotiation')
        self.assertEqual(list(list_reneg.context['loans']), [reneg_res.new_loan])

        list_status_reneg = self.client.get(reverse('loan-list') + '?status=renegotiated')
        self.assertEqual(list(list_status_reneg.context['loans']), [self.loan_a])

        # Ficha do cliente também não duplica total emprestado
        client_resp = self.client.get(
            reverse('customers:client_detail', args=(self.debtor_a.pk,))
        )
        self.assertEqual(client_resp.status_code, 200)
        self.assertEqual(client_resp.context['summary']['total_borrowed'], Decimal('1500.00'))
        self.assertEqual(client_resp.context['summary']['renegotiated_volume'], Decimal('1100.00'))
        self.assertEqual(client_resp.context['summary']['renegotiations_count'], 1)

    def test_renegotiation_guards_immutability_chain_blocked_debtor_and_isolation(self):
        from apps.loans.services.operations import cancel_bordero, renegotiate_bordero

        today = date.today()
        # 1) Validações de valores inválidos
        with self.assertRaises(ValidationError):
            renegotiate_bordero(
                self.loan_a,
                user=self.user_a,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
                interest_rate=Decimal('5.00'),
                num_installments=3,
                discount_amount=Decimal('2000.00'),
            )
        with self.assertRaises(ValidationError):
            renegotiate_bordero(
                self.loan_a,
                user=self.user_a,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
                interest_rate=Decimal('5.00'),
                num_installments=3,
                entry_amount=Decimal('1100.00'),
            )
        with self.assertRaises(ValidationError):
            renegotiate_bordero(
                self.loan_a,
                user=self.user_a,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
                interest_rate=Decimal('5.00'),
                num_installments=3,
                charges_amount=Decimal('-10.00'),
            )

        # 2) Cliente bloqueado para novos créditos AINDA pode renegociar dívida existente
        self.debtor_a.is_blocked = True
        self.debtor_a.save(update_fields=['is_blocked'])
        first_res = renegotiate_bordero(
            self.loan_a,
            user=self.user_a,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=3,
            entry_amount=Decimal('100.00'),
        )
        loan_b = first_res.new_loan
        self.loan_a.refresh_from_db()

        # 3) Imutabilidade do contrato original renegociado e proteção do acordo filho
        with self.assertRaises(ValidationError):
            renegotiate_bordero(
                self.loan_a,
                user=self.user_a,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
                interest_rate=Decimal('0.00'),
                num_installments=2,
            )
        with self.assertRaises(ValidationError):
            cancel_bordero(self.loan_a, user=self.user_a, reason='Tentativa')
        with self.assertRaises(ValidationError):
            PromissoryPaymentService.reverse_transaction(
                tx=first_res.entry_transaction,
                user=self.user_a,
            )
        old_np = self.loan_a.payments.order_by('installment_number').first()
        with self.assertRaises(ValidationError):
            PromissoryPaymentService.settle(
                payment=old_np,
                received_amount=Decimal('50.00'),
                paid_date=today,
                user=self.user_a,
            )
        with self.assertRaises(ValidationError):
            PromissoryPaymentService.reverse(payment=old_np, user=self.user_a)

        self.assertFalse(self.loan_a.can_be_deleted)
        self.assertFalse(self.loan_a.can_be_cancelled)
        self.assertFalse(self.loan_a.can_be_renegotiated)
        self.assertFalse(loan_b.can_be_deleted)

        # Exclusão física bloqueada via HTTP em loan_a (renegociado) e loan_b (filho de acordo)
        self.client.login(username='reneg_a', password='password123')
        del_old_get = self.client.get(reverse('loan-delete', args=(self.loan_a.pk,)))
        self.assertEqual(del_old_get.status_code, 200)
        self.assertFalse(del_old_get.context['can_delete'])
        self.assertIn('encerrado por renegociação', del_old_get.context['delete_block_reason'])
        del_old_post = self.client.post(reverse('loan-delete', args=(self.loan_a.pk,)))
        self.assertRedirects(del_old_post, reverse('loan-detail', args=(self.loan_a.pk,)))
        self.assertTrue(Loan.objects.filter(pk=self.loan_a.pk).exists())

        del_child_get = self.client.get(reverse('loan-delete', args=(loan_b.pk,)))
        self.assertEqual(del_child_get.status_code, 200)
        self.assertFalse(del_child_get.context['can_delete'])
        self.assertIn('originado de uma renegociação', del_child_get.context['delete_block_reason'])
        del_child_post = self.client.post(reverse('loan-delete', args=(loan_b.pk,)))
        self.assertRedirects(del_child_post, reverse('loan-detail', args=(loan_b.pk,)))
        self.assertTrue(Loan.objects.filter(pk=loan_b.pk).exists())

        # Edição bloqueada em loan_a (GET e POST) e lock estrutural no acordo filho loan_b
        edit_old_get = self.client.get(reverse('loan-update', args=(self.loan_a.pk,)))
        self.assertRedirects(edit_old_get, reverse('loan-detail', args=(self.loan_a.pk,)))
        edit_old_post = self.client.post(
            reverse('loan-update', args=(self.loan_a.pk,)),
            data={'notes': 'Tentativa indevida'},
        )
        self.assertRedirects(edit_old_post, reverse('loan-detail', args=(self.loan_a.pk,)))

        other_debtor = Debtor.objects.create(company=self.company_a, name='Outro Sacado')
        orig_b_amount = loan_b.amount_borrowed
        edit_child_post = self.client.post(
            reverse('loan-update', args=(loan_b.pk,)),
            data={
                'debtor': other_debtor.pk,
                'amount_borrowed': '9999,00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': loan_b.interest_type,
                'interest_rate': '50.00',
                'installment_frequency': loan_b.installment_frequency,
                'num_installments': 12,
                'late_fee_percent': '3.00',
                'daily_interest_percent': '0.050',
                'purpose': 'Renegociação ajustada',
                'notes': 'Observação atualizada',
            },
        )
        self.assertRedirects(edit_child_post, reverse('loan-detail', args=(loan_b.pk,)))
        loan_b.refresh_from_db()
        # Campos estruturais preservados; apenas encargos/finalidade/observações atualizados
        self.assertEqual(loan_b.debtor_id, self.debtor_a.pk)
        self.assertEqual(loan_b.amount_borrowed, orig_b_amount)
        self.assertEqual(loan_b.num_installments, 3)
        self.assertEqual(loan_b.late_fee_percent, Decimal('3.00'))
        self.assertEqual(loan_b.notes, 'Observação atualizada')

        # 4) Re-renegociação em cadeia (A -> B -> C) funciona sem duplicar originação nova
        second_res = renegotiate_bordero(
            loan_b,
            user=self.user_a,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=4,
        )
        self.assertEqual(second_res.new_loan.parent_loan_id, loan_b.pk)
        loan_b.refresh_from_db()
        self.assertEqual(loan_b.status, Loan.STATUS_RENEGOTIATED)

        # Dashboard, Lista e Ficha mantêm originação nova intacta (R$ 1.000,00) após cadeia A->B->C
        dash = self.client.get(reverse('loan-dashboard'))
        self.assertEqual(dash.context['stats']['new_origination_volume'], Decimal('1000.00'))
        self.assertEqual(dash.context['stats']['new_origination_count'], 1)
        self.assertEqual(dash.context['stats']['renegotiated_count'], 2)
        self.assertEqual(dash.context['stats']['active_renegotiated_loans'], 1)

        list_resp = self.client.get(reverse('loan-list'))
        self.assertEqual(list_resp.context['total_borrowed'], Decimal('1000.00'))
        client_resp = self.client.get(
            reverse('customers:client_detail', args=(self.debtor_a.pk,))
        )
        self.assertEqual(client_resp.context['summary']['total_borrowed'], Decimal('1000.00'))
        self.assertEqual(client_resp.context['summary']['renegotiations_count'], 2)

        # 5) Isolamento multi-tenant (404)
        self.client.login(username='reneg_b', password='password123')
        reneg_url = reverse('bordero-renegotiate', args=(second_res.new_loan.pk,))
        self.assertEqual(self.client.get(reneg_url).status_code, 404)
        self.assertEqual(
            self.client.post(
                reverse('bordero-renegotiate-simulate', args=(second_res.new_loan.pk,))
            ).status_code,
            404,
        )

    def test_renegotiation_htmx_simulator_endpoint(self):
        self.client.login(username='reneg_a', password='password123')
        today = date.today()
        url = reverse('bordero-renegotiate-simulate', args=(self.loan_a.pk,))

        # GET não permitido
        self.assertEqual(self.client.get(url).status_code, 405)

        # Simulação válida
        ok_resp = self.client.post(
            url,
            data={
                'loan_date': today.isoformat(),
                'charges_amount': '100,00',
                'discount_amount': '50,00',
                'entry_amount': '150,00',
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '10.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '4',
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
            },
        )
        self.assertEqual(ok_resp.status_code, 200)
        # 1100 + 100 - 50 - 150 = 1000 principal; +10% = 1100 final (4x 275)
        self.assertEqual(ok_resp.context['quote'].financed_principal, Decimal('1000.00'))
        self.assertEqual(ok_resp.context['simulation'].final_amount, Decimal('1100.00'))
        self.assertContains(ok_resp, 'R$ 1.100,00')

        # Simulação com entrada >= dívida retorna alerta sem 500
        err_resp = self.client.post(
            url,
            data={
                'loan_date': today.isoformat(),
                'charges_amount': '0,00',
                'discount_amount': '0,00',
                'entry_amount': '5000,00',
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '5.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '3',
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
            },
        )
        self.assertEqual(err_resp.status_code, 200)
        self.assertContains(err_resp, 'role="alert"')
        self.assertIsNotNone(err_resp.context['error_message'])

        # POST com erro de domínio na tela principal mantém a prévia sincronizada com o erro
        post_err = self.client.post(
            reverse('bordero-renegotiate', args=(self.loan_a.pk,)),
            data={
                'loan_date': today.isoformat(),
                'charges_amount': '0,00',
                'discount_amount': '0,00',
                'entry_amount': '5000,00',
                'entry_payment_method': LoanPayment.METHOD_PIX,
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '5.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '3',
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'notes': '',
            },
        )
        self.assertEqual(post_err.status_code, 200)
        self.assertIsNotNone(post_err.context['error_message'])
        self.assertIsNone(post_err.context['simulation'])


class FinancialEngineEarlyPayoffAndCreditLimitTests(TestCase):
    """Testes de Price/SAC/Compostos, Quitação Antecipada e Limite de Crédito (Issue #35)."""

    def setUp(self):
        self.company_a = Company.objects.create(name='Carteira Financeira A')
        self.company_b = Company.objects.create(name='Carteira Financeira B')
        self.user_a = User.objects.create_user(username='fin_a', password='password123')
        self.user_b = User.objects.create_user(username='fin_b', password='password123')
        CompanyMembership.objects.create(user=self.user_a, company=self.company_a, role='owner')
        CompanyMembership.objects.create(user=self.user_b, company=self.company_b, role='owner')
        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Marina Finanças',
            trust_score=750,
        )

    def test_calculator_price_sac_compound_exact_sums_and_edge_cases(self):
        from apps.loans.services.calculator import BorderoCalculatorService

        start = date(2026, 1, 1)
        first_due = date(2026, 2, 1)

        # 1) Tabela Price: P=1000, 10% a.m., 3x
        price = BorderoCalculatorService.calculate(
            amount_borrowed=Decimal('1000.00'),
            base_interest_rate=Decimal('10.00'),
            num_installments=3,
            loan_date=start,
            first_payment_date=first_due,
            interest_type=Loan.INTEREST_PRICE,
            installment_frequency=Loan.FREQ_MONTHLY,
        )
        self.assertEqual(len(price.schedule), 3)
        self.assertEqual(sum(i.principal_part for i in price.schedule), Decimal('1000.00'))
        self.assertEqual(sum(i.interest_part for i in price.schedule), price.total_interest)
        self.assertEqual(sum(i.amount for i in price.schedule), price.final_amount)
        self.assertEqual(price.final_amount, Decimal('1000.00') + price.total_interest)
        self.assertEqual(price.schedule[-1].remaining_balance, Decimal('0.00'))
        # Amortização crescente e juros decrescentes
        self.assertLess(price.schedule[0].principal_part, price.schedule[1].principal_part)
        self.assertLess(price.schedule[1].principal_part, price.schedule[2].principal_part)
        self.assertGreater(price.schedule[0].interest_part, price.schedule[1].interest_part)
        self.assertEqual(price.schedule[0].amount, Decimal('402.11'))
        self.assertEqual(price.total_interest, Decimal('206.35'))

        # 2) Sistema SAC: P=1000, 10% a.m., 4x -> amortização constante de 250,00
        sac = BorderoCalculatorService.calculate(
            amount_borrowed=Decimal('1000.00'),
            base_interest_rate=Decimal('10.00'),
            num_installments=4,
            loan_date=start,
            first_payment_date=first_due,
            interest_type=Loan.INTEREST_SAC,
            installment_frequency=Loan.FREQ_MONTHLY,
        )
        self.assertEqual(
            [i.amount for i in sac.schedule],
            [Decimal('350.00'), Decimal('325.00'), Decimal('300.00'), Decimal('275.00')],
        )
        self.assertEqual(
            [i.principal_part for i in sac.schedule],
            [Decimal('250.00'), Decimal('250.00'), Decimal('250.00'), Decimal('250.00')],
        )
        self.assertEqual(sac.total_interest, Decimal('250.00'))
        self.assertEqual(sac.final_amount, Decimal('1250.00'))
        self.assertEqual(sac.schedule[-1].remaining_balance, Decimal('0.00'))

        # 3) Juros Compostos Mensais: 90 dias exatos = 3 meses -> 1000 * 1.1^3 = 1331.00
        comp = BorderoCalculatorService.calculate(
            amount_borrowed=Decimal('1000.00'),
            base_interest_rate=Decimal('10.00'),
            num_installments=3,
            loan_date=date(2026, 1, 1),
            first_payment_date=date(2026, 2, 1),
            interest_type=Loan.INTEREST_COMPOUND_MONTHLY,
            installment_frequency=Loan.FREQ_MONTHLY,
        )
        # 2026-01-01 até 2026-04-01 = 90 dias exatos (31+28+31 = 90) -> 3,00 meses
        self.assertEqual(comp.final_amount, Decimal('1331.00'))
        self.assertEqual(comp.total_interest, Decimal('331.00'))
        self.assertEqual(sum(i.amount for i in comp.schedule), Decimal('1331.00'))
        self.assertEqual(sum(i.principal_part for i in comp.schedule), Decimal('1000.00'))
        self.assertEqual(comp.schedule[-1].remaining_balance, Decimal('0.00'))

        # 4) Taxa 0% em todas as 5 modalidades produz juros 0 e soma exata
        for mode, _ in Loan.INTEREST_TYPE_CHOICES:
            zero_res = BorderoCalculatorService.calculate(
                amount_borrowed=Decimal('1000.00'),
                base_interest_rate=Decimal('0.00'),
                num_installments=3,
                loan_date=start,
                first_payment_date=first_due,
                interest_type=mode,
            )
            self.assertEqual(zero_res.total_interest, Decimal('0.00'))
            self.assertEqual(zero_res.final_amount, Decimal('1000.00'))
            self.assertEqual(sum(i.amount for i in zero_res.schedule), Decimal('1000.00'))
            self.assertEqual(zero_res.schedule[-1].remaining_balance, Decimal('0.00'))

        # 5) Frequências semanal/quinzenal/única na Price e proteção contra overflow/tipo inválido
        for freq in (Loan.FREQ_BIWEEKLY, Loan.FREQ_WEEKLY, Loan.FREQ_SINGLE):
            freq_res = BorderoCalculatorService.calculate(
                amount_borrowed=Decimal('600.00'),
                base_interest_rate=Decimal('6.00'),
                num_installments=4,
                loan_date=start,
                first_payment_date=start + timedelta(days=15),
                interest_type=Loan.INTEREST_PRICE,
                installment_frequency=freq,
            )
            self.assertEqual(sum(i.principal_part for i in freq_res.schedule), Decimal('600.00'))
            self.assertEqual(freq_res.schedule[-1].remaining_balance, Decimal('0.00'))

        with self.assertRaises(ValueError):
            BorderoCalculatorService.calculate(
                amount_borrowed=Decimal('100000.00'),
                base_interest_rate=Decimal('99.00'),
                num_installments=120,
                loan_date=start,
                first_payment_date=first_due,
                interest_type=Loan.INTEREST_COMPOUND_MONTHLY,
            )
        # SAC single prazo longo (10 anos a 99,99% a.m.) lança ValueError (não InvalidOperation)
        with self.assertRaises(ValueError):
            BorderoCalculatorService.calculate(
                amount_borrowed=Decimal('1000.00'),
                base_interest_rate=Decimal('99.99'),
                num_installments=1,
                loan_date=date(2026, 1, 1),
                first_payment_date=date(2036, 1, 1),
                interest_type=Loan.INTEREST_SAC,
                installment_frequency=Loan.FREQ_SINGLE,
            )
        # Invariante de centavos em _build_equal_schedule com juro minúsculo (100,00 @ 0,01% em 3x)
        tiny = BorderoCalculatorService.calculate(
            amount_borrowed=Decimal('100.00'),
            base_interest_rate=Decimal('0.01'),
            num_installments=3,
            loan_date=start,
            first_payment_date=first_due,
            interest_type=Loan.INTEREST_FIXED_PERCENT,
        )
        self.assertEqual(tiny.total_interest, Decimal('0.01'))
        self.assertEqual(tiny.final_amount, Decimal('100.01'))
        for item in tiny.schedule:
            self.assertEqual(item.principal_part + item.interest_part, item.amount)
        self.assertEqual(sum(i.principal_part for i in tiny.schedule), Decimal('100.00'))
        self.assertEqual(sum(i.interest_part for i in tiny.schedule), Decimal('0.01'))
        self.assertEqual(tiny.schedule[-1].remaining_balance, Decimal('0.00'))
        with self.assertRaises(ValueError):
            BorderoCalculatorService.calculate(
                amount_borrowed=Decimal('1000.00'),
                base_interest_rate=Decimal('5.00'),
                num_installments=3,
                loan_date=start,
                first_payment_date=first_due,
                interest_type='unknown_mode',
            )

        # 6) Emissão persiste amortização nas promissórias
        emitted = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_PRICE,
            num_installments=3,
            loan_date=start,
            first_payment_date=first_due,
        )
        saved_nps = list(emitted.payments.order_by('installment_number'))
        self.assertEqual(sum(p.principal_part for p in saved_nps), Decimal('1000.00'))
        self.assertEqual(sum(p.interest_part for p in saved_nps), emitted.total_interest)
        self.assertEqual(saved_nps[-1].remaining_balance, Decimal('0.00'))

    def test_early_payoff_discount_atomic_settlement_and_htmx_simulator(self):
        from apps.customers.models import TrustScoreEvent
        from apps.loans.models import PaymentTransaction
        from apps.loans.services.payments import calculate_early_payoff_quote

        today = date.today()
        loan_date = today - timedelta(days=30)
        loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_PRICE,
            num_installments=3,
            loan_date=loan_date,
            first_payment_date=today,
        )
        nps = list(loan.payments.order_by('installment_number'))
        # Quita a 1ª parcela exatamente no vencimento (today)
        PromissoryPaymentService.settle(
            payment=nps[0],
            received_amount=nps[0].amount,
            paid_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )

        # Quitação antecipada na data do 1º vencimento abate 100% dos juros futuros (#2 e #3)
        quote_today = calculate_early_payoff_quote(loan, payoff_date=today)
        self.assertEqual(quote_today.open_installments_count, 2)
        self.assertEqual(quote_today.future_installments_count, 2)
        self.assertEqual(
            quote_today.total_early_discount,
            nps[1].interest_part + nps[2].interest_part,
        )
        # Saldo a pagar == saldo devedor exato após parcela 1 (697,89)
        self.assertEqual(quote_today.total_to_pay, nps[0].remaining_balance)

        # Quitação no meio do 2º período abate juros pró-rata da #2 e 100% da #3
        mid_date = today + timedelta(days=15)
        quote_mid = calculate_early_payoff_quote(loan, payoff_date=mid_date)
        self.assertGreater(quote_mid.total_to_pay, quote_today.total_to_pay)
        self.assertLess(quote_mid.total_to_pay, quote_mid.gross_open_balance)
        self.assertEqual(quote_mid.items[1].early_discount, nps[2].interest_part)

        # Simulador HTMX + liquidação atômica via HTTP POST
        self.client.login(username='fin_a', password='password123')
        sim_url = reverse('bordero-early-payoff-simulate', args=(loan.pk,))
        self.assertEqual(self.client.get(sim_url).status_code, 405)
        sim_resp = self.client.post(
            sim_url,
            data={'payoff_date': today.isoformat(), 'include_overdue_fees': 'on'},
        )
        self.assertEqual(sim_resp.status_code, 200)
        self.assertEqual(sim_resp.context['quote'].total_to_pay, nps[0].remaining_balance)

        payoff_url = reverse('bordero-early-payoff', args=(loan.pk,))
        self.assertEqual(self.client.get(payoff_url).status_code, 200)
        post_resp = self.client.post(
            payoff_url,
            data={
                'payoff_date': today.isoformat(),
                'payment_method': LoanPayment.METHOD_PIX,
                'include_overdue_fees': 'on',
                'notes': 'Quitação antecipada integral',
            },
        )
        self.assertRedirects(post_resp, reverse('loan-detail', args=(loan.pk,)))

        loan.refresh_from_db()
        self.assertEqual(loan.status, Loan.STATUS_PAID)
        self.assertEqual(loan.remaining_amount, Decimal('0.00'))
        self.assertEqual(loan.payments.filter(status=LoanPayment.STATUS_PAID).count(), 3)
        # LoanDetailView deve exibir Saldo a receber = R$ 0,00 após quitação antecipada com desconto
        detail_paid = self.client.get(reverse('loan-detail', args=(loan.pk,)))
        self.assertEqual(detail_paid.status_code, 200)
        self.assertEqual(detail_paid.context['remaining_amount'], Decimal('0.00'))
        # 1 tx da parcela #1 + 2 txs da quitação antecipada (#2 e #3)
        self.assertEqual(
            PaymentTransaction.objects.filter(
                payment__loan=loan, reversed_at__isnull=True
            ).count(),
            3,
        )
        # Bônus de borderô quitado sem atrasos concedido automaticamente
        self.assertTrue(
            TrustScoreEvent.objects.filter(
                debtor=self.debtor_a,
                loan=loan,
                event_type=TrustScoreEvent.EVENT_BORDERO_CLEAN,
            ).exists()
        )

        # Quitação repetida bloqueada e isolamento cross-tenant (404)
        with self.assertRaises(ValidationError):
            PromissoryPaymentService.early_payoff(loan=loan, payoff_date=today, user=self.user_a)

        self.client.login(username='fin_b', password='password123')
        self.assertEqual(self.client.get(payoff_url).status_code, 404)
        self.assertEqual(self.client.post(sim_url).status_code, 404)

    def test_early_payoff_overdue_fees_and_legacy_fallback(self):
        from apps.loans.services.payments import calculate_early_payoff_quote

        today = date.today()
        loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        # Simula borderô legado sem principal_part/interest_part gravados
        loan.payments.update(principal_part=Decimal('0.00'), interest_part=Decimal('0.00'))

        quote_with_fees = calculate_early_payoff_quote(
            loan, payoff_date=today, include_overdue_fees=True
        )
        self.assertEqual(quote_with_fees.overdue_installments_count, 1)
        self.assertEqual(quote_with_fees.future_installments_count, 1)
        self.assertEqual(quote_with_fees.items[0].early_discount, Decimal('0.00'))
        self.assertGreater(quote_with_fees.items[0].overdue_fee, Decimal('0.00'))
        # Parcela futura legada recebe desconto proporcional mesmo sem principal_part gravado
        self.assertGreater(quote_with_fees.items[1].early_discount, Decimal('0.00'))

        quote_no_fees = calculate_early_payoff_quote(
            loan, payoff_date=today, include_overdue_fees=False
        )
        self.assertEqual(quote_no_fees.total_overdue_fees, Decimal('0.00'))

    def test_credit_limit_individual_tier_guard_override_and_views(self):
        from apps.customers.models import BonusTierRule, CompanyBonusPolicy
        from apps.customers.services.credit_limit import CreditLimitService
        from apps.loans.services.operations import approve_proposal, create_proposal

        today = date.today()
        policy = CompanyBonusPolicy.get_or_create_for_company(self.company_a)
        BonusTierRule.objects.filter(policy=policy, min_score=700).update(
            suggested_credit_limit=Decimal('1500.00')
        )
        BonusTierRule.objects.filter(policy=policy, min_score=850).update(
            suggested_credit_limit=Decimal('5000.00')
        )

        # 1) Sem limite individual, herda limite sugerido da faixa (score 750 -> 1500,00)
        tier_eval = CreditLimitService.evaluate(
            self.company_a, self.debtor_a, proposed_amount=Decimal('1600.00')
        )
        self.assertEqual(tier_eval.limit_source, 'tier')
        self.assertEqual(tier_eval.effective_limit, Decimal('1500.00'))
        self.assertTrue(tier_eval.is_exceeded)
        self.assertEqual(tier_eval.exceeded_amount, Decimal('100.00'))

        # 2) Limite individual sobrescreve limite sugerido da faixa
        self.debtor_a.credit_limit = Decimal('1000.00')
        self.debtor_a.save(update_fields=['credit_limit'])

        ind_eval = CreditLimitService.evaluate(
            self.company_a, self.debtor_a, proposed_amount=Decimal('800.00')
        )
        self.assertEqual(ind_eval.limit_source, 'individual')
        self.assertEqual(ind_eval.effective_limit, Decimal('1000.00'))
        self.assertFalse(ind_eval.is_exceeded)

        # Emissão dentro do limite (800 -> final 880 em aberto)
        loan_1 = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('800.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        self.assertEqual(loan_1.final_amount, Decimal('880.00'))

        # Novo pedido que estoura o teto (880 + 200 = 1080 > 1000) é bloqueado
        with self.assertRaises(ValidationError):
            create_proposal(
                company=self.company_a,
                debtor=self.debtor_a,
                amount_borrowed=Decimal('200.00'),
                interest_rate=Decimal('10.00'),
                num_installments=2,
                loan_date=today,
                first_payment_date=today + timedelta(days=30),
            )
        # Com autorização expressa, pedido é criado
        proposal = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('200.00'),
            interest_rate=Decimal('10.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            allow_credit_limit_override=True,
        )
        # Aprovação do pedido também bloqueia sem override e libera com override
        with self.assertRaises(ValidationError):
            approve_proposal(proposal, user=self.user_a, allow_credit_limit_override=False)
        approved = approve_proposal(proposal, user=self.user_a, allow_credit_limit_override=True)
        self.assertEqual(approved.status, Loan.STATUS_ACTIVE)

        # 3) Views: ficha do cliente, simulador HTMX e edição de limite BR
        self.client.login(username='fin_a', password='password123')
        detail_resp = self.client.get(
            reverse('customers:client_detail', args=(self.debtor_a.pk,))
        )
        self.assertEqual(detail_resp.status_code, 200)
        self.assertTrue(detail_resp.context['credit_eval'].is_exceeded)
        self.assertContains(detail_resp, 'Limite de Crédito')
        self.assertContains(detail_resp, 'Limite excedido')

        sim_resp = self.client.post(
            reverse('loan-simulate'),
            data={
                'debtor': str(self.debtor_a.pk),
                'amount_borrowed': '500,00',
                'interest_rate': '5.00',
                'interest_type': Loan.INTEREST_PRICE,
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '3',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
            },
        )
        self.assertEqual(sim_resp.status_code, 200)
        self.assertTrue(sim_resp.context['credit_eval'].is_exceeded)
        self.assertContains(sim_resp, 'Limite de crédito excedido')
        self.assertContains(sim_resp, 'Amort.:')

        # Edição do limite de crédito via formulário BR
        upd_resp = self.client.post(
            reverse('customers:client_update', args=(self.debtor_a.pk,)),
            data={
                'name': self.debtor_a.name,
                'document': '',
                'whatsapp': '',
                'email': '',
                'address': '',
                'credit_limit': '2.500,00',
                'notes': '',
            },
        )
        self.assertRedirects(
            upd_resp, reverse('customers:client_detail', args=(self.debtor_a.pk,))
        )
        self.debtor_a.refresh_from_db()
        self.assertEqual(self.debtor_a.credit_limit, Decimal('2500.00'))

    def test_early_payoff_zero_net_last_installment_loan_update_limit_and_proposal_review_guard(
        self,
    ):
        from apps.customers.models import TrustScoreEvent
        from apps.loans.models import PaymentTransaction
        from apps.loans.services.operations import create_proposal

        today = date.today()
        # 1) Quitação antecipada com parcela parcialmente paga atingindo net_to_pay == 0,00
        loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_PRICE,
            num_installments=2,
            loan_date=today - timedelta(days=30),
            first_payment_date=today,
        )
        np1, np2 = list(loan.payments.order_by('installment_number'))
        # Pagamento parcial na #2 cobrindo exatamente o principal_part antes da quitação antecipada
        partial_res = PromissoryPaymentService.settle(
            payment=np2,
            received_amount=np2.principal_part,
            paid_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        self.assertEqual(np2.status, LoanPayment.STATUS_PARTIALLY_PAID)

        ep_res = PromissoryPaymentService.early_payoff(
            loan=loan,
            payoff_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        loan.refresh_from_db()
        np2.refresh_from_db()
        self.assertEqual(loan.status, Loan.STATUS_PAID)
        self.assertEqual(loan.remaining_amount, Decimal('0.00'))
        self.assertEqual(np2.status, LoanPayment.STATUS_PAID)
        # Transação de desconto (amount=0,00) registrada no ledger + bônus borderô limpo
        zero_tx = PaymentTransaction.objects.get(
            payment=np2, amount=Decimal('0.00'), reversed_at__isnull=True
        )
        self.assertEqual(zero_tx.discount_part, np2.interest_part)
        self.assertIn(zero_tx, ep_res.transactions)
        self.assertTrue(
            TrustScoreEvent.objects.filter(
                debtor=self.debtor_a,
                payment=np2,
                event_type=TrustScoreEvent.EVENT_EARLY_PAYMENT,
            ).exists()
        )
        self.assertTrue(
            TrustScoreEvent.objects.filter(
                debtor=self.debtor_a,
                loan=loan,
                event_type=TrustScoreEvent.EVENT_BORDERO_CLEAN,
            ).exists()
        )
        # Estornar o lançamento parcial original preserva o discount_part do lançamento zero_tx
        PromissoryPaymentService.reverse_transaction(
            tx=partial_res.transaction, user=self.user_a
        )
        np2.refresh_from_db()
        self.assertEqual(np2.discount_amount, zero_tx.discount_part)

        # 2) LoanUpdateView valida limite excluindo a exposição do próprio borderô (exclude_loan_id)
        self.debtor_a.credit_limit = Decimal('1000.00')
        self.debtor_a.save(update_fields=['credit_limit'])
        # Quita np2 para zerar exposição anterior antes de testar edição isolada
        PromissoryPaymentService.settle(
            payment=np2,
            received_amount=np2.remaining_amount,
            paid_date=today,
            user=self.user_a,
        )
        editable = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('800.00'),
            interest_rate=Decimal('5.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        self.client.login(username='fin_a', password='password123')
        # Aumentar de 800 para 950 (dentro do limite de 1000) funciona com exclude_loan_id
        ok_upd = self.client.post(
            reverse('loan-update', args=(editable.pk,)),
            data={
                'debtor': self.debtor_a.pk,
                'amount_borrowed': '950,00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '5.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': 2,
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'purpose': '',
                'notes': '',
            },
        )
        self.assertRedirects(ok_upd, reverse('loan-detail', args=(editable.pk,)))
        editable.refresh_from_db()
        self.assertEqual(editable.amount_borrowed, Decimal('950.00'))

        # Aumentar para 1200 (acima do limite de 1000) sem override é bloqueado com erro no form
        blocked_upd = self.client.post(
            reverse('loan-update', args=(editable.pk,)),
            data={
                'debtor': self.debtor_a.pk,
                'amount_borrowed': '1.200,00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '5.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': 2,
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'purpose': '',
                'notes': '',
            },
        )
        self.assertEqual(blocked_upd.status_code, 200)
        self.assertContains(blocked_upd, 'Limite de crédito excedido')

        # 3) proposal_review POST com overflow em compound_monthly retorna 200 (não 500)
        prop = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('5.00'),
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            allow_credit_limit_override=True,
        )
        overflow_resp = self.client.post(
            reverse('proposal-review', args=(prop.pk,)),
            data={
                'action': 'approve',
                'debtor': self.debtor_a.pk,
                'amount_borrowed': '500.000,00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_COMPOUND_MONTHLY,
                'interest_rate': '99.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': 120,
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'purpose': '',
                'notes': '',
                'override_credit_limit': 'on',
            },
        )
        self.assertEqual(overflow_resp.status_code, 200)
        self.assertIsNone(overflow_resp.context['simulation'])
        self.assertIsNotNone(overflow_resp.context['simulation_error'])


class CollectionCrmFeatureTest(TestCase):
    """Testes para FEAT-05 (#36): Timeline de cobranças, PTP, fila diária, templates e régua."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user_a = User.objects.create_user(username='crm_a', password='password123')
        self.user_b = User.objects.create_user(username='crm_b', password='password123')
        self.company_a = Company.objects.create(
            name='Carteira CRM A',
            pix_key_type='cpf',
            pix_key='52998224725',
            pix_beneficiary_name='Carteira CRM A',
            pix_city='Sao Paulo',
        )
        self.company_b = Company.objects.create(name='Carteira CRM B')
        CompanyMembership.objects.create(user=self.user_a, company=self.company_a, role='owner')
        CompanyMembership.objects.create(user=self.user_b, company=self.company_b, role='owner')

        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Ana Cobrança',
            whatsapp='11999991111',
            email='ana@exemplo.com',
        )
        self.debtor_a2 = Debtor.objects.create(
            company=self.company_a,
            name='Bruno Pontual',
            whatsapp='11988882222',
        )
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Carlos Sigiloso',
            whatsapp='11977773333',
            email='carlos@outro.com',
        )

    def test_whatsapp_click_auto_records_interaction_and_shows_in_timelines(self):
        from apps.loans.models import CollectionInteraction

        today = timezone.localdate()
        loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=35),
            first_payment_date=today - timedelta(days=5),
        )
        np_a = loan_a.payments.first()

        self.client.login(username='crm_a', password='password123')
        wa_resp = self.client.get(reverse('promissory-whatsapp', args=(np_a.pk,)))
        self.assertEqual(wa_resp.status_code, 302)
        self.assertIn('https://wa.me/5511999991111?text=', wa_resp['Location'])

        interactions = list(CollectionInteraction.objects.filter(company=self.company_a))
        self.assertEqual(len(interactions), 1)
        ci = interactions[0]
        self.assertEqual(ci.debtor_id, self.debtor_a.pk)
        self.assertEqual(ci.payment_id, np_a.pk)
        self.assertEqual(ci.channel, CollectionInteraction.CHANNEL_WHATSAPP)
        self.assertEqual(ci.outcome, CollectionInteraction.OUTCOME_REMINDER_SENT)
        self.assertEqual(ci.reminder_stage, CollectionInteraction.STAGE_WHATSAPP_CLICK)
        self.assertEqual(ci.created_by_id, self.user_a.pk)

        # Aparece na timeline da promissória, do borderô e da Ficha do Cliente
        modal_resp = self.client.get(reverse('promissory-collection-timeline', args=(np_a.pk,)))
        self.assertEqual(modal_resp.status_code, 200)
        self.assertContains(modal_resp, 'Cobrança WhatsApp enviada')

        detail_resp = self.client.get(reverse('loan-detail', args=(loan_a.pk,)))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'Cobrança WhatsApp enviada')

        client_resp = self.client.get(reverse('customers:client_detail', args=(self.debtor_a.pk,)))
        self.assertEqual(client_resp.status_code, 200)
        self.assertContains(client_resp, 'Cobrança WhatsApp enviada')

    def test_promise_to_pay_lifecycle_htmx_superseding_and_auto_fulfillment(self):
        from apps.loans.models import CollectionInteraction

        today = timezone.localdate()
        loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=2,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        np1, np2 = list(loan_a.payments.order_by('installment_number'))

        self.client.login(username='crm_a', password='password123')
        create_url = reverse('collection-interaction-create')

        # 1) Promessa sem data é rejeitada com erro de validação
        bad_resp = self.client.post(
            create_url,
            data={
                'modal': '1',
                'fixed_debtor_id': self.debtor_a.pk,
                'fixed_payment_id': np1.pk,
                'debtor': self.debtor_a.pk,
                'payment': np1.pk,
                'channel': CollectionInteraction.CHANNEL_PHONE,
                'outcome': CollectionInteraction.OUTCOME_PROMISED,
                'promised_date': '',
                'notes': 'Sem data',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertContains(bad_resp, 'Informe a data combinada')
        self.assertEqual(CollectionInteraction.objects.count(), 0)

        # 2) Primeira promessa via HTMX retorna 204 + HX-Redirect
        first_resp = self.client.post(
            create_url,
            data={
                'modal': '1',
                'next': reverse('loan-detail', args=(loan_a.pk,)),
                'fixed_debtor_id': self.debtor_a.pk,
                'fixed_payment_id': np1.pk,
                'debtor': self.debtor_a.pk,
                'payment': np1.pk,
                'channel': CollectionInteraction.CHANNEL_PHONE,
                'outcome': CollectionInteraction.OUTCOME_PROMISED,
                'promised_date': (today - timedelta(days=1)).isoformat(),
                'promised_amount': '250,00',
                'notes': 'Prometeu ontem',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(first_resp.status_code, 204)
        self.assertEqual(first_resp['HX-Redirect'], reverse('loan-detail', args=(loan_a.pk,)))
        ptp1 = CollectionInteraction.objects.get()
        self.assertEqual(ptp1.promise_state, 'broken')
        self.assertEqual(ptp1.promised_amount, Decimal('250.00'))

        # 3) Nova promessa na mesma promissória substitui (supersede) a antiga
        second_resp = self.client.post(
            create_url,
            data={
                'debtor': self.debtor_a.pk,
                'payment': np1.pk,
                'channel': CollectionInteraction.CHANNEL_WHATSAPP,
                'outcome': CollectionInteraction.OUTCOME_PROMISED,
                'promised_date': today.isoformat(),
                'promised_amount': '250,00',
                'notes': 'Reagendou para hoje',
            },
        )
        self.assertEqual(second_resp.status_code, 302)
        ptp1.refresh_from_db()
        self.assertEqual(ptp1.promise_resolution, CollectionInteraction.RESOLUTION_SUPERSEDED)
        self.assertIsNotNone(ptp1.promise_resolved_at)

        ptp2 = CollectionInteraction.objects.exclude(pk=ptp1.pk).get()
        self.assertEqual(ptp2.promise_state, 'due_today')

        # 4) Quitar a promissória encerra automaticamente a promessa como cumprida
        PromissoryPaymentService.settle(
            payment=np1,
            received_amount=Decimal('250.00'),
            paid_date=today,
            user=self.user_a,
        )
        ptp2.refresh_from_db()
        self.assertEqual(ptp2.promise_resolution, CollectionInteraction.RESOLUTION_FULFILLED)
        self.assertIsNotNone(ptp2.promise_resolved_at)
        self.assertFalse(ptp2.is_open_promise)

        # 5) Resolução manual de promessa aberta em np2
        self.client.post(
            create_url,
            data={
                'debtor': self.debtor_a.pk,
                'payment': np2.pk,
                'channel': CollectionInteraction.CHANNEL_IN_PERSON,
                'outcome': CollectionInteraction.OUTCOME_PROMISED,
                'promised_date': (today + timedelta(days=5)).isoformat(),
                'notes': 'Promessa manual',
            },
        )
        ptp3 = CollectionInteraction.objects.filter(payment=np2).get()
        resolve_resp = self.client.post(
            reverse('collection-promise-resolve', args=(ptp3.pk,)),
            data={'resolution': CollectionInteraction.RESOLUTION_CANCELLED},
        )
        self.assertEqual(resolve_resp.status_code, 302)
        ptp3.refresh_from_db()
        self.assertEqual(ptp3.promise_resolution, CollectionInteraction.RESOLUTION_CANCELLED)

    def test_daily_collection_queue_prioritization_and_multitenant_isolation(self):
        from apps.loans.models import CollectionInteraction
        from apps.loans.services.collections import CollectionQueueService, CollectionService

        today = timezone.localdate()

        # 1) Atrasada COM promessa quebrada -> Bucket 1 (NÃO duplicada no Bucket 2)
        loan_ptp = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        np_ptp = loan_ptp.payments.first()
        broken_ptp = CollectionService.record_interaction(
            company=self.company_a,
            debtor=self.debtor_a,
            payment=np_ptp,
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today - timedelta(days=2),
            promised_amount=Decimal('400.00'),
            user=self.user_a,
        )

        # 2) Atrasada SEM contato recente (>3d) -> Bucket 2
        loan_stale = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a2,
            user=self.user_a,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=38),
            first_payment_date=today - timedelta(days=8),
        )
        np_stale = loan_stale.payments.first()
        old_ci = CollectionService.record_interaction(
            company=self.company_a,
            debtor=self.debtor_a2,
            payment=np_stale,
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_NO_ANSWER,
            user=self.user_a,
        )
        CollectionInteraction.objects.filter(pk=old_ci.pk).update(
            created_at=timezone.now() - timedelta(days=5)
        )

        # 3) Atrasada COM contato recente (1d atrás) -> fora do Bucket 2
        loan_recent = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a2,
            user=self.user_a,
            amount_borrowed=Decimal('250.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=35),
            first_payment_date=today - timedelta(days=5),
        )
        np_recent = loan_recent.payments.first()
        CollectionService.record_interaction(
            company=self.company_a,
            debtor=self.debtor_a2,
            payment=np_recent,
            channel=CollectionInteraction.CHANNEL_PHONE,
            outcome=CollectionInteraction.OUTCOME_NO_ANSWER,
            user=self.user_a,
        )

        # 4) Vence hoje (D0) -> Bucket 3
        loan_d0 = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('200.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=30),
            first_payment_date=today,
        )
        np_d0 = loan_d0.payments.first()

        # 5) Preventivo D-2 -> Bucket 4
        loan_d2 = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a2,
            user=self.user_a,
            amount_borrowed=Decimal('150.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=28),
            first_payment_date=today + timedelta(days=2),
        )
        np_d2 = loan_d2.payments.first()

        # 6) Empresa B (NÃO pode vazar para Empresa A!)
        loan_b = emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('999.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        np_b = loan_b.payments.first()
        ptp_b = CollectionService.record_interaction(
            company=self.company_b,
            debtor=self.debtor_b,
            payment=np_b,
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date=today,
            user=self.user_b,
        )

        queue = CollectionQueueService.build_daily_queue(self.company_a, reference_date=today)
        self.assertEqual([p.pk for p in queue.promises_due_or_broken], [broken_ptp.pk])
        self.assertEqual([p.pk for p in queue.overdue_no_contact], [np_stale.pk])
        self.assertEqual([p.pk for p in queue.due_today], [np_d0.pk])
        self.assertEqual([p.pk for p in queue.preventive_d2], [np_d2.pk])
        self.assertEqual(queue.broken_promises_count, 1)
        self.assertEqual(queue.total_actionable_count, 4)

        # UI Central de Cobrança + Isolamento multi-tenant anti-IDOR
        self.client.login(username='crm_a', password='password123')
        center_resp = self.client.get(reverse('collection-center'))
        self.assertEqual(center_resp.status_code, 200)
        self.assertContains(center_resp, 'Ana Cobrança')
        self.assertNotContains(center_resp, 'Carlos Sigiloso')

        for tab_name in ('promises', 'overdue', 'due_today', 'preventive', 'scheduled', 'history'):
            t_resp = self.client.get(f"{reverse('collection-center')}?tab={tab_name}")
            self.assertEqual(t_resp.status_code, 200)
            self.assertNotContains(t_resp, 'Carlos Sigiloso')

        # Anti-IDOR: Empresa A não acessa timeline, promessa nem registra interação da Empresa B
        self.assertEqual(
            self.client.get(reverse('promissory-collection-timeline', args=(np_b.pk,))).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse('collection-promise-resolve', args=(ptp_b.pk,)),
                data={'resolution': CollectionInteraction.RESOLUTION_FULFILLED},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"{reverse('collection-interaction-create')}?debtor={self.debtor_b.pk}"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"{reverse('collection-interaction-create')}?payment={np_b.pk}"
            ).status_code,
            404,
        )

    def test_custom_collection_templates_safe_rendering_and_reset(self):
        from urllib.parse import unquote

        from apps.loans.models import CollectionTemplate

        today = timezone.localdate()
        loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=4),
        )
        np_a = loan_a.payments.first()

        self.client.login(username='crm_a', password='password123')
        tpl_url = reverse('collection-templates')
        self.assertEqual(self.client.get(tpl_url).status_code, 200)

        # Salva template personalizado de atraso com tentativa maliciosa de format-string
        save_resp = self.client.post(
            tpl_url,
            data={
                'action': 'save',
                'category': CollectionTemplate.CATEGORY_OVERDUE,
                'title': 'Aviso VIP Atraso',
                'body': (
                    'Oi {cliente}! Falta {valor} (venc. {vencimento}). '
                    'Teste seguro {cliente.__class__}\n{pix}\nLink: {link}'
                ),
                'is_active': 'on',
            },
        )
        self.assertRedirects(save_resp, tpl_url)

        wa_resp = self.client.get(reverse('promissory-whatsapp', args=(np_a.pk,)))
        self.assertEqual(wa_resp.status_code, 302)
        decoded = unquote(wa_resp['Location'])
        self.assertIn('Oi Ana Cobrança! Falta R$ 500,00', decoded)
        self.assertIn('{cliente.__class__}', decoded)
        self.assertIn('0014br.gov.bcb.pix011152998224725', decoded)
        self.assertIn(np_a.public_token, decoded)

        # Empresa B NÃO recebe template da Empresa A
        loan_b = emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=4),
        )
        np_b = loan_b.payments.first()
        self.assertNotIn('Oi Carlos Sigiloso! Falta', unquote(np_b.build_whatsapp_collection_url()))

        # Restaurar template padrão remove a customização
        reset_resp = self.client.post(
            tpl_url,
            data={'action': 'reset', 'category': CollectionTemplate.CATEGORY_OVERDUE},
        )
        self.assertRedirects(reset_resp, tpl_url)
        self.assertFalse(
            CollectionTemplate.objects.filter(
                company=self.company_a, category=CollectionTemplate.CATEGORY_OVERDUE
            ).exists()
        )

    def test_send_collection_reminders_command_idempotency_dry_run_and_email(self):
        from io import StringIO

        from django.core import mail
        from django.core.management import call_command

        from apps.loans.models import CollectionInteraction

        today = timezone.localdate()
        # Cria 1 título D-3, 1 título D0 e 1 título D+3 na empresa A, e 1 D0 na empresa B
        loan_d_minus_3 = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=27),
            first_payment_date=today + timedelta(days=3),
        )
        loan_d0 = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('400.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=30),
            first_payment_date=today,
        )
        loan_d_plus_3 = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a2,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=33),
            first_payment_date=today - timedelta(days=3),
        )
        emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=30),
            first_payment_date=today,
        )

        # 1) --dry-run não cria registros nem dispara e-mails
        out_dry = StringIO()
        call_command(
            'send_collection_reminders',
            date=today.isoformat(),
            company_id=self.company_a.pk,
            dry_run=True,
            stdout=out_dry,
        )
        self.assertIn('DRY-RUN', out_dry.getvalue())
        self.assertEqual(CollectionInteraction.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

        # 2) Execução real com --send-email para company_a processa 3 títulos e envia 2 e-mails
        out_run1 = StringIO()
        call_command(
            'send_collection_reminders',
            date=today.isoformat(),
            company_id=self.company_a.pk,
            send_email=True,
            stdout=out_run1,
        )
        self.assertEqual(CollectionInteraction.objects.filter(company=self.company_a).count(), 3)
        self.assertEqual(CollectionInteraction.objects.filter(company=self.company_b).count(), 0)
        self.assertEqual(len(mail.outbox), 2)
        stages = set(
            CollectionInteraction.objects.filter(company=self.company_a).values_list(
                'reminder_stage', flat=True
            )
        )
        self.assertEqual(
            stages,
            {
                CollectionInteraction.STAGE_D_MINUS_3,
                CollectionInteraction.STAGE_D0,
                CollectionInteraction.STAGE_D_PLUS_3,
            },
        )
        self.assertTrue(loan_d_minus_3.payments.first().collection_interactions.exists())
        self.assertTrue(loan_d0.payments.first().collection_interactions.exists())
        self.assertTrue(loan_d_plus_3.payments.first().collection_interactions.exists())

        # 3) Segunda execução é 100% idempotente (0 novos registros, 0 novos e-mails)
        out_run2 = StringIO()
        call_command(
            'send_collection_reminders',
            date=today.isoformat(),
            company_id=self.company_a.pk,
            send_email=True,
            stdout=out_run2,
        )
        self.assertEqual(CollectionInteraction.objects.filter(company=self.company_a).count(), 3)
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn('3 já processado(s)', out_run2.getvalue())

        # 4) Estágios duplicados no CLI são deduplicados e sacado sem contato usa CHANNEL_OTHER
        no_contact_debtor = Debtor.objects.create(
            company=self.company_a, name='Sem Contato', whatsapp='', email=''
        )
        loan_nc = emit_bordero_directly(
            company=self.company_a,
            debtor=no_contact_debtor,
            user=self.user_a,
            amount_borrowed=Decimal('100.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=30),
            first_payment_date=today,
        )
        out_dup = StringIO()
        call_command(
            'send_collection_reminders',
            date=today.isoformat(),
            company_id=self.company_a.pk,
            stages='d0,d0',
            dry_run=True,
            stdout=out_dup,
        )
        self.assertEqual(out_dup.getvalue().count('[DRY-RUN][Vencimento Hoje D0]'), 1)

        call_command(
            'send_collection_reminders',
            date=today.isoformat(),
            company_id=self.company_a.pk,
            stages='d0',
            stdout=StringIO(),
        )
        nc_ci = CollectionInteraction.objects.get(payment=loan_nc.payments.first())
        self.assertEqual(nc_ci.channel, CollectionInteraction.CHANNEL_OTHER)

    def test_promises_auto_close_on_lifecycle_ops_and_closed_ptp_blocked(self):
        from apps.loans.models import CollectionInteraction
        from apps.loans.services.collections import CollectionService
        from apps.loans.services.operations import (
            cancel_bordero,
            regenerate_unpaid_promissories,
            renegotiate_bordero,
        )

        today = timezone.localdate()

        def make_loan_with_ptp():
            loan = emit_bordero_directly(
                company=self.company_a,
                debtor=self.debtor_a,
                user=self.user_a,
                amount_borrowed=Decimal('300.00'),
                interest_rate=Decimal('5.00'),
                num_installments=2,
                loan_date=today - timedelta(days=20),
                first_payment_date=today + timedelta(days=10),
            )
            np = loan.payments.order_by('installment_number').first()
            ptp = CollectionService.record_interaction(
                company=self.company_a,
                debtor=self.debtor_a,
                payment=np,
                channel=CollectionInteraction.CHANNEL_WHATSAPP,
                outcome=CollectionInteraction.OUTCOME_PROMISED,
                promised_date=today + timedelta(days=2),
                promised_amount=np.remaining_amount,
                user=self.user_a,
            )
            return loan, np, ptp

        # 1) Cancelamento formal fecha promessas abertas
        loan_c, _, ptp_c = make_loan_with_ptp()
        cancel_bordero(loan_c, user=self.user_a, reason='Cancelado em teste')
        ptp_c.refresh_from_db()
        self.assertEqual(ptp_c.promise_resolution, CollectionInteraction.RESOLUTION_CANCELLED)
        self.assertIsNotNone(ptp_c.promise_resolved_at)

        # 2) Renegociação fecha promessas abertas
        loan_r, _, ptp_r = make_loan_with_ptp()
        renegotiate_bordero(
            loan_r,
            user=self.user_a,
            loan_date=today,
            charges_amount=Decimal('0.00'),
            discount_amount=Decimal('0.00'),
            entry_amount=Decimal('0.00'),
            interest_rate=Decimal('5.00'),
            num_installments=2,
            first_payment_date=today + timedelta(days=30),
        )
        ptp_r.refresh_from_db()
        self.assertEqual(ptp_r.promise_resolution, CollectionInteraction.RESOLUTION_SUPERSEDED)
        self.assertIsNotNone(ptp_r.promise_resolved_at)

        # 3) Quitação antecipada fecha promessas abertas
        loan_e, _, ptp_e = make_loan_with_ptp()
        PromissoryPaymentService.early_payoff(
            loan=loan_e,
            payoff_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        ptp_e.refresh_from_db()
        self.assertEqual(ptp_e.promise_resolution, CollectionInteraction.RESOLUTION_FULFILLED)
        self.assertIsNotNone(ptp_e.promise_resolved_at)

        # 4) Edição/regeneração de promissórias NÃO deixa promessa órfã ativa
        loan_u, _, ptp_u = make_loan_with_ptp()
        loan_u.num_installments = 3
        regenerate_unpaid_promissories(loan_u)
        ptp_u.refresh_from_db()
        self.assertIsNone(ptp_u.payment_id)
        self.assertEqual(ptp_u.promise_resolution, CollectionInteraction.RESOLUTION_SUPERSEDED)
        self.assertIsNotNone(ptp_u.promise_resolved_at)

        # 5) Exclusão de borderô (LoanDeleteView) NÃO deixa promessa órfã ativa
        self.client.login(username='crm_a', password='password123')
        loan_d, _, ptp_d = make_loan_with_ptp()
        del_resp = self.client.post(reverse('loan-delete', args=(loan_d.pk,)))
        self.assertEqual(del_resp.status_code, 302)
        ptp_d.refresh_from_db()
        self.assertIsNone(ptp_d.payment_id)
        self.assertEqual(ptp_d.promise_resolution, CollectionInteraction.RESOLUTION_CANCELLED)
        self.assertIsNotNone(ptp_d.promise_resolved_at)

        # Nenhuma promessa órfã permanece em open_promises()
        self.assertEqual(
            CollectionInteraction.objects.filter(company=self.company_a).open_promises().count(),
            0,
        )

        # 6) Promessa em parcela quitada é bloqueada; contato não-PTP funciona
        paid_np = loan_e.payments.order_by('installment_number').first()
        with self.assertRaises(ValidationError):
            CollectionService.record_interaction(
                company=self.company_a,
                debtor=self.debtor_a,
                payment=paid_np,
                channel=CollectionInteraction.CHANNEL_WHATSAPP,
                outcome=CollectionInteraction.OUTCOME_PROMISED,
                promised_date=today + timedelta(days=1),
                user=self.user_a,
            )

        # Contato não-PTP em parcela quitada mesmo com resíduo '0,00' passa sem erro oculto
        non_ptp_resp = self.client.post(
            reverse('collection-interaction-create'),
            data={
                'modal': '1',
                'modal_view': 'timeline',
                'fixed_debtor_id': self.debtor_a.pk,
                'fixed_payment_id': paid_np.pk,
                'debtor': self.debtor_a.pk,
                'payment': paid_np.pk,
                'channel': CollectionInteraction.CHANNEL_WHATSAPP,
                'outcome': CollectionInteraction.OUTCOME_OTHER,
                'promised_date': '',
                'promised_amount': '0,00',
                'notes': 'Confirmação de recibo enviado',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(non_ptp_resp.status_code, 204)

        # Erro de validação no modal de timeline preserva o modal completo (histórico + título)
        open_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('200.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=5),
        )
        open_np = open_loan.payments.first()
        err_timeline_resp = self.client.post(
            reverse('collection-interaction-create'),
            data={
                'modal': '1',
                'modal_view': 'timeline',
                'fixed_debtor_id': self.debtor_a.pk,
                'fixed_payment_id': open_np.pk,
                'debtor': self.debtor_a.pk,
                'payment': open_np.pk,
                'channel': CollectionInteraction.CHANNEL_PHONE,
                'outcome': CollectionInteraction.OUTCOME_PROMISED,
                'promised_date': '',
                'notes': '',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(err_timeline_resp.status_code, 200)
        self.assertContains(err_timeline_resp, 'Histórico desta Promissória')
        self.assertContains(err_timeline_resp, 'Informe a data combinada')

        # Acesso direto (sem HX-Request) à timeline renderiza página completa com layout base
        full_page_resp = self.client.get(
            reverse('promissory-collection-timeline', args=(open_np.pk,))
        )
        self.assertEqual(full_page_resp.status_code, 200)
        self.assertContains(full_page_resp, '<!DOCTYPE html>')
        self.assertContains(full_page_resp, 'Histórico desta Promissória')

        # Templates têm IDs HTML únicos por estágio (sem duplicidade id_title)
        tpl_resp = self.client.get(reverse('collection-templates'))
        self.assertEqual(tpl_resp.status_code, 200)
        self.assertContains(tpl_resp, 'id="id_preventive_title"')
        self.assertContains(tpl_resp, 'id="id_due_today_title"')
        self.assertContains(tpl_resp, 'id="id_overdue_title"')


class ReportsAndCalendarFeatureTest(TestCase):
    """Testes para FEAT-06 (#37): Aging, DRE, exportações CSV streaming e Calendário."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user_a = User.objects.create_user(username='rep_a', password='password123')
        self.user_b = User.objects.create_user(username='rep_b', password='password123')
        self.company_a = Company.objects.create(name='Carteira Relatórios A')
        self.company_b = Company.objects.create(name='Carteira Relatórios B')
        CompanyMembership.objects.create(user=self.user_a, company=self.company_a, role='owner')
        CompanyMembership.objects.create(user=self.user_b, company=self.company_b, role='owner')

        self.debtor_a1 = Debtor.objects.create(
            company=self.company_a,
            name='Helena Rentável',
            whatsapp='11999990001',
            trust_score=820,
        )
        self.debtor_a2 = Debtor.objects.create(
            company=self.company_a,
            name='=HYPERLINK("http://evil.local")',
            whatsapp='11999990002',
            trust_score=480,
        )
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Segredo Empresa B',
            whatsapp='11999990003',
            trust_score=700,
        )

    def test_aging_report_buckets_single_query_drilldown_and_isolation(self):
        from apps.loans.services.reports import PortfolioReportService

        today = timezone.localdate()

        # 1 título atrasado em cada faixa (1-7d, 8-30d, 31-60d, 60+d) + 1 a vencer + 1 emp B
        for days_back, amount in (
            (3, Decimal('100.00')),
            (15, Decimal('200.00')),
            (45, Decimal('300.00')),
            (90, Decimal('400.00')),
        ):
            emit_bordero_directly(
                company=self.company_a,
                debtor=self.debtor_a1,
                user=self.user_a,
                amount_borrowed=amount,
                interest_rate=Decimal('0.00'),
                num_installments=1,
                loan_date=today - timedelta(days=days_back + 30),
                first_payment_date=today - timedelta(days=days_back),
            )
        # 1 título a vencer (+10d -> compõe saldo aberto de R$ 1.500,00)
        emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a1,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=10),
            first_payment_date=today + timedelta(days=10),
        )
        # Título atrasado da Empresa B NÃO pode entrar na Empresa A
        emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('9000.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=120),
            first_payment_date=today - timedelta(days=75),
        )

        # 1 única query SQL para todo o Aging!
        with self.assertNumQueries(1):
            aging = PortfolioReportService.build_aging_report(self.company_a, reference_date=today)

        self.assertEqual(aging.total_overdue_count, 4)
        self.assertEqual(aging.total_overdue_amount, Decimal('1000.00'))
        self.assertEqual(aging.total_open_portfolio, Decimal('1500.00'))
        self.assertEqual(aging.default_rate_pct, Decimal('66.7'))

        by_code = {b.code: b for b in aging.buckets}
        self.assertEqual(by_code['1_7'].total_amount, Decimal('100.00'))
        self.assertEqual(by_code['1_7'].share_of_overdue_pct, Decimal('10.0'))
        self.assertEqual(by_code['8_30'].total_amount, Decimal('200.00'))
        self.assertEqual(by_code['31_60'].total_amount, Decimal('300.00'))
        self.assertEqual(by_code['60_plus'].total_amount, Decimal('400.00'))
        self.assertEqual(by_code['60_plus'].share_of_overdue_pct, Decimal('40.0'))

        # Views: Central de Relatórios + drill-down HTMX + Promissórias filtradas por aging
        self.client.login(username='rep_a', password='password123')
        rep_resp = self.client.get(reverse('reports-center'))
        self.assertEqual(rep_resp.status_code, 200)
        self.assertContains(rep_resp, 'Aging de Inadimplência')
        self.assertNotContains(rep_resp, 'Segredo Empresa B')

        # Drill-down HTMX curto-circuita sem rodar Aging/DRE completos (<= 1 query de negócio)
        with CaptureQueriesContext(connection) as hx_ctx:
            hx_resp = self.client.get(
                f"{reverse('reports-center')}?partial=aging&aging=60_plus",
                HTTP_HX_REQUEST='true',
            )
        self.assertEqual(hx_resp.status_code, 200)
        self.assertContains(hx_resp, 'Acima de 60 dias')
        self.assertContains(hx_resp, 'R$ 400,00')
        self.assertNotContains(hx_resp, 'R$ 100,00')
        dre_tx_queries = [
            q['sql'] for q in hx_ctx.captured_queries if 'paymenttransaction' in q['sql'].lower()
        ]
        self.assertEqual(dre_tx_queries, [])

        prom_resp = self.client.get(f"{reverse('promissory-list')}?tab=overdue&aging=8_30")
        self.assertEqual(prom_resp.status_code, 200)
        self.assertEqual(len(prom_resp.context['promissories']), 1)
        self.assertEqual(prom_resp.context['promissories'][0].amount, Decimal('200.00'))

    def test_dre_report_realized_cash_revenue_ranking_and_isolation(self):
        from apps.loans.services.operations import renegotiate_bordero
        from apps.loans.services.reports import PortfolioReportService

        today = timezone.localdate()
        start = today - timedelta(days=20)
        end = today

        # 1) Borderô novo (R$ 1.000 + 20% fixo = R$ 1.200; 2x R$ 600 -> juros R$ 100/parcela)
        loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a1,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('20.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today - timedelta(days=10),
            first_payment_date=today - timedelta(days=5),
        )
        np1, np2 = list(loan_a.payments.order_by('installment_number'))
        # Quita np1 com R$ 30 de multa e R$ 10 de desconto -> recebido = 600 + 30 - 10 = R$ 620
        res1 = PromissoryPaymentService.settle(
            payment=np1,
            received_amount=Decimal('620.00'),
            paid_date=today - timedelta(days=2),
            late_fee_amount=Decimal('30.00'),
            discount_amount=Decimal('10.00'),
            user=self.user_a,
        )
        # Baixa + estorno em np2 -> NÃO pode entrar no DRE
        res2 = PromissoryPaymentService.settle(
            payment=np2,
            received_amount=Decimal('200.00'),
            paid_date=today - timedelta(days=1),
            user=self.user_a,
        )
        PromissoryPaymentService.reverse_transaction(tx=res2.transaction, user=self.user_a)

        # 2) Renegociação no período NÃO infla new_principal_loaned
        loan_old = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a2,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=60),
            first_payment_date=today - timedelta(days=30),
        )
        renegotiate_bordero(
            loan_old,
            user=self.user_a,
            loan_date=today - timedelta(days=1),
            charges_amount=Decimal('0.00'),
            discount_amount=Decimal('0.00'),
            entry_amount=Decimal('0.00'),
            interest_rate=Decimal('10.00'),
            num_installments=2,
            first_payment_date=today + timedelta(days=29),
        )

        # 3) Recebimento na Empresa B NÃO pode vazar
        loan_b = emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('5000.00'),
            interest_rate=Decimal('50.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today - timedelta(days=5),
            first_payment_date=today,
        )
        PromissoryPaymentService.settle(
            payment=loan_b.payments.first(),
            received_amount=Decimal('7500.00'),
            paid_date=today,
            user=self.user_b,
        )

        with CaptureQueriesContext(connection) as dre_ctx:
            dre = PortfolioReportService.build_dre_report(
                self.company_a, start_date=start, end_date=end
            )
        self.assertLessEqual(len(dre_ctx), 4)
        self.assertEqual(dre.new_principal_loaned, Decimal('1000.00'))
        self.assertEqual(dre.new_loans_count, 1)
        self.assertEqual(dre.renegotiated_principal, Decimal('500.00'))
        self.assertEqual(dre.renegotiated_loans_count, 1)
        self.assertEqual(dre.total_received, Decimal('620.00'))
        self.assertEqual(dre.transactions_count, 1)
        self.assertEqual(dre.late_fees_received, Decimal('30.00'))
        self.assertEqual(dre.discounts_granted, Decimal('10.00'))
        # Identidade contábil exata sem dupla dedução de desconto:
        # Parcela 600 (500 principal + 100 juros), +30 multa -10 desconto -> recebido = 620
        # Juros brutos = 100, Multa = 30, Bruta = 130, Desconto = 10, Líquida = 120, Principal = 500
        self.assertEqual(dre.realized_interest, Decimal('100.00'))
        self.assertEqual(dre.gross_revenue, Decimal('130.00'))
        self.assertEqual(dre.net_revenue, Decimal('120.00'))
        self.assertEqual(dre.realized_principal, Decimal('500.00'))
        self.assertEqual(dre.realized_principal + dre.net_revenue, dre.total_received)
        self.assertEqual(len(dre.top_clients), 1)
        self.assertEqual(dre.top_clients[0].debtor_id, self.debtor_a1.pk)
        self.assertEqual(dre.top_clients[0].net_revenue, Decimal('120.00'))
        self.assertIsNotNone(res1.transaction)

        # 4) Quitação antecipada no dia 0 (100% de desconto dos juros futuros) => net_revenue = 0,00
        company_ep = Company.objects.create(name='Carteira BreakEven')
        debtor_ep = Debtor.objects.create(company=company_ep, name='Cliente Antecipado')
        loan_ep = emit_bordero_directly(
            company=company_ep,
            debtor=debtor_ep,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('20.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        PromissoryPaymentService.early_payoff(
            loan=loan_ep,
            payoff_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        dre_ep = PortfolioReportService.build_dre_report(
            company_ep, start_date=today, end_date=today
        )
        self.assertEqual(dre_ep.total_received, Decimal('1000.00'))
        self.assertEqual(dre_ep.realized_interest, Decimal('200.00'))
        self.assertEqual(dre_ep.discounts_granted, Decimal('200.00'))
        self.assertEqual(dre_ep.net_revenue, Decimal('0.00'))
        self.assertEqual(dre_ep.realized_principal, Decimal('1000.00'))

    def test_csv_exports_bom_filters_formula_injection_and_isolation(self):
        today = timezone.localdate()
        loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a2,
            user=self.user_a,
            amount_borrowed=Decimal('850.50'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
            purpose='+SUM(A1:A5) Giro',
        )
        emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('9999.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

        self.client.login(username='rep_a', password='password123')

        # 1) Exportação de Clientes (BOM UTF-8, neutraliza =HYPERLINK, isola empresa B)
        import csv
        from io import StringIO

        cli_resp = self.client.get(reverse('customers:client_export_csv'))
        self.assertEqual(cli_resp.status_code, 200)
        self.assertIn('text/csv', cli_resp['Content-Type'])
        self.assertEqual(cli_resp['X-Content-Type-Options'], 'nosniff')
        cli_body = b''.join(cli_resp.streaming_content).decode('utf-8')
        self.assertTrue(cli_body.startswith('\ufeff'))
        cli_rows = list(csv.reader(StringIO(cli_body.lstrip('\ufeff')), delimiter=';'))
        cli_names = [row[0] for row in cli_rows[1:]]
        self.assertIn('Helena Rentável', cli_names)
        self.assertIn('\'=HYPERLINK("http://evil.local")', cli_names)
        self.assertNotIn('Segredo Empresa B', cli_body)

        cli_filtered = self.client.get(
            f"{reverse('customers:client_export_csv')}?search=Helena"
        )
        cli_filtered_body = b''.join(cli_filtered.streaming_content).decode('utf-8')
        self.assertIn('Helena Rentável', cli_filtered_body)
        self.assertNotIn('HYPERLINK', cli_filtered_body)

        # 2) Exportação de Borderôs (neutraliza +SUM, formata BR 850,50, isola empresa B)
        loan_resp = self.client.get(reverse('loan-export-csv'))
        self.assertEqual(loan_resp.status_code, 200)
        loan_body = b''.join(loan_resp.streaming_content).decode('utf-8')
        self.assertTrue(loan_body.startswith('\ufeff'))
        self.assertIn(loan_a.code, loan_body)
        self.assertIn('850,50', loan_body)
        self.assertIn("'+SUM(A1:A5) Giro", loan_body)
        self.assertNotIn('Segredo Empresa B', loan_body)

        # POST em exportação CSV é rejeitado (405)
        self.assertEqual(self.client.post(reverse('customers:client_export_csv')).status_code, 405)

        # 3) Exportação de Promissórias respeitando tab + aging (e formato "1 de 1" anti-data Excel)
        prom_resp = self.client.get(f"{reverse('promissory-export-csv')}?tab=overdue&aging=8_30")
        self.assertEqual(prom_resp.status_code, 200)
        prom_body = b''.join(prom_resp.streaming_content).decode('utf-8')
        self.assertTrue(prom_body.startswith('\ufeff'))
        self.assertIn(loan_a.payments.first().display_code, prom_body)
        self.assertIn(';1 de 1;', prom_body)
        self.assertNotIn('Segredo Empresa B', prom_body)

        prom_other_bucket = self.client.get(
            f"{reverse('promissory-export-csv')}?tab=overdue&aging=60_plus"
        )
        other_body = b''.join(prom_other_bucket.streaming_content).decode('utf-8')
        self.assertNotIn(loan_a.payments.first().display_code, other_body)

    def test_due_calendar_navigation_htmx_day_detail_and_isolation(self):
        from apps.loans.services.reports import PortfolioReportService

        today = timezone.localdate()
        due_day = today.replace(day=15) if today.day != 15 else today.replace(day=14)
        loan_a = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a1,
            user=self.user_a,
            amount_borrowed=Decimal('600.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=due_day - timedelta(days=30),
            first_payment_date=due_day,
        )
        np_a = loan_a.payments.first()
        PromissoryPaymentService.settle(
            payment=np_a,
            received_amount=Decimal('250.00'),
            paid_date=today,
            user=self.user_a,
        )
        emit_bordero_directly(
            company=self.company_b,
            debtor=self.debtor_b,
            user=self.user_b,
            amount_borrowed=Decimal('4000.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=due_day - timedelta(days=30),
            first_payment_date=due_day,
        )

        # Calendário mensal executa exatamente 2 queries SQL agregadas
        with self.assertNumQueries(2):
            cal = PortfolioReportService.build_calendar_month(
                self.company_a,
                year=today.year,
                month=today.month,
                reference_date=today,
            )
        self.assertEqual(cal.month_expected_total, Decimal('600.00'))
        self.assertEqual(cal.month_received_total, Decimal('250.00'))
        self.assertEqual(cal.month_expected_count, 1)

        self.client.login(username='rep_a', password='password123')
        cal_url = f"{reverse('due-calendar')}?month={today.year:04d}-{today.month:02d}"
        cal_resp = self.client.get(cal_url)
        self.assertEqual(cal_resp.status_code, 200)
        self.assertContains(cal_resp, cal.month_label)
        self.assertNotContains(cal_resp, 'Segredo Empresa B')

        # Inspeção diária via HTMX lista a promissória do dia
        day_url = reverse('calendar-day-detail', args=(due_day.isoformat(),))
        hx_day = self.client.get(day_url, HTTP_HX_REQUEST='true')
        self.assertEqual(hx_day.status_code, 200)
        self.assertContains(hx_day, 'Helena Rentável')
        self.assertContains(hx_day, np_a.display_code)
        self.assertNotContains(hx_day, 'Segredo Empresa B')

        # Inspeção do dia do recebimento mostra o recibo efetivado
        hx_rec = self.client.get(
            reverse('calendar-day-detail', args=(today.isoformat(),)),
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(hx_rec.status_code, 200)
        self.assertContains(hx_rec, 'Recebimentos Efetivados no Caixa')
        self.assertContains(hx_rec, 'R$ 250,00')

        # Acesso direto sem HTMX redireciona para o calendário no mês/dia
        direct_day = self.client.get(day_url)
        self.assertEqual(direct_day.status_code, 302)
        self.assertIn(f'day={due_day.isoformat()}', direct_day['Location'])

        # Data inválida retorna 404
        self.assertEqual(
            self.client.get(reverse('calendar-day-detail', args=('2026-99-99',))).status_code,
            404,
        )


class PublicBorderoPortalAndGuarantorTests(TestCase):
    """Testa Portal Único do Sacado (/contrato/<token>/), Gamificação e Avalistas/Garantias."""

    def setUp(self):
        self.user_a = User.objects.create_user(username='portal_a', password='password123')
        self.user_b = User.objects.create_user(username='portal_b', password='password123')
        self.company_a = Company.objects.create(
            name='CrediPortal Alpha',
            pix_key_type='email',
            pix_key='financeiro@alpha.test',
            pix_beneficiary_name='CrediPortal Alpha',
            pix_city='SAO PAULO',
        )
        self.company_b = Company.objects.create(name='CrediPortal Beta')
        CompanyMembership.objects.create(
            user=self.user_a, company=self.company_a, role='owner'
        )
        CompanyMembership.objects.create(
            user=self.user_b, company=self.company_b, role='owner'
        )
        self.debtor_a = Debtor.objects.create(
            company=self.company_a,
            name='Carlos Sacado Portal',
            document='52998224725',
            whatsapp='(11) 98888-7777',
            address='Rua Privada Secreta, 999 - Centro',
            notes='ANOTACAO_INTERNA_CONFIDENCIAL',
            trust_score=670,
        )

    def test_public_portal_lgpd_pix_receipts_gamification_and_token_rotation(self):
        from apps.customers.models import CompanyBonusPolicy
        from apps.loans.models import LoanGuarantor

        today = timezone.localdate()
        loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today - timedelta(days=30),
            first_payment_date=today + timedelta(days=5),
            notes='OBSERVACAO_OPERACIONAL_INTERNA',
            guarantor_data={
                'name': 'Avalista Reservado',
                'document': '11144477735',
                'whatsapp': '(11) 97777-6666',
                'address': 'Av Sigilosa do Avalista, 50',
                'collateral_description': 'Garantia interna reservada',
            },
        )
        self.assertTrue(LoanGuarantor.objects.filter(loan=loan).exists())
        p1, p2 = list(loan.payments.order_by('installment_number'))

        # Quita parcela 1 para gerar recibo ativo no portal
        res = PromissoryPaymentService.settle(
            payment=p1,
            received_amount=p1.amount,
            paid_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        tx1 = res.transaction

        portal_url = reverse('public-bordero-portal', args=(loan.public_token,))
        # 1) Acesso anônimo sem bonificação ativa: sem card gamificado, mas com carnê, recibo e PIX
        resp = self.client.get(portal_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['X-Robots-Tag'], 'noindex, nofollow, noarchive')
        self.assertIn('no-store', resp['Cache-Control'])
        self.assertEqual(resp['Referrer-Policy'], 'no-referrer')

        # LGPD: CPF mascarado presente; dados sensíveis/internos NUNCA expostos
        self.assertContains(resp, self.debtor_a.masked_document)
        self.assertNotContains(resp, '529.982.247-25')
        self.assertNotContains(resp, '52998224725')
        self.assertNotContains(resp, 'Rua Privada Secreta')
        self.assertNotContains(resp, 'ANOTACAO_INTERNA_CONFIDENCIAL')
        self.assertNotContains(resp, 'OBSERVACAO_OPERACIONAL_INTERNA')
        self.assertNotContains(resp, '111.444.777-35')
        self.assertNotContains(resp, 'Av Sigilosa do Avalista')

        # Parcela 1 quitada exibe link do recibo; parcela 2 aberta exibe PIX Copia e Cola e link
        self.assertContains(resp, reverse('public-receipt-view', args=(tx1.public_token,)))
        self.assertContains(resp, reverse('public-promissory-view', args=(p2.public_token,)))
        self.assertContains(resp, 'Copiar PIX Copia e Cola')
        self.assertContains(resp, 'br.gov.bcb.pix')
        self.assertNotContains(resp, 'Programa Bom Pagador')

        # Isolamento de capacidade: /titulo/<token>/ NÃO expõe /contrato/<loan.public_token>/
        prom_resp = self.client.get(reverse('public-promissory-view', args=(p2.public_token,)))
        self.assertEqual(prom_resp.status_code, 200)
        self.assertNotContains(prom_resp, loan.public_token)

        # Query budget anti-N+1 do Portal Público (<= 4 queries sem gamificação)
        with self.assertNumQueries(3):
            self.client.get(portal_url)

        # 2) Ativa política de bonificação -> card gamificado aparece com incentivo claro
        policy = CompanyBonusPolicy.get_or_create_for_company(self.company_a)
        policy.is_enabled = True
        policy.save(update_fields=['is_enabled'])

        # Ajusta score para 670 (30 pts abaixo de Bom Pagador 700)
        self.debtor_a.trust_score = 670
        self.debtor_a.save()

        resp_gam = self.client.get(portal_url)
        self.assertEqual(resp_gam.status_code, 200)
        self.assertContains(resp_gam, 'Programa Bom Pagador')
        self.assertContains(resp_gam, 'Faltam 30 pts para alcançar Bom Pagador')
        self.assertContains(resp_gam, '-1 p.p.')

        # Score VIP (900 pts) exibe mensagem de faixa máxima e modo percentual relativo
        policy.discount_mode = CompanyBonusPolicy.MODE_RELATIVE_PERCENT
        policy.save(update_fields=['discount_mode'])
        self.debtor_a.trust_score = 900
        self.debtor_a.save()
        resp_vip = self.client.get(portal_url)
        self.assertContains(resp_vip, 'atingiu a faixa máxima')
        self.assertContains(resp_vip, '-2%')

        # Atraso em OUTRO contrato da mesma empresa pausa o bônus quando require_zero_overdue=True
        other_overdue_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('200.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        resp_paused = self.client.get(portal_url)
        self.assertContains(resp_paused, 'Regularize as parcelas em atraso')
        other_overdue_loan.payments.all().delete()
        other_overdue_loan.delete()

        # 3) Pedido pendente e cancelado retornam 404 no portal e não rotacionam token
        from apps.loans.services.operations import (
            cancel_bordero,
            create_proposal,
            renegotiate_bordero,
        )

        pending = create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        pending_portal = reverse('public-bordero-portal', args=(pending.public_token,))
        self.assertEqual(self.client.get(pending_portal).status_code, 404)
        pending_old_tok = pending.public_token
        self.client.login(username='portal_a', password='password123')
        self.client.post(reverse('bordero-rotate-token', args=(pending.pk,)))
        pending.refresh_from_db()
        self.assertEqual(pending.public_token, pending_old_tok)
        self.client.logout()

        # 4) Rotação de token revoga link antigo e protege contra cross-tenant
        old_token = loan.public_token
        rotate_url = reverse('bordero-rotate-token', args=(loan.pk,))

        # Cross-tenant bloqueado (404)
        self.client.login(username='portal_b', password='password123')
        self.assertEqual(self.client.post(rotate_url).status_code, 404)

        # Dono rotaciona com sucesso
        self.client.login(username='portal_a', password='password123')
        self.assertEqual(self.client.get(rotate_url).status_code, 405)
        rot_resp = self.client.post(rotate_url)
        self.assertEqual(rot_resp.status_code, 302)
        loan.refresh_from_db()
        self.assertNotEqual(loan.public_token, old_token)
        self.assertEqual(
            self.client.get(reverse('public-bordero-portal', args=(old_token,))).status_code,
            404,
        )
        new_portal = reverse('public-bordero-portal', args=(loan.public_token,))
        self.assertEqual(self.client.get(new_portal).status_code, 200)

        # 5) Atalho WhatsApp do Portal redireciona para wa.me contendo URL /contrato/<token>/
        wa_resp = self.client.get(reverse('bordero-portal-whatsapp', args=(loan.pk,)))
        self.assertEqual(wa_resp.status_code, 302)
        self.assertIn('wa.me/5511988887777', wa_resp['Location'])
        self.assertIn(loan.public_token, wa_resp['Location'])

        # 6) Borderô renegociado preserva progresso real (1/2, não 1/1) e exibe recibo da entrada
        reneg_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('900.00'),
            interest_rate=Decimal('0.00'),
            num_installments=3,
            loan_date=today - timedelta(days=30),
            first_payment_date=today + timedelta(days=10),
        )
        rp1 = reneg_loan.payments.order_by('installment_number').first()
        PromissoryPaymentService.settle(
            payment=rp1,
            received_amount=rp1.amount,
            paid_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        reneg_res = renegotiate_bordero(
            reneg_loan,
            user=self.user_a,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            interest_rate=Decimal('5.00'),
            num_installments=2,
            entry_amount=Decimal('150.00'),
        )
        reneg_portal = self.client.get(
            reverse('public-bordero-portal', args=(reneg_loan.public_token,))
        )
        self.assertEqual(reneg_portal.status_code, 200)
        self.assertEqual(reneg_portal.context['total_installments'], 3)
        self.assertEqual(reneg_portal.context['paid_installments'], 1)
        self.assertEqual(reneg_portal.context['progress_percent'], 33)
        self.assertEqual(reneg_portal.context['paid_amount'], Decimal('450.00'))
        self.assertContains(reneg_portal, 'Renegociada em acordo')
        self.assertContains(
            reneg_portal,
            reverse('public-receipt-view', args=(reneg_res.entry_transaction.public_token,)),
        )

        # 7) Borderô cancelado não é acessível no portal e não rotaciona token
        cancel_bordero(loan, user=self.user_a, reason='Desistência')
        self.assertEqual(self.client.get(new_portal).status_code, 404)
        cancelled_tok = loan.public_token
        self.client.post(reverse('bordero-rotate-token', args=(loan.pk,)))
        loan.refresh_from_db()
        self.assertEqual(loan.public_token, cancelled_tok)

    def test_guarantor_and_collateral_crud_validation_and_print_rendering(self):
        from apps.loans.models import LoanGuarantor

        today = timezone.localdate()
        self.client.login(username='portal_a', password='password123')

        # 1) Validação: preencher CPF do avalista sem nome falha e CPF inválido falha
        bad_resp = self.client.post(
            reverse('loan-create'),
            {
                'debtor': str(self.debtor_a.pk),
                'amount_borrowed': '1000,00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '10.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '2',
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'guarantor-name': '',
                'guarantor-document': '111.444.777-35',
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertContains(bad_resp, 'Informe o nome completo do avalista')

        bad_cpf_resp = self.client.post(
            reverse('loan-create'),
            {
                'debtor': str(self.debtor_a.pk),
                'amount_borrowed': '1000,00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '10.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '2',
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'guarantor-name': 'Avalista CPF Inválido',
                'guarantor-document': '123.456.789-00',
            },
        )
        self.assertEqual(bad_cpf_resp.status_code, 200)
        self.assertContains(bad_cpf_resp, 'CPF inválido')
        self.assertEqual(Loan.objects.filter(company=self.company_a).count(), 0)

        # Fluxo pedido -> análise/aprovação preserva e permite atualizar avalista
        prop_resp = self.client.post(
            reverse('proposal-create'),
            {
                'debtor': str(self.debtor_a.pk),
                'amount_borrowed': '800,00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '10.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '2',
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'guarantor-name': 'Avalista Proposta Inicial',
                'guarantor-document': '111.444.777-35',
            },
        )
        self.assertEqual(prop_resp.status_code, 302)
        proposal = Loan.objects.select_related('guarantor').get(
            company=self.company_a, status=Loan.STATUS_PENDING_APPROVAL
        )
        self.assertEqual(proposal.guarantor.name, 'Avalista Proposta Inicial')

        approve_resp = self.client.post(
            reverse('proposal-review', args=(proposal.pk,)),
            {
                'action': 'approve',
                'amount_borrowed': '800,00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '10.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '2',
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'guarantor-name': 'Avalista Aprovado Final',
                'guarantor-document': '111.444.777-35',
                'guarantor-collateral_description': 'Nota fiscal de equipamento',
            },
        )
        self.assertEqual(approve_resp.status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Loan.STATUS_ACTIVE)
        self.assertEqual(proposal.guarantor.name, 'Avalista Aprovado Final')
        self.assertEqual(proposal.guarantor.collateral_description, 'Nota fiscal de equipamento')
        proposal.delete()

        # 2) Emissão de borderô com Avalista e Garantia válidos
        create_resp = self.client.post(
            reverse('loan-create'),
            {
                'debtor': str(self.debtor_a.pk),
                'amount_borrowed': '1200,00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '10.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '2',
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'guarantor-name': 'Marcos Avalista Formal',
                'guarantor-document': '111.444.777-35',
                'guarantor-whatsapp': '11966665555',
                'guarantor-address': 'Rua do Avalista, 100 - São Paulo/SP',
                'guarantor-collateral_description': 'Veículo Honda Civic Placa ABC-1D23',
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        loan = Loan.objects.select_related('guarantor').get(company=self.company_a)
        self.assertEqual(loan.guarantor.name, 'Marcos Avalista Formal')
        self.assertEqual(loan.guarantor.document, '11144477735')
        self.assertEqual(loan.guarantor.whatsapp, '(11) 96666-5555')
        self.assertEqual(
            loan.guarantor.collateral_description, 'Veículo Honda Civic Placa ABC-1D23'
        )

        # 3) Impressão do Borderô e Notas Promissórias preenche bloco do Avalista automaticamente
        print_bordero = self.client.get(reverse('bordero-print', args=(loan.pk,)))
        self.assertEqual(print_bordero.status_code, 200)
        self.assertContains(print_bordero, 'Marcos Avalista Formal')
        self.assertContains(print_bordero, '111.444.777-35')
        self.assertContains(print_bordero, 'Veículo Honda Civic Placa ABC-1D23')
        self.assertContains(print_bordero, 'Avalista / Fiador')

        print_proms = self.client.get(reverse('bordero-promissories-print', args=(loan.pk,)))
        self.assertEqual(print_proms.status_code, 200)
        self.assertContains(print_proms, 'Marcos Avalista Formal')
        self.assertContains(print_proms, '111.444.777-35')
        self.assertContains(print_proms, 'Rua do Avalista, 100')
        self.assertNotContains(print_proms, 'Avalista (opcional)')

        p1 = loan.payments.order_by('installment_number').first()
        print_single = self.client.get(reverse('promissory-print', args=(p1.pk,)))
        self.assertEqual(print_single.status_code, 200)
        self.assertContains(print_single, 'Marcos Avalista Formal')

        # 4) Mesmo após quitação parcial (borderô travado), avalista/garantia segue editável
        PromissoryPaymentService.settle(
            payment=p1,
            received_amount=p1.amount,
            paid_date=today,
            payment_method=LoanPayment.METHOD_PIX,
            user=self.user_a,
        )
        update_resp = self.client.post(
            reverse('loan-update', args=(loan.pk,)),
            {
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'purpose': 'Capital atualizado',
                'notes': '',
                'guarantor-name': '',
                'guarantor-document': '',
                'guarantor-whatsapp': '',
                'guarantor-address': '',
                'guarantor-collateral_description': 'Cheque caução nº 9988',
            },
        )
        self.assertEqual(update_resp.status_code, 302)
        loan.refresh_from_db()
        self.assertEqual(loan.guarantor.name, '')
        self.assertEqual(loan.guarantor.collateral_description, 'Cheque caução nº 9988')

        # Sem avalista nominado, promissória volta ao fallback "Avalista (opcional)"
        print_fallback = self.client.get(reverse('bordero-promissories-print', args=(loan.pk,)))
        self.assertContains(print_fallback, 'Avalista (opcional)')

        # Limpar todos os campos de garantia remove o registro LoanGuarantor
        self.client.post(
            reverse('loan-update', args=(loan.pk,)),
            {
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'purpose': 'Capital atualizado',
                'notes': '',
                'guarantor-name': '',
                'guarantor-document': '',
                'guarantor-whatsapp': '',
                'guarantor-address': '',
                'guarantor-collateral_description': '',
            },
        )
        self.assertFalse(LoanGuarantor.objects.filter(loan=loan).exists())
