from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.customers.models import CompanyBonusPolicy, Debtor, TrustScoreEvent
from apps.customers.services.bonus_policy import BonusPolicyService
from apps.customers.services.trust_score import TrustScoreService
from apps.loans.models import Loan
from apps.loans.services.operations import create_proposal, emit_bordero_directly
from apps.loans.services.payments import PromissoryPaymentService, sync_overdue_for_company
from apps.users.models import Company, CompanyMembership


class Command(BaseCommand):
    help = (
        'Popula dados realistas de demonstração (clientes em todas as faixas de rating, '
        'pedidos pendentes, borderôs, promissórias e 2 carteiras) para testar o MVP e o Tubarão.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--reset',
            action='store_true',
            help='Limpa e recria todos os registros das carteiras demo.',
        )

    def handle(self, *args, **options):
        User = get_user_model()
        user, _ = User.objects.get_or_create(
            username='admin',
            defaults={
                'email': 'admin@djangiota.local',
                'first_name': 'Bruno',
                'is_staff': True,
                'is_superuser': True,
            },
        )
        user.set_password('admin123')
        user.is_staff = True
        user.is_superuser = True
        user.save()

        main_company, _ = Company.objects.get_or_create(name='Djangiota Demo')
        calm_company, _ = Company.objects.get_or_create(name='Águas Calmas Crédito')
        CompanyMembership.objects.get_or_create(
            user=user, company=main_company, defaults={'role': 'owner'}
        )
        CompanyMembership.objects.get_or_create(
            user=user, company=calm_company, defaults={'role': 'owner'}
        )

        if options['reset'] or not Debtor.objects.filter(company=main_company).exists():
            self._seed_main_company(main_company, user)

        if options['reset'] or not Debtor.objects.filter(company=calm_company).exists():
            self._seed_calm_company(calm_company, user)

        self.stdout.write(
            self.style.SUCCESS(
                'Seed demo pronto! Login: admin / admin123 | '
                'Carteiras: "Djangiota Demo" (com pendências) e "Águas Calmas Crédito" (em dia).'
            )
        )

    def _seed_main_company(self, company: Company, user) -> None:
        Loan.objects.filter(company=company).delete()
        TrustScoreEvent.objects.filter(company=company).delete()
        Debtor.objects.filter(company=company).delete()

        policy = CompanyBonusPolicy.get_or_create_for_company(company)
        policy.is_enabled = True
        policy.discount_mode = CompanyBonusPolicy.MODE_PERCENTAGE_POINTS
        policy.min_interest_rate_floor = Decimal('1.50')
        policy.require_zero_overdue = True
        policy.save()

        today = timezone.localdate()

        # 1) VIP / Tubarão Ouro (870 pts)
        mariana = Debtor.objects.create(
            company=company,
            name='Mariana Costa',
            document='52998224725',
            whatsapp='(11) 98888-1001',
            email='mariana.costa@email.com',
            address='Av. Paulista, 1200 - São Paulo/SP',
            trust_score=770,
            notes='Excelente pagadora, empresária local.',
        )
        TrustScoreEvent.objects.create(
            debtor=mariana,
            company=company,
            event_type=TrustScoreEvent.EVENT_INITIAL,
            points_delta=0,
            score_before=770,
            score_after=770,
            reason='Cadastro inicial com histórico prévio positivo.',
            created_by=user,
        )
        loan_m = emit_bordero_directly(
            company=company,
            debtor=mariana,
            user=user,
            amount_borrowed=Decimal('2000.00'),
            interest_rate=Decimal('10.00'),
            bonus_discount_rate=Decimal('1.00'),
            bonus_rule_label='Bom Pagador',
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today - timedelta(days=70),
            first_payment_date=today - timedelta(days=40),
            purpose='Reposição de estoque',
        )
        m_np1, m_np2 = list(loan_m.payments.order_by('installment_number'))
        PromissoryPaymentService.settle(
            payment=m_np1,
            received_amount=m_np1.amount,
            paid_date=m_np1.due_date - timedelta(days=4),
            user=user,
        )
        PromissoryPaymentService.settle(
            payment=m_np2,
            received_amount=m_np2.amount,
            paid_date=m_np2.due_date,
            user=user,
        )
        mariana.refresh_from_db()
        b_vip = BonusPolicyService.evaluate_for_debtor(company, mariana, Decimal('10.00'))
        create_proposal(
            company=company,
            debtor=mariana,
            amount_borrowed=Decimal('3500.00'),
            interest_rate=Decimal('10.00'),
            bonus_discount_rate=b_vip.discount_rate,
            bonus_rule_label=b_vip.rule_label,
            interest_type=Loan.INTEREST_SIMPLE_MONTHLY,
            num_installments=3,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            purpose='Ampliação de estoque (elegível a bônus VIP)',
        )

        # 2) Bom Pagador (740 pts) com promissória vencendo HOJE
        roberto = Debtor.objects.create(
            company=company,
            name='Roberto Almeida',
            document='11144477735',
            whatsapp='(11) 98888-2002',
            email='roberto.almeida@email.com',
            address='Rua Augusta, 450 - São Paulo/SP',
            trust_score=690,
            notes='Paga sempre via PIX na data combinada.',
        )
        TrustScoreService.adjust_manually(
            roberto, delta=30, reason='Indicação de cliente VIP', user=user
        )
        loan_r = emit_bordero_directly(
            company=company,
            debtor=roberto,
            user=user,
            amount_borrowed=Decimal('1500.00'),
            interest_rate=Decimal('9.00'),
            bonus_discount_rate=Decimal('1.00'),
            bonus_rule_label='Bom Pagador',
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=3,
            loan_date=today - timedelta(days=60),
            first_payment_date=today - timedelta(days=30),
            purpose='Compra de equipamentos',
        )
        r_np1, r_np2, _ = list(loan_r.payments.order_by('installment_number'))
        PromissoryPaymentService.settle(
            payment=r_np1,
            received_amount=r_np1.amount,
            paid_date=r_np1.due_date,
            user=user,
        )
        r_np2.due_date = today
        r_np2.save(update_fields=['due_date'])

        # 3) Confiável (520 pts) — promissória futura em 5 dias
        fernanda = Debtor.objects.create(
            company=company,
            name='Fernanda Lima',
            document='39053344705',
            whatsapp='(21) 97777-3003',
            email='fernanda.lima@email.com',
            address='Rua das Laranjeiras, 88 - Rio de Janeiro/RJ',
            trust_score=520,
            notes='Primeira operação na carteira.',
        )
        emit_bordero_directly(
            company=company,
            debtor=fernanda,
            user=user,
            amount_borrowed=Decimal('900.00'),
            interest_rate=Decimal('8.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=3,
            loan_date=today - timedelta(days=25),
            first_payment_date=today + timedelta(days=5),
            purpose='Reforma comercial',
        )

        # 4) Atenção (445 pts) — atraso leve anterior + promissória vencida há 8 dias
        lucas = Debtor.objects.create(
            company=company,
            name='Lucas Pereira',
            document='71428793860',
            whatsapp='(11) 96666-4004',
            address='Av. Brasil, 900 - Campinas/SP',
            trust_score=480,
            notes='Costuma atrasar poucos dias mas regulariza.',
        )
        loan_l = emit_bordero_directly(
            company=company,
            debtor=lucas,
            user=user,
            amount_borrowed=Decimal('1200.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=3,
            loan_date=today - timedelta(days=68),
            first_payment_date=today - timedelta(days=38),
            purpose='Manutenção de veículo',
        )
        l_np1, l_np2, _ = list(loan_l.payments.order_by('installment_number'))
        PromissoryPaymentService.settle(
            payment=l_np1,
            received_amount=l_np1.amount,
            paid_date=l_np1.due_date + timedelta(days=4),
            user=user,
        )
        l_np2.due_date = today - timedelta(days=8)
        l_np2.save(update_fields=['due_date'])

        # 5) Risco Alto (~220 pts) — atraso grave (>35d) + pedido pendente arriscado
        carlos = Debtor.objects.create(
            company=company,
            name='Carlos Eduardo Souza',
            document='12345678909',
            whatsapp='(11) 95555-5005',
            address='Rua Sete de Setembro, 310 - Santos/SP',
            trust_score=340,
            notes='Histórico recente de atraso prolongado.',
        )
        emit_bordero_directly(
            company=company,
            debtor=carlos,
            user=user,
            amount_borrowed=Decimal('2500.00'),
            interest_rate=Decimal('12.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today - timedelta(days=95),
            first_payment_date=today - timedelta(days=36),
            purpose='Quitação de contas',
        )
        create_proposal(
            company=company,
            debtor=carlos,
            amount_borrowed=Decimal('1000.00'),
            interest_rate=Decimal('12.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            purpose='Novo pedido mesmo com promissórias atrasadas',
        )

        # 6) Bloqueado (~180 pts) com histórico de atraso que motivou bloqueio manual
        ricardo = Debtor.objects.create(
            company=company,
            name='Ricardo Mendes',
            document='11222333000181',
            whatsapp='(11) 94444-6006',
            address='Rua Vergueiro, 2100 - São Paulo/SP',
            trust_score=280,
            notes='Bloqueado manualmente pelo credor até regularização.',
        )
        emit_bordero_directly(
            company=company,
            debtor=ricardo,
            user=user,
            amount_borrowed=Decimal('800.00'),
            interest_rate=Decimal('10.00'),
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=1,
            loan_date=today - timedelta(days=75),
            first_payment_date=today - timedelta(days=45),
            purpose='Capital de giro (inadimplente)',
        )
        ricardo.is_blocked = True
        ricardo.save(update_fields=['is_blocked', 'updated_at'])

        sync_overdue_for_company(company)

    def _seed_calm_company(self, company: Company, user) -> None:
        """Segunda carteira 100% em dia para testar troca de carteira e Tubarão em modo Calm."""
        Loan.objects.filter(company=company).delete()
        TrustScoreEvent.objects.filter(company=company).delete()
        Debtor.objects.filter(company=company).delete()

        policy = CompanyBonusPolicy.get_or_create_for_company(company)
        policy.is_enabled = True
        policy.save()

        today = timezone.localdate()
        ana = Debtor.objects.create(
            company=company,
            name='Ana Beatriz Nogueira',
            document='52998224725',
            whatsapp='(11) 99123-4567',
            address='Alameda Santos, 500 - São Paulo/SP',
            trust_score=820,
            notes='Cliente exemplar da carteira secundária.',
        )
        emit_bordero_directly(
            company=company,
            debtor=ana,
            user=user,
            amount_borrowed=Decimal('1500.00'),
            interest_rate=Decimal('8.00'),
            bonus_discount_rate=Decimal('1.00'),
            bonus_rule_label='Bom Pagador',
            interest_type=Loan.INTEREST_FIXED_PERCENT,
            num_installments=2,
            loan_date=today,
            first_payment_date=today + timedelta(days=30),
            purpose='Investimento em equipamento',
        )
