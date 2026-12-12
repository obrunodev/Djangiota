import os
import tempfile
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models import RestrictedError
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.loans.models import Loan
from apps.loans.services.operations import emit_bordero_directly
from apps.loans.services.payments import PromissoryPaymentService, sync_overdue_for_company
from apps.users.models import Company, CompanyMembership

from .models import CompanyBonusPolicy, Debtor, DebtorDocument, TrustScoreEvent
from .services.bonus_policy import BonusPolicyService
from .services.trust_score import TrustScoreService
from .validators import (
    build_whatsapp_url,
    format_cpf_cnpj,
    format_phone_br,
    validate_cpf_cnpj,
)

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
        self.assertEqual(format_phone_br('11999998888'), '(11) 99999-8888')
        self.assertEqual(format_phone_br('1133334444'), '(11) 3333-4444')
        self.assertEqual(format_phone_br('5511999998888'), '+55 (11) 99999-8888')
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
            trust_score=750,
        )
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Cliente Beta',
            document='529.982.247-25',
            whatsapp='+55 11 92222-2222',
            trust_score=250,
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
                'trust_score': 500,
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Já existe um cliente cadastrado com este CPF/CNPJ')

    def test_list_search_by_cpf_and_detail_ficha_and_block_toggle(self):
        self.client.login(username='credor_a', password='password123')
        response = self.client.get(
            reverse('customers:client_list'),
            {'search': '529.982', 'trust_tier': Debtor.TIER_GOOD_PAYER},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Cliente Alpha')
        self.assertNotContains(response, 'Cliente Beta')

        detail = self.client.get(reverse('customers:client_detail', args=(self.debtor_a.pk,)))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, '529.982.247-25')
        self.assertContains(detail, 'https://wa.me/5511911111111')
        self.assertContains(detail, '750')

        toggle = self.client.post(
            reverse('customers:client_toggle_block', args=(self.debtor_a.pk,))
        )
        self.assertRedirects(toggle, reverse('customers:client_detail', args=(self.debtor_a.pk,)))
        self.debtor_a.refresh_from_db()
        self.assertTrue(self.debtor_a.is_blocked)

    def test_cannot_access_edit_adjust_block_or_delete_other_company_customer(self):
        self.client.login(username='credor_a', password='password123')

        detail_url = reverse('customers:client_detail', args=(self.debtor_b.pk,))
        update_url = reverse('customers:client_update', args=(self.debtor_b.pk,))
        adjust_url = reverse('customers:client_adjust_score', args=(self.debtor_b.pk,))
        block_url = reverse('customers:client_toggle_block', args=(self.debtor_b.pk,))
        delete_url = reverse('customers:client_delete', args=(self.debtor_b.pk,))

        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(self.client.get(update_url).status_code, 404)
        self.assertEqual(
            self.client.post(adjust_url, {'delta': 50, 'reason': 'hack'}).status_code, 404
        )
        self.assertEqual(self.client.post(block_url).status_code, 404)
        self.assertEqual(self.client.post(delete_url).status_code, 404)
        self.assertTrue(Debtor.objects.filter(pk=self.debtor_b.pk).exists())

    def test_debtor_with_loans_cannot_be_deleted_and_without_loans_can(self):
        self.client.login(username='credor_a', password='password123')
        today = timezone.localdate()
        emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('10.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

        # ORM RESTRICT protege contra exclusão em cascata direta do cliente
        with self.assertRaises(RestrictedError):
            self.debtor_a.delete()

        # GET informa bloqueio de exclusão; POST redireciona sem excluir
        delete_url = reverse('customers:client_delete', args=(self.debtor_a.pk,))
        get_resp = self.client.get(delete_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'Exclusão bloqueada')

        post_resp = self.client.post(delete_url)
        self.assertRedirects(
            post_resp, reverse('customers:client_detail', args=(self.debtor_a.pk,))
        )
        self.assertTrue(Debtor.objects.filter(pk=self.debtor_a.pk).exists())

        # Cliente sem operações pode ser excluído normalmente
        free_debtor = Debtor.objects.create(company=self.company_a, name='Sem Operações')
        free_resp = self.client.post(reverse('customers:client_delete', args=(free_debtor.pk,)))
        self.assertRedirects(free_resp, reverse('customers:client_list'))
        self.assertFalse(Debtor.objects.filter(pk=free_debtor.pk).exists())

        # Exclusão da empresa pai ainda funciona via cascata (Company -> Loan & Debtor)
        company_tmp = Company.objects.create(name='Carteira Temporária')
        debtor_tmp = Debtor.objects.create(company=company_tmp, name='Sacado Temp')
        emit_bordero_directly(
            company=company_tmp,
            debtor=debtor_tmp,
            user=self.user_a,
            amount_borrowed=Decimal('200.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=15),
        )
        company_tmp.delete()
        self.assertFalse(Company.objects.filter(pk=company_tmp.pk).exists())

    def test_debtor_detail_open_balance_ignores_late_fees_from_other_paid_loans(self):
        self.client.login(username='credor_a', password='password123')
        today = timezone.localdate()

        # Borderô 1: contratado R$ 1.000,00, quitado com multa de R$ 120,00 (total pago R$ 1.120,00)
        loan_paid = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=10),
        )
        PromissoryPaymentService.settle(
            payment=loan_paid.payments.first(),
            received_amount=Decimal('1120.00'),
            paid_date=today,
            late_fee_amount=Decimal('120.00'),
            user=self.user_a,
        )

        # Borderô 2: ativo, R$ 500,00 em aberto (multa do borderô 1 NÃO pode abater este saldo)
        emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

        resp = self.client.get(reverse('customers:client_detail', args=(self.debtor_a.pk,)))
        self.assertEqual(resp.status_code, 200)
        summary = resp.context['summary']
        self.assertEqual(summary['total_paid'], Decimal('1120.00'))
        self.assertEqual(summary['open_balance'], Decimal('500.00'))

    def test_debtor_list_pagination_preserves_all_filters_and_uses_compact_queries(self):
        self.client.login(username='credor_a', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()

        # Cria 27 clientes na faixa Bom Pagador (somando ao debtor_a = 28)
        Debtor.objects.bulk_create(
            [
                Debtor(
                    company=self.company_a,
                    name=f'Pagador Lote {i:02d}',
                    trust_score=740,
                    trust_tier=Debtor.TIER_GOOD_PAYER,
                    trust_level=Debtor.TRUST_LEVEL_HIGH,
                )
                for i in range(27)
            ]
        )

        # Listagem sem filtro reutiliza total_debtors no PrecountedPaginator (<= 7 queries)
        with CaptureQueriesContext(connection) as unfiltered_ctx:
            resp_all = self.client.get(reverse('customers:client_list'))
        self.assertEqual(resp_all.status_code, 200)
        self.assertLessEqual(len(unfiltered_ctx), 7)
        self.assertEqual(resp_all.context['page_obj'].paginator.count, 28)

        with CaptureQueriesContext(connection) as ctx:
            resp_p1 = self.client.get(
                reverse('customers:client_list'),
                {'trust_tier': Debtor.TIER_GOOD_PAYER, 'status': 'active', 'search': 'Pagador'},
            )
        self.assertEqual(resp_p1.status_code, 200)
        self.assertLessEqual(len(ctx), 8)
        self.assertTrue(resp_p1.context['is_paginated'])
        self.assertEqual(len(resp_p1.context['debtors']), 25)
        self.assertEqual(resp_p1.context['page_obj'].paginator.count, 27)
        html_p1 = resp_p1.content.decode()
        self.assertIn('trust_tier=good_payer', html_p1)
        self.assertIn('status=active', html_p1)
        self.assertIn('search=Pagador', html_p1)
        self.assertIn('page=2', html_p1)

        resp_p2 = self.client.get(
            reverse('customers:client_list'),
            {
                'trust_tier': Debtor.TIER_GOOD_PAYER,
                'status': 'active',
                'search': 'Pagador',
                'page': '2',
            },
        )
        self.assertEqual(resp_p2.status_code, 200)
        self.assertEqual(len(resp_p2.context['debtors']), 2)

        # Filtro status=overdue (Exists) + parâmetros de página inválidos
        today = timezone.localdate()
        emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=5),
        )
        overdue_resp = self.client.get(reverse('customers:client_list'), {'status': 'overdue'})
        self.assertEqual(overdue_resp.status_code, 200)
        self.assertEqual(overdue_resp.context['page_obj'].paginator.count, 1)
        self.assertContains(overdue_resp, self.debtor_a.name)
        for bad_page in ('abc', '999', '0'):
            self.assertEqual(
                self.client.get(reverse('customers:client_list'), {'page': bad_page}).status_code,
                200,
            )

    def test_debtor_detail_consolidates_aggregates_and_stays_under_6_queries(self):
        from django.core.cache import cache

        from apps.loans.services.operations import cancel_bordero, create_proposal

        cache.clear()
        self.addCleanup(cache.clear)
        self.client.login(username='credor_a', password='password123')
        session = self.client.session
        session['current_company_id'] = self.company_a.id
        session.save()
        today = timezone.localdate()

        # Cria cenário rico: borderô atrasado, borderô quitado, borderô cancelado e pedido pendente
        overdue_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today - timedelta(days=40),
            first_payment_date=today - timedelta(days=5),
        )
        paid_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today - timedelta(days=20),
            first_payment_date=today - timedelta(days=2),
        )
        PromissoryPaymentService.settle(
            payment=paid_loan.payments.first(),
            received_amount=Decimal('500.00'),
            paid_date=today - timedelta(days=2),
            user=self.user_a,
        )
        cancelled_loan = emit_bordero_directly(
            company=self.company_a,
            debtor=self.debtor_a,
            user=self.user_a,
            amount_borrowed=Decimal('300.00'),
            interest_rate=Decimal('0.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        cancel_bordero(cancelled_loan, user=self.user_a, reason='Desistência')
        create_proposal(
            company=self.company_a,
            debtor=self.debtor_a,
            amount_borrowed=Decimal('700.00'),
            interest_rate=Decimal('5.00'),
            num_installments=1,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )

        # Aquece cache dos badges da sidebar e mede a ficha do cliente
        detail_url = reverse('customers:client_detail', args=(self.debtor_a.pk,))
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(
            len(ctx), 6, msg=f'client_detail executou {len(ctx)} queries (limite 6)'
        )
        writes = [
            q['sql']
            for q in ctx.captured_queries
            if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
        ]
        self.assertEqual(writes, [])

        summary = resp.context['summary']
        self.assertEqual(summary['formal_loans_count'], 2)
        self.assertEqual(summary['total_borrowed'], Decimal('1500.00'))
        self.assertEqual(summary['total_contracted'], Decimal('1600.00'))
        self.assertEqual(summary['total_paid'], Decimal('500.00'))
        self.assertEqual(summary['open_balance'], Decimal('1100.00'))
        self.assertEqual(summary['paid_count'], 1)
        self.assertEqual(summary['overdue_count'], 1)
        self.assertEqual(len(resp.context['loans']), 4)

        # Com política de bonificação ativa + atraso, reaproveita has_overdue (<= 6 queries!)
        policy = CompanyBonusPolicy.get_or_create_for_company(self.company_a)
        policy.is_enabled = True
        policy.save()
        with CaptureQueriesContext(connection) as bonus_ctx:
            resp_bonus = self.client.get(detail_url)
        self.assertEqual(resp_bonus.status_code, 200)
        self.assertLessEqual(len(bonus_ctx), 6)
        self.assertFalse(resp_bonus.context['bonus_sample'].eligible)
        self.assertIn('atraso', resp_bonus.context['bonus_sample'].reason)
        # Garante que o overdue_loan continua consistente
        self.assertEqual(overdue_loan.status, Loan.STATUS_OVERDUE)

    def test_quick_debtor_create_validates_cpf_multitenant_and_returns_json(self):
        self.client.login(username='credor_a', password='password123')
        url = reverse('customers:client_quick_create')

        # GET rejeitado (405)
        self.assertEqual(self.client.get(url).status_code, 405)

        # CPF duplicado na mesma carteira retorna 400 JSON
        dup_resp = self.client.post(
            url,
            {'name': 'Duplicado Rápido', 'document': '529.982.247-25', 'whatsapp': ''},
        )
        self.assertEqual(dup_resp.status_code, 400)
        dup_data = dup_resp.json()
        self.assertFalse(dup_data['ok'])
        self.assertIn('document', dup_data['errors'])

        # Cadastro válido retorna 201 com payload completo e TrustScoreEvent inicial
        ok_resp = self.client.post(
            url,
            {
                'name': 'Novo Cliente Inline',
                'document': '11.222.333/0001-81',
                'whatsapp': '11988887777',
                'email': 'inline@example.com',
            },
        )
        self.assertEqual(ok_resp.status_code, 201)
        data = ok_resp.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['debtor']['name'], 'Novo Cliente Inline')
        self.assertEqual(data['debtor']['document'], '11.222.333/0001-81')
        self.assertEqual(data['debtor']['raw_document'], '11222333000181')
        self.assertEqual(data['debtor']['trust_score'], 500)
        created = Debtor.objects.get(pk=data['debtor']['id'], company=self.company_a)
        self.assertEqual(created.whatsapp, '(11) 98888-7777')
        self.assertTrue(
            TrustScoreEvent.objects.filter(
                debtor=created, event_type=TrustScoreEvent.EVENT_INITIAL
            ).exists()
        )


class TrustRatingEngineTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='agiota', password='password123')
        self.company = Company.objects.create(name='Tubarão Crédito')
        CompanyMembership.objects.create(user=self.user, company=self.company, role='owner')
        self.debtor = Debtor.objects.create(
            company=self.company,
            name='Pagador Teste',
            trust_score=500,
        )

    def test_score_tiers_and_clamping(self):
        self.assertEqual(Debtor.tier_for_score(150), Debtor.TIER_HIGH_RISK)
        self.assertEqual(Debtor.tier_for_score(350), Debtor.TIER_ATTENTION)
        self.assertEqual(Debtor.tier_for_score(550), Debtor.TIER_RELIABLE)
        self.assertEqual(Debtor.tier_for_score(750), Debtor.TIER_GOOD_PAYER)
        self.assertEqual(Debtor.tier_for_score(900), Debtor.TIER_VIP)

        TrustScoreService.apply_delta(
            self.debtor,
            event_type=TrustScoreEvent.EVENT_MANUAL,
            points_delta=999,
            reason='Topo',
        )
        self.debtor.refresh_from_db()
        self.assertEqual(self.debtor.trust_score, 1000)
        self.assertEqual(self.debtor.trust_tier, Debtor.TIER_VIP)

    def test_early_on_time_clean_bordero_bonus_and_reversal(self):
        today = date.today()
        loan = emit_bordero_directly(
            company=self.company,
            debtor=self.debtor,
            user=self.user,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
        )
        np1, np2 = list(loan.payments.order_by('installment_number'))

        # NP1 paga antecipadamente -> +30 pts (500 -> 530)
        res1 = PromissoryPaymentService.settle(
            payment=np1,
            received_amount=np1.amount,
            paid_date=np1.due_date - timedelta(days=5),
            user=self.user,
        )
        self.assertEqual(res1.total_trust_delta, 30)
        self.debtor.refresh_from_db()
        self.assertEqual(self.debtor.trust_score, 530)

        # NP2 paga exatamente no vencimento -> +20 pts + 50 bônus borderô limpo (530 -> 600)
        res2 = PromissoryPaymentService.settle(
            payment=np2,
            received_amount=np2.amount,
            paid_date=np2.due_date,
            user=self.user,
        )
        self.assertTrue(res2.loan_fully_paid)
        self.assertEqual(res2.total_trust_delta, 70)
        self.debtor.refresh_from_db()
        self.assertEqual(self.debtor.trust_score, 600)

        # Estorna NP2 -> reverte os +20 e o bônus +50 (600 -> 530)
        PromissoryPaymentService.reverse(payment=np2, user=self.user)
        self.debtor.refresh_from_db()
        self.assertEqual(self.debtor.trust_score, 530)

    def test_overdue_idempotent_penalties_without_double_punishment(self):
        past = date.today() - timedelta(days=40)
        loan = emit_bordero_directly(
            company=self.company,
            debtor=self.debtor,
            user=self.user,
            amount_borrowed=Decimal('500.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=past,
            first_payment_date=date.today() - timedelta(days=10),
        )
        np1 = loan.payments.first()

        # 10 dias de atraso -> aplica marco de 5d (-20)
        sync1 = sync_overdue_for_company(self.company)
        self.assertEqual(sync1['applied_penalties'], 1)
        self.debtor.refresh_from_db()
        self.assertEqual(self.debtor.trust_score, 480)

        # Rodar novamente no mesmo dia NÃO duplica penalidade
        sync2 = sync_overdue_for_company(self.company)
        self.assertEqual(sync2['applied_penalties'], 0)
        self.debtor.refresh_from_db()
        self.assertEqual(self.debtor.trust_score, 480)

        # Ao quitar com 10 dias de atraso (penalidade alvo -40), aplica só -20 restante!
        PromissoryPaymentService.settle(
            payment=np1,
            received_amount=np1.amount,
            paid_date=date.today(),
            user=self.user,
        )
        self.debtor.refresh_from_db()
        self.assertEqual(self.debtor.trust_score, 460)

    def test_manual_adjustment_requires_reason_and_bounds(self):
        with self.assertRaises(ValidationError):
            TrustScoreService.adjust_manually(self.debtor, delta=30, reason='', user=self.user)
        with self.assertRaises(ValidationError):
            TrustScoreService.adjust_manually(self.debtor, delta=250, reason='Alto', user=self.user)

        ev = TrustScoreService.adjust_manually(
            self.debtor, delta=45, reason='Bom histórico externo', user=self.user
        )
        self.assertEqual(ev.score_after, 545)

    def test_apply_overdue_penalties_batches_milestones_and_uses_o1_queries_on_repeat(self):
        today = timezone.localdate()
        debtor_2 = Debtor.objects.create(
            company=self.company,
            name='Segundo Devedor',
            trust_score=600,
        )
        # 2 borderôs x 2 parcelas vencidas há >35d = 4 promissórias x 3 marcos = 12 penalidades
        for target_debtor in (self.debtor, debtor_2):
            emit_bordero_directly(
                company=self.company,
                debtor=target_debtor,
                user=self.user,
                amount_borrowed=Decimal('600.00'),
                interest_rate=Decimal('10.00'),
                interest_type=Loan.INTEREST_FIXED_PERCENT,
                installment_frequency=Loan.FREQ_WEEKLY,
                num_installments=2,
                loan_date=today - timedelta(days=60),
                first_payment_date=today - timedelta(days=45),
            )

        applied = TrustScoreService.apply_overdue_penalties_for_company(
            self.company, reference_date=today
        )
        self.assertEqual(applied, 12)
        self.debtor.refresh_from_db()
        debtor_2.refresh_from_db()
        # Cada parcela >30d perde -20 -25 -35 = -80; 2 parcelas = -160
        self.assertEqual(self.debtor.trust_score, 340)
        self.assertEqual(self.debtor.trust_tier, Debtor.TIER_ATTENTION)
        self.assertEqual(debtor_2.trust_score, 440)

        # Segunda execução deve ser O(1): apenas 2 SELECTs e 0 writes para 12 marcos!
        with CaptureQueriesContext(connection) as ctx:
            applied_again = TrustScoreService.apply_overdue_penalties_for_company(
                self.company, reference_date=today
            )
        self.assertEqual(applied_again, 0)
        self.assertLessEqual(len(ctx), 2)
        writes = [
            q['sql']
            for q in ctx.captured_queries
            if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
        ]
        self.assertEqual(writes, [])


class BonusPolicyAndIntegrationTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='credor', password='password123')
        self.company = Company.objects.create(name='Bônus Fomento')
        CompanyMembership.objects.create(user=self.user, company=self.company, role='owner')

        self.vip_debtor = Debtor.objects.create(
            company=self.company,
            name='Cliente VIP',
            trust_score=900,
        )
        self.good_debtor = Debtor.objects.create(
            company=self.company,
            name='Bom Pagador',
            trust_score=740,
        )
        self.regular_debtor = Debtor.objects.create(
            company=self.company,
            name='Regular',
            trust_score=520,
        )
        self.client = Client()
        self.client.login(username='credor', password='password123')

    def test_bonus_policy_disabled_by_default_and_modes_and_floor(self):
        # Desativada por padrão -> sem desconto
        eval_off = BonusPolicyService.evaluate_for_debtor(
            self.company, self.vip_debtor, Decimal('10.00')
        )
        self.assertFalse(eval_off.eligible)
        self.assertEqual(eval_off.effective_rate, Decimal('10.00'))

        # Habilita política (padrão percentage_points: Bom Pagador -1.00, VIP -2.00, piso 1.00)
        policy = CompanyBonusPolicy.get_or_create_for_company(self.company)
        policy.is_enabled = True
        policy.save()

        eval_vip = BonusPolicyService.evaluate_for_debtor(
            self.company, self.vip_debtor, Decimal('10.00')
        )
        self.assertTrue(eval_vip.eligible)
        self.assertEqual(eval_vip.discount_rate, Decimal('2.00'))
        self.assertEqual(eval_vip.effective_rate, Decimal('8.00'))

        eval_good = BonusPolicyService.evaluate_for_debtor(
            self.company, self.good_debtor, Decimal('10.00')
        )
        self.assertTrue(eval_good.eligible)
        self.assertEqual(eval_good.discount_rate, Decimal('1.00'))
        self.assertEqual(eval_good.effective_rate, Decimal('9.00'))

        eval_regular = BonusPolicyService.evaluate_for_debtor(
            self.company, self.regular_debtor, Decimal('10.00')
        )
        self.assertFalse(eval_regular.eligible)

        # Respeita piso mínimo de 1.00%
        eval_floor = BonusPolicyService.evaluate_for_debtor(
            self.company, self.vip_debtor, Decimal('2.00')
        )
        self.assertEqual(eval_floor.effective_rate, Decimal('1.00'))
        self.assertEqual(eval_floor.discount_rate, Decimal('1.00'))

        # Modo percentual relativo (2.00% sobre 10.00% = 0.20)
        policy.discount_mode = CompanyBonusPolicy.MODE_RELATIVE_PERCENT
        policy.save()
        eval_rel = BonusPolicyService.evaluate_for_debtor(
            self.company, self.vip_debtor, Decimal('10.00')
        )
        self.assertEqual(eval_rel.discount_rate, Decimal('0.20'))
        self.assertEqual(eval_rel.effective_rate, Decimal('9.80'))

    def test_overdue_suspends_bonus_and_emitted_bordero_keeps_snapshot(self):
        policy = CompanyBonusPolicy.get_or_create_for_company(self.company)
        policy.is_enabled = True
        policy.save()

        today = date.today()
        # Emite borderô via view com bônus VIP aplicado (10% -> 8%)
        resp = self.client.post(
            reverse('loan-create'),
            {
                'debtor': self.vip_debtor.pk,
                'amount_borrowed': '1000.00',
                'loan_date': today.isoformat(),
                'first_payment_date': (today + timedelta(days=30)).isoformat(),
                'interest_type': Loan.INTEREST_FIXED_PERCENT,
                'interest_rate': '10.00',
                'installment_frequency': Loan.FREQ_MONTHLY,
                'num_installments': '1',
                'late_fee_percent': '2.00',
                'daily_interest_percent': '0.033',
                'purpose': 'Teste bônus',
                'notes': '',
            },
        )
        self.assertEqual(resp.status_code, 302)
        bordero = Loan.objects.get(company=self.company, debtor=self.vip_debtor)
        self.assertEqual(bordero.bonus_discount_rate, Decimal('2.00'))
        self.assertEqual(bordero.effective_interest_rate, Decimal('8.00'))
        self.assertEqual(bordero.final_amount, Decimal('1080.00'))

        # Se desligar política depois, borderô emitido preserva snapshot intacto
        policy.is_enabled = False
        policy.save()
        bordero.refresh_from_db()
        self.assertEqual(bordero.bonus_discount_rate, Decimal('2.00'))
        self.assertEqual(bordero.effective_interest_rate, Decimal('8.00'))

        # Se religar e cliente atrasar a promissória, bônus fica suspenso
        policy.is_enabled = True
        policy.save()
        np1 = bordero.payments.first()
        np1.due_date = today - timedelta(days=3)
        np1.status = 'overdue'
        np1.save(update_fields=['due_date', 'status'])

        eval_blocked = BonusPolicyService.evaluate_for_debtor(
            self.company, self.vip_debtor, Decimal('10.00')
        )
        self.assertFalse(eval_blocked.eligible)
        self.assertIn('atraso', eval_blocked.reason)

    def test_bonus_policy_settings_view_renders_and_saves(self):
        url = reverse('customers:bonus_policy')
        get_resp = self.client.get(url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'Bom Pagador')

        policy = CompanyBonusPolicy.get_or_create_for_company(self.company)
        rules = list(policy.tier_rules.all())
        post_data = {
            'is_enabled': 'on',
            'discount_mode': CompanyBonusPolicy.MODE_PERCENTAGE_POINTS,
            'min_interest_rate_floor': '1.50',
            'require_zero_overdue': 'on',
            'rules-TOTAL_FORMS': str(len(rules) + 1),
            'rules-INITIAL_FORMS': str(len(rules)),
            'rules-MIN_NUM_FORMS': '0',
            'rules-MAX_NUM_FORMS': '1000',
        }
        for i, rule in enumerate(rules):
            post_data[f'rules-{i}-id'] = str(rule.id)
            post_data[f'rules-{i}-policy'] = str(policy.id)
            post_data[f'rules-{i}-label'] = rule.label
            post_data[f'rules-{i}-min_score'] = str(rule.min_score)
            post_data[f'rules-{i}-discount_value'] = str(rule.discount_value)
            post_data[f'rules-{i}-is_active'] = 'on'

        post_resp = self.client.post(url, post_data)
        self.assertRedirects(post_resp, url)
        policy.refresh_from_db()
        self.assertTrue(policy.is_enabled)
        self.assertEqual(policy.min_interest_rate_floor, Decimal('1.50'))


