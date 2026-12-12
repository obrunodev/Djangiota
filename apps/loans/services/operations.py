from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.loans.models import Loan, LoanPayment
from apps.users.cache import invalidate_company_caches
from apps.users.models import Company

from .calculator import (
    BorderoCalculatorService,
    format_promissory_code,
    generate_bordero_code,
)


def _validate_debtor_for_credit(company, debtor) -> None:
    if debtor.company_id != company.id:
        raise ValidationError('O cliente selecionado não pertence à empresa ativa.')
    if debtor.is_blocked:
        raise ValidationError(
            f'O cliente "{debtor.name}" está bloqueado para novos pedidos e borderôs.'
        )


def _create_promissories_for_loan(loan: Loan, schedule) -> list[LoanPayment]:
    total = len(schedule)
    today = timezone.localdate()
    payments = []
    for item in schedule:
        status = (
            LoanPayment.STATUS_OVERDUE
            if item.due_date < today
            else LoanPayment.STATUS_PENDING
        )
        payments.append(
            LoanPayment(
                loan=loan,
                promissory_code=format_promissory_code(loan.code, item.number, total),
                installment_number=item.number,
                amount=item.amount,
                due_date=item.due_date,
                status=status,
            )
        )
    return LoanPayment.objects.bulk_create(payments)


@transaction.atomic
def create_proposal(
    *,
    company,
    debtor,
    amount_borrowed: Decimal,
    interest_rate: Decimal,
    num_installments: int,
    loan_date: date,
    first_payment_date: date,
    interest_type: str = Loan.INTEREST_SIMPLE_MONTHLY,
    installment_frequency: str = Loan.FREQ_MONTHLY,
    late_fee_percent: Decimal = Decimal('2.00'),
    daily_interest_percent: Decimal = Decimal('0.033'),
    bonus_discount_rate: Decimal = Decimal('0.00'),
    bonus_rule_label: str = '',
    purpose: str = '',
    notes: str = '',
) -> Loan:
    """Registra um pedido de empréstimo pendente de análise (sem gerar promissórias ainda)."""
    _validate_debtor_for_credit(company, debtor)

    loan = Loan(
        company=company,
        debtor=debtor,
        amount_borrowed=amount_borrowed,
        interest_rate=interest_rate,
        bonus_discount_rate=bonus_discount_rate,
        bonus_rule_label=bonus_rule_label,
        interest_type=interest_type,
        installment_frequency=installment_frequency,
        num_installments=num_installments,
        loan_date=loan_date,
        first_payment_date=first_payment_date,
        late_fee_percent=late_fee_percent,
        daily_interest_percent=daily_interest_percent,
        status=Loan.STATUS_PENDING_APPROVAL,
        purpose=purpose,
        notes=notes,
    )
    loan.save()
    invalidate_company_caches(company.id)
    return loan


@transaction.atomic
def emit_bordero_directly(
    *,
    company,
    debtor,
    user,
    amount_borrowed: Decimal,
    interest_rate: Decimal,
    num_installments: int,
    loan_date: date,
    first_payment_date: date,
    interest_type: str = Loan.INTEREST_SIMPLE_MONTHLY,
    installment_frequency: str = Loan.FREQ_MONTHLY,
    late_fee_percent: Decimal = Decimal('2.00'),
    daily_interest_percent: Decimal = Decimal('0.033'),
    bonus_discount_rate: Decimal = Decimal('0.00'),
    bonus_rule_label: str = '',
    purpose: str = '',
    notes: str = '',
) -> Loan:
    """Emite diretamente um Borderô formalizado e todas as suas Notas Promissórias."""
    _validate_debtor_for_credit(company, debtor)

    code = generate_bordero_code(company, reference_date=loan_date)
    loan = Loan(
        company=company,
        debtor=debtor,
        code=code,
        amount_borrowed=amount_borrowed,
        interest_rate=interest_rate,
        bonus_discount_rate=bonus_discount_rate,
        bonus_rule_label=bonus_rule_label,
        interest_type=interest_type,
        installment_frequency=installment_frequency,
        num_installments=num_installments,
        loan_date=loan_date,
        first_payment_date=first_payment_date,
        late_fee_percent=late_fee_percent,
        daily_interest_percent=daily_interest_percent,
        status=Loan.STATUS_ACTIVE,
        purpose=purpose,
        notes=notes,
        reviewed_by=user,
        reviewed_at=timezone.now(),
    )
    calc = loan.calculate_interest_and_installments()
    loan.save()
    _create_promissories_for_loan(loan, calc.schedule)

    if any(item.due_date < timezone.localdate() for item in calc.schedule):
        loan.status = Loan.STATUS_OVERDUE
        loan.save(update_fields=['status', 'updated_at'])

    invalidate_company_caches(company.id)
    return loan