class DebtorKYCDocumentTests(TestCase):
    """Testa upload, validação binária, isolamento anti-IDOR e exclusão de documentos KYC."""

    VALID_PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64
    VALID_PDF = b'%PDF-1.4\n%fake-pdf-body\n%%EOF\n'

    def setUp(self):
        self.temp_media = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_media.cleanup)
        self.override_media = override_settings(MEDIA_ROOT=self.temp_media.name)
        self.override_media.enable()
        self.addCleanup(self.override_media.disable)

        self.user_a = User.objects.create_user(username='kyc_a', password='password123')
        self.user_b = User.objects.create_user(username='kyc_b', password='password123')
        self.company_a = Company.objects.create(name='Carteira KYC A')
        self.company_b = Company.objects.create(name='Carteira KYC B')
        CompanyMembership.objects.create(
            user=self.user_a, company=self.company_a, role='owner'
        )
        CompanyMembership.objects.create(
            user=self.user_b, company=self.company_b, role='owner'
        )
        self.debtor_a1 = Debtor.objects.create(
            company=self.company_a,
            name='Sacado KYC Um',
            document='52998224725',
        )
        self.debtor_a2 = Debtor.objects.create(
            company=self.company_a,
            name='Sacado KYC Dois',
        )
        self.debtor_b = Debtor.objects.create(
            company=self.company_b,
            name='Sacado Empresa B',
        )

    def test_upload_valid_documents_auto_title_and_rejects_spoofed_or_oversized_files(self):
        self.client.login(username='kyc_a', password='password123')
        upload_url = reverse('customers:client_document_upload', args=(self.debtor_a1.pk,))

        # 1) Upload PNG válido sem título -> auto-preenche título pelo tipo
        png_file = SimpleUploadedFile('cnh.png', self.VALID_PNG, content_type='image/png')
        resp = self.client.post(
            upload_url,
            {
                'doc_type': DebtorDocument.TYPE_ID,
                'title': '',
                'file': png_file,
                'notes': 'CNH frente e verso conferida',
            },
        )
        self.assertEqual(resp.status_code, 302)
        doc_png = DebtorDocument.objects.get(company=self.company_a, debtor=self.debtor_a1)
        self.assertEqual(doc_png.title, 'RG / CNH / Documento com foto')
        self.assertEqual(doc_png.uploaded_by, self.user_a)
        self.assertEqual(doc_png.file_size, len(self.VALID_PNG))
        self.assertTrue(doc_png.file.name.startswith(f'kyc/company_{self.company_a.pk}/'))

        # 2) Upload PDF válido com título customizado
        pdf_file = SimpleUploadedFile(
            'contrato.pdf', self.VALID_PDF, content_type='application/pdf'
        )
        resp_pdf = self.client.post(
            upload_url,
            {
                'doc_type': DebtorDocument.TYPE_SIGNED_CONTRACT,
                'title': 'Borderô assinado em cartório',
                'file': pdf_file,
            },
        )
        self.assertEqual(resp_pdf.status_code, 302)
        self.assertEqual(DebtorDocument.objects.filter(debtor=self.debtor_a1).count(), 2)

        # 3) Arquivo falso (.png com conteúdo texto) deve ser rejeitado
        fake_png = SimpleUploadedFile('evil.png', b'not-really-a-png', content_type='image/png')
        self.client.post(
            upload_url,
            {'doc_type': DebtorDocument.TYPE_SELFIE, 'title': 'Falso', 'file': fake_png},
        )
        # 4) Extensão não permitida (.txt) deve ser rejeitada
        txt_file = SimpleUploadedFile('note.txt', b'hello', content_type='text/plain')
        self.client.post(
            upload_url,
            {'doc_type': DebtorDocument.TYPE_OTHER, 'title': 'Txt', 'file': txt_file},
        )
        # 5) Arquivo vazio deve ser rejeitado
        empty_pdf = SimpleUploadedFile('empty.pdf', b'', content_type='application/pdf')
        self.client.post(
            upload_url,
            {'doc_type': DebtorDocument.TYPE_OTHER, 'title': 'Vazio', 'file': empty_pdf},
        )
        # 6) Arquivo acima de 5 MB deve ser rejeitado e redirecionar com ?kyc_open=1
        oversized_pdf = SimpleUploadedFile(
            'big.pdf',
            self.VALID_PDF + b'0' * (5 * 1024 * 1024 + 16),
            content_type='application/pdf',
        )
        big_resp = self.client.post(
            upload_url,
            {'doc_type': DebtorDocument.TYPE_OTHER, 'title': 'Grande', 'file': oversized_pdf},
        )
        self.assertEqual(big_resp.status_code, 302)
        self.assertIn('kyc_open=1', big_resp['Location'])
        self.assertEqual(DebtorDocument.objects.filter(debtor=self.debtor_a1).count(), 2)

        # Ficha do cliente renderiza os documentos enviados
        detail = self.client.get(reverse('customers:client_detail', args=(self.debtor_a1.pk,)))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Borderô assinado em cartório')
        self.assertContains(detail, 'RG / CNH / Documento com foto')

    def test_download_and_delete_enforce_auth_anti_idor_and_file_cleanup(self):
        self.client.login(username='kyc_a', password='password123')
        pdf_file = SimpleUploadedFile('rg.pdf', self.VALID_PDF, content_type='application/pdf')
        self.client.post(
            reverse('customers:client_document_upload', args=(self.debtor_a1.pk,)),
            {'doc_type': DebtorDocument.TYPE_ID, 'title': 'RG Digital', 'file': pdf_file},
        )
        doc = DebtorDocument.objects.get(debtor=self.debtor_a1)
        stored_path = doc.file.path
        self.assertTrue(os.path.exists(stored_path))

        dl_url = reverse('customers:client_document_download', args=(self.debtor_a1.pk, doc.pk))
        del_url = reverse('customers:client_document_delete', args=(self.debtor_a1.pk, doc.pk))

        # 1) Anônimo não acessa arquivo privado (redireciona para login)
        anon_client = Client()
        anon_resp = anon_client.get(dl_url)
        self.assertEqual(anon_resp.status_code, 302)
        self.assertIn('/auth/login', anon_resp['Location'])

        # 2) Usuário de outra empresa (Company B) recebe 404 (anti-IDOR cross-tenant)
        client_b = Client()
        client_b.login(username='kyc_b', password='password123')
        self.assertEqual(client_b.get(dl_url).status_code, 404)
        self.assertEqual(client_b.post(del_url).status_code, 404)

        # 3) Mesmo tenant mas debtor_id trocado na URL também recebe 404 (anti-IDOR intratenant)
        wrong_debtor_url = reverse(
            'customers:client_document_download', args=(self.debtor_a2.pk, doc.pk)
        )
        self.assertEqual(self.client.get(wrong_debtor_url).status_code, 404)

        # 4) Membro autorizado da empresa A baixa com headers seguros
        ok_resp = self.client.get(dl_url)
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(ok_resp['Content-Type'], 'application/pdf')
        self.assertEqual(ok_resp['X-Content-Type-Options'], 'nosniff')
        self.assertIn('no-store', ok_resp['Cache-Control'])
        self.assertEqual(ok_resp['Referrer-Policy'], 'no-referrer')
        body = b''.join(ok_resp.streaming_content)
        self.assertEqual(body, self.VALID_PDF)
        ok_resp.close()

        # 5) ?download=1 força attachment
        att_resp = self.client.get(f'{dl_url}?download=1')
        self.assertEqual(att_resp.status_code, 200)
        self.assertIn('attachment;', att_resp['Content-Disposition'])
        att_resp.close()

        # 6) Exclusão remove registro e arquivo físico pós-commit
        with self.captureOnCommitCallbacks(execute=True):
            del_resp = self.client.post(del_url)
        self.assertEqual(del_resp.status_code, 302)
        self.assertFalse(DebtorDocument.objects.filter(pk=doc.pk).exists())
        self.assertFalse(os.path.exists(stored_path))

        # 7) Excluir o cliente (cascata via debtor_delete) também remove o arquivo físico KYC
        pdf_file2 = SimpleUploadedFile(
            'rg_cascade.pdf', self.VALID_PDF, content_type='application/pdf'
        )
        self.client.post(
            reverse('customers:client_document_upload', args=(self.debtor_a2.pk,)),
            {'doc_type': DebtorDocument.TYPE_ID, 'title': 'RG Cascata', 'file': pdf_file2},
        )
        doc2 = DebtorDocument.objects.get(debtor=self.debtor_a2)
        cascade_path = doc2.file.path
        self.assertTrue(os.path.exists(cascade_path))
        with self.captureOnCommitCallbacks(execute=True):
            debtor_del_resp = self.client.post(
                reverse('customers:client_delete', args=(self.debtor_a2.pk,))
            )
        self.assertEqual(debtor_del_resp.status_code, 302)
        self.assertFalse(DebtorDocument.objects.filter(pk=doc2.pk).exists())
        self.assertFalse(os.path.exists(cascade_path))