@transaction.atomic
def approve_proposal(loan: Loan, *, user, overrides: dict | None = None) -> Loan:
    """Aprova um pedido pendente, atribuindo código BRD e gerando todas as Notas Promissórias."""
    # Ordem estrita de lock: Company -> Loan (FOR NO KEY UPDATE evita conflito com FK FOR KEY SHARE)
    Company.objects.select_for_update(no_key=True).filter(pk=loan.company_id).values_list(
        'pk', flat=True
    ).first()
    locked_loan = (
        Loan.objects.select_for_update(no_key=True, of=('self',))
        .select_related('company', 'debtor')
        .get(pk=loan.pk)
    )
    if locked_loan.status != Loan.STATUS_PENDING_APPROVAL:
        raise ValidationError('Apenas pedidos pendentes podem ser aprovados.')
    _validate_debtor_for_credit(locked_loan.company, locked_loan.debtor)

    if overrides:
        allowed_fields = {
            'amount_borrowed',
            'interest_rate',
            'bonus_discount_rate',
            'bonus_rule_label',
            'interest_type',
            'installment_frequency',
            'num_installments',
            'loan_date',
            'first_payment_date',
            'late_fee_percent',
            'daily_interest_percent',
            'purpose',
            'notes',
        }
        for field, value in overrides.items():
            if field in allowed_fields and value is not None:
                setattr(locked_loan, field, value)

    if not locked_loan.code:
        locked_loan.code = generate_bordero_code(
            locked_loan.company, reference_date=locked_loan.loan_date
        )

    locked_loan.status = Loan.STATUS_ACTIVE
    locked_loan.reviewed_by = user
    locked_loan.reviewed_at = timezone.now()
    locked_loan.rejection_reason = ''

    calc = locked_loan.calculate_interest_and_installments()
    locked_loan.save()

    locked_loan.payments.all().delete()
    _create_promissories_for_loan(locked_loan, calc.schedule)

    if any(item.due_date < timezone.localdate() for item in calc.schedule):
        locked_loan.status = Loan.STATUS_OVERDUE
        locked_loan.save(update_fields=['status', 'updated_at'])

    invalidate_company_caches(locked_loan.company_id)
    return locked_loan


@transaction.atomic
def reject_proposal(loan: Loan, *, user, reason: str) -> Loan:
    """Recusa um pedido pendente registrando motivo e auditoria."""
    locked_loan = Loan.objects.select_for_update(no_key=True).get(pk=loan.pk)
    if locked_loan.status != Loan.STATUS_PENDING_APPROVAL:
        raise ValidationError('Apenas pedidos pendentes podem ser recusados.')
    clean_reason = (reason or '').strip()
    if not clean_reason:
        raise ValidationError('Informe o motivo da recusa do pedido.')

    locked_loan.status = Loan.STATUS_REJECTED
    locked_loan.rejection_reason = clean_reason
    locked_loan.reviewed_by = user
    locked_loan.reviewed_at = timezone.now()
    locked_loan.save(
        update_fields=['status', 'rejection_reason', 'reviewed_by', 'reviewed_at', 'updated_at']
    )
    invalidate_company_caches(locked_loan.company_id)
    return locked_loan


@transaction.atomic
def cancel_bordero(loan: Loan, *, user, reason: str) -> Loan:
    """Cancela formalmente um borderô em aberto/atraso e suas promissórias não quitadas."""
    locked_loan = Loan.objects.select_for_update(no_key=True).get(pk=loan.pk)
    if not locked_loan.can_be_cancelled:
        raise ValidationError('Apenas borderôs em aberto ou em atraso podem ser cancelados.')

    clean_reason = (reason or '').strip()
    if not clean_reason:
        raise ValidationError('Informe o motivo do cancelamento do borderô.')

    now = timezone.now()
    locked_loan.payments.filter(
        status__in=[
            LoanPayment.STATUS_PENDING,
            LoanPayment.STATUS_OVERDUE,
            LoanPayment.STATUS_PARTIALLY_PAID,
        ]
    ).update(status=LoanPayment.STATUS_CANCELLED, updated_at=now)

    locked_loan.status = Loan.STATUS_CANCELLED
    locked_loan.cancellation_reason = clean_reason
    locked_loan.cancelled_by = user
    locked_loan.cancelled_at = now
    locked_loan.save(
        update_fields=[
            'status',
            'cancellation_reason',
            'cancelled_by',
            'cancelled_at',
            'updated_at',
        ]
    )
    invalidate_company_caches(locked_loan.company_id)
    return locked_loan


@transaction.atomic
def regenerate_unpaid_promissories(loan: Loan) -> None:
    """Recalcula e regenera as promissórias se o borderô ainda não tiver nenhum pagamento."""
    if loan.status in {
        Loan.STATUS_PENDING_APPROVAL,
        Loan.STATUS_CANCELLED,
        Loan.STATUS_REJECTED,
    }:
        return
    if loan.has_paid_installments:
        raise ValidationError(
            'Não é possível alterar valores ou parcelas de um borderô que já possui pagamentos.'
        )
    if not loan.code:
        loan.code = generate_bordero_code(loan.company, reference_date=loan.loan_date)

    calc = BorderoCalculatorService.calculate(
        amount_borrowed=loan.amount_borrowed,
        base_interest_rate=loan.interest_rate,
        bonus_discount_rate=loan.bonus_discount_rate,
        num_installments=loan.num_installments,
        loan_date=loan.loan_date,
        first_payment_date=loan.first_payment_date,
        interest_type=loan.interest_type,
        installment_frequency=loan.installment_frequency,
    )
    loan.save()
    loan.payments.all().delete()
    _create_promissories_for_loan(loan, calc.schedule)
    invalidate_company_caches(loan.company_id)
