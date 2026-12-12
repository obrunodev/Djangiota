from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.customers.models import Debtor
from apps.customers.services.credit_limit import CreditLimitService
from apps.customers.services.trust_score import TrustScoreService
from apps.loans.models import Loan, LoanGuarantor, LoanPayment, PaymentTransaction
from apps.users.cache import invalidate_company_caches
from apps.users.models import Company

from .calculator import (
    format_promissory_code,
    generate_bordero_code,
    generate_receipt_code,
)
from .collections import CollectionService

TWO_PLACES = Decimal('0.01')
MAX_MONEY_VALUE = Decimal('99999999.99')
VALID_PAYMENT_METHODS = {code for code, _ in LoanPayment.PAYMENT_METHOD_CHOICES}


@dataclass(frozen=True)
class RenegotiationSummary:
    open_installments_count: int
    overdue_installments_count: int
    open_balance: Decimal
    suggested_charges: Decimal
    total_updated_debt: Decimal
    reference_date: date


@dataclass(frozen=True)
class RenegotiationQuote:
    summary: RenegotiationSummary
    charges_amount: Decimal
    discount_amount: Decimal
    gross_debt: Decimal
    net_debt: Decimal
    entry_amount: Decimal
    financed_principal: Decimal


@dataclass(frozen=True)
class RenegotiationResult:
    original_loan: Loan
    new_loan: Loan
    open_balance: Decimal
    charges_amount: Decimal
    discount_amount: Decimal
    entry_amount: Decimal
    financed_principal: Decimal
    cancelled_promissories_count: int
    entry_transaction: PaymentTransaction | None = None
    trust_event: object | None = None


def _validate_debtor_for_credit(company, debtor) -> None:
    if debtor.company_id != company.id:
        raise ValidationError('O cliente selecionado não pertence à empresa ativa.')
    if debtor.is_blocked:
        raise ValidationError(
            f'O cliente "{debtor.name}" está bloqueado para novos pedidos e borderôs.'
        )


def sync_loan_guarantor(loan: Loan, guarantor_data: dict | None) -> LoanGuarantor | None:
    """Persiste ou remove o registro opcional de Avalista/Garantia vinculado ao Borderô."""
    if guarantor_data is None:
        return None
    fields = ('name', 'document', 'whatsapp', 'address', 'collateral_description')
    cleaned = {key: (guarantor_data.get(key) or '').strip() for key in fields}
    has_any = any(cleaned.values())
    if not has_any:
        LoanGuarantor.objects.filter(loan=loan).delete()
        return None
    guarantor, _ = LoanGuarantor.objects.update_or_create(
        loan=loan,
        defaults=cleaned,
    )
    return guarantor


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
                principal_part=item.principal_part,
                interest_part=item.interest_part,
                remaining_balance=item.remaining_balance,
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
    allow_credit_limit_override: bool = False,
    guarantor_data: dict | None = None,
) -> Loan:
    """Registra um pedido de empréstimo pendente de análise (sem gerar promissórias ainda)."""
    locked_debtor = Debtor.objects.select_for_update(no_key=True).get(pk=debtor.pk)
    _validate_debtor_for_credit(company, locked_debtor)
    CreditLimitService.validate_credit_limit(
        company,
        locked_debtor,
        amount_borrowed,
        allow_override=allow_credit_limit_override,
    )

    loan = Loan(
        company=company,
        debtor=locked_debtor,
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
    sync_loan_guarantor(loan, guarantor_data)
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
    allow_credit_limit_override: bool = False,
    guarantor_data: dict | None = None,
) -> Loan:
    """Emite diretamente um Borderô formalizado e todas as suas Notas Promissórias."""
    # Ordem canônica de lock: Company -> Debtor (antes de gerar código sequencial)
    Company.objects.select_for_update(no_key=True).filter(pk=company.pk).values_list(
        'pk', flat=True
    ).first()
    locked_debtor = Debtor.objects.select_for_update(no_key=True).get(pk=debtor.pk)
    _validate_debtor_for_credit(company, locked_debtor)
    CreditLimitService.validate_credit_limit(
        company,
        locked_debtor,
        amount_borrowed,
        allow_override=allow_credit_limit_override,
    )

    code = generate_bordero_code(company, reference_date=loan_date)
    loan = Loan(
        company=company,
        debtor=locked_debtor,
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
    loan.save(skip_recalculate=True)
    sync_loan_guarantor(loan, guarantor_data)
    _create_promissories_for_loan(loan, calc.schedule)

    if any(item.due_date < timezone.localdate() for item in calc.schedule):
        loan.status = Loan.STATUS_OVERDUE
        loan.save(update_fields=['status', 'updated_at'])

    invalidate_company_caches(company.id)
    return loan


@transaction.atomic
def approve_proposal(
    loan: Loan,
    *,
    user,
    overrides: dict | None = None,
    allow_credit_limit_override: bool = False,
    guarantor_data: dict | None = None,
) -> Loan:
    """Aprova um pedido pendente, atribuindo código BRD e gerando todas as Notas Promissórias."""
    # Ordem estrita de lock: Company -> Loan -> Debtor
    Company.objects.select_for_update(no_key=True).filter(pk=loan.company_id).values_list(
        'pk', flat=True
    ).first()
    locked_loan = (
        Loan.objects.select_for_update(no_key=True, of=('self',))
        .select_related('company', 'debtor')
        .get(pk=loan.pk)
    )
    locked_debtor = Debtor.objects.select_for_update(no_key=True).get(pk=locked_loan.debtor_id)
    locked_loan.debtor = locked_debtor
    if locked_loan.status != Loan.STATUS_PENDING_APPROVAL:
        raise ValidationError('Apenas pedidos pendentes podem ser aprovados.')
    _validate_debtor_for_credit(locked_loan.company, locked_debtor)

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

    CreditLimitService.validate_credit_limit(
        locked_loan.company,
        locked_debtor,
        locked_loan.amount_borrowed,
        allow_override=allow_credit_limit_override,
    )

    if not locked_loan.code:
        locked_loan.code = generate_bordero_code(
            locked_loan.company, reference_date=locked_loan.loan_date
        )

    locked_loan.status = Loan.STATUS_ACTIVE
    locked_loan.reviewed_by = user
    locked_loan.reviewed_at = timezone.now()
    locked_loan.rejection_reason = ''

    calc = locked_loan.calculate_interest_and_installments()
    locked_loan.save(skip_recalculate=True)
    sync_loan_guarantor(locked_loan, guarantor_data)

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
    open_payment_ids = list(
        locked_loan.payments.filter(
            status__in=[
                LoanPayment.STATUS_PENDING,
                LoanPayment.STATUS_OVERDUE,
                LoanPayment.STATUS_PARTIALLY_PAID,
            ]
        ).values_list('pk', flat=True)
    )
    if open_payment_ids:
        LoanPayment.objects.filter(pk__in=open_payment_ids).update(
            status=LoanPayment.STATUS_CANCELLED,
            updated_at=now,
        )
        CollectionService.close_open_promises_for_payments(
            open_payment_ids,
            resolution='cancelled',
        )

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
def regenerate_unpaid_promissories(
    loan: Loan,
    *,
    allow_credit_limit_override: bool = False,
) -> None:
    """Recalcula e regenera as promissórias se o borderô ainda não tiver nenhum pagamento."""
    Company.objects.select_for_update(no_key=True).filter(pk=loan.company_id).values_list(
        'pk', flat=True
    ).first()
    locked_loan = (
        Loan.objects.select_for_update(no_key=True, of=('self',))
        .select_related('company')
        .get(pk=loan.pk)
    )
    if locked_loan.status in {
        Loan.STATUS_PENDING_APPROVAL,
        Loan.STATUS_CANCELLED,
        Loan.STATUS_REJECTED,
        Loan.STATUS_RENEGOTIATED,
    }:
        raise ValidationError(
            f'O borderô {locked_loan.display_code} está '
            f'{locked_loan.get_status_display().lower()} e não pode ser alterado.'
        )
    if locked_loan.is_renegotiation:
        raise ValidationError(
            'Não é possível alterar valores, cliente ou parcelas de um borderô '
            'originado de renegociação.'
        )
    if locked_loan.has_paid_installments:
        raise ValidationError(
            'Não é possível alterar valores ou parcelas de um borderô que já possui pagamentos.'
        )

    target_debtor = Debtor.objects.select_for_update(no_key=True).get(pk=loan.debtor_id)
    _validate_debtor_for_credit(locked_loan.company, target_debtor)
    CreditLimitService.validate_credit_limit(
        locked_loan.company,
        target_debtor,
        loan.amount_borrowed,
        allow_override=allow_credit_limit_override,
        exclude_loan_id=locked_loan.pk,
    )

    for attr in (
        'debtor_id',
        'amount_borrowed',
        'loan_date',
        'first_payment_date',
        'interest_type',
        'interest_rate',
        'bonus_discount_rate',
        'bonus_rule_label',
        'installment_frequency',
        'num_installments',
        'late_fee_percent',
        'daily_interest_percent',
        'purpose',
        'notes',
    ):
        setattr(locked_loan, attr, getattr(loan, attr))

    if not locked_loan.code:
        locked_loan.code = generate_bordero_code(
            locked_loan.company, reference_date=locked_loan.loan_date
        )

    calc = locked_loan.calculate_interest_and_installments()
    locked_loan.save(skip_recalculate=True)
    old_payment_ids = list(locked_loan.payments.values_list('pk', flat=True))
    if old_payment_ids:
        CollectionService.close_open_promises_for_payments(
            old_payment_ids,
            resolution='superseded',
        )
    locked_loan.payments.all().delete()
    _create_promissories_for_loan(locked_loan, calc.schedule)

    today = timezone.localdate()
    new_status = (
        Loan.STATUS_OVERDUE
        if any(item.due_date < today for item in calc.schedule)
        else Loan.STATUS_ACTIVE
    )
    if locked_loan.status != new_status:
        locked_loan.status = new_status
        locked_loan.save(update_fields=['status', 'updated_at'])

    for attr in (
        'code',
        'status',
        'effective_interest_rate',
        'total_interest',
        'final_amount',
        'installment_amount',
        'due_date',
        'num_installments',
        'updated_at',
    ):
        setattr(loan, attr, getattr(locked_loan, attr))
    invalidate_company_caches(locked_loan.company_id)


def calculate_renegotiation_summary(
    loan: Loan,
    *,
    reference_date: date | None = None,
    open_payments: list[LoanPayment] | None = None,
) -> RenegotiationSummary:
    """Consolida o saldo devedor aberto e os encargos sugeridos para renegociação."""
    ref = reference_date or timezone.localdate()
    if open_payments is None:
        payments = list(
            loan.payments.filter(
                status__in=[
                    LoanPayment.STATUS_PENDING,
                    LoanPayment.STATUS_OVERDUE,
                    LoanPayment.STATUS_PARTIALLY_PAID,
                ]
            ).order_by('installment_number', 'pk')
        )
        for p in payments:
            p.loan = loan
    else:
        payments = open_payments

    open_balance = sum((p.remaining_amount for p in payments), Decimal('0.00')).quantize(
        TWO_PLACES, rounding=ROUND_HALF_UP
    )
    suggested_charges = sum(
        (p.pending_suggested_fee(reference_date=ref) for p in payments),
        Decimal('0.00'),
    ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    overdue_count = sum(1 for p in payments if p.days_overdue(ref) > 0)
    total_updated_debt = (open_balance + suggested_charges).quantize(
        TWO_PLACES, rounding=ROUND_HALF_UP
    )
    return RenegotiationSummary(
        open_installments_count=len(payments),
        overdue_installments_count=overdue_count,
        open_balance=open_balance,
        suggested_charges=suggested_charges,
        total_updated_debt=total_updated_debt,
        reference_date=ref,
    )


def compute_renegotiation_quote(
    summary: RenegotiationSummary,
    *,
    charges_amount: Decimal = Decimal('0.00'),
    discount_amount: Decimal = Decimal('0.00'),
    entry_amount: Decimal = Decimal('0.00'),
) -> RenegotiationQuote:
    """Valida e calcula o novo capital financiado a partir do saldo aberto e condições do acordo."""
    if summary.open_installments_count <= 0 or summary.open_balance <= Decimal('0.00'):
        raise ValidationError('Este borderô não possui saldo em aberto para renegociar.')

    charges = Decimal(str(charges_amount or '0')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    discount = Decimal(str(discount_amount or '0')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    entry = Decimal(str(entry_amount or '0')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    if charges < Decimal('0.00'):
        raise ValidationError('Os encargos da renegociação não podem ser negativos.')
    if discount < Decimal('0.00'):
        raise ValidationError('O desconto do acordo não pode ser negativo.')
    if entry < Decimal('0.00'):
        raise ValidationError('A entrada paga no ato não pode ser negativa.')
    if charges > MAX_MONEY_VALUE:
        raise ValidationError('Os encargos da renegociação excedem o limite suportado.')
    if discount > MAX_MONEY_VALUE:
        raise ValidationError('O desconto do acordo excede o limite suportado.')
    if entry > MAX_MONEY_VALUE:
        raise ValidationError('A entrada paga no ato excede o limite suportado.')

    gross_debt = (summary.open_balance + charges).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    net_debt = (gross_debt - discount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    if net_debt <= Decimal('0.00'):
        raise ValidationError(
            'O desconto não pode zerar ou superar o saldo devedor atualizado do contrato.'
        )
    if entry >= net_debt:
        raise ValidationError(
            'A entrada deve ser menor que o saldo líquido do acordo. '
            'Para quitação integral hoje, dê baixa diretamente nas notas promissórias.'
        )

    financed_principal = (net_debt - entry).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    if financed_principal > MAX_MONEY_VALUE:
        raise ValidationError('O novo valor principal excede o limite suportado pelo borderô.')

    return RenegotiationQuote(
        summary=summary,
        charges_amount=charges,
        discount_amount=discount,
        gross_debt=gross_debt,
        net_debt=net_debt,
        entry_amount=entry,
        financed_principal=financed_principal,
    )


@transaction.atomic
def renegotiate_bordero(
    loan: Loan,
    *,
    user,
    loan_date: date,
    first_payment_date: date,
    interest_rate: Decimal,
    num_installments: int,
    interest_type: str = Loan.INTEREST_SIMPLE_MONTHLY,
    installment_frequency: str = Loan.FREQ_MONTHLY,
    charges_amount: Decimal = Decimal('0.00'),
    discount_amount: Decimal = Decimal('0.00'),
    entry_amount: Decimal = Decimal('0.00'),
    entry_payment_method: str = LoanPayment.METHOD_PIX,
    late_fee_percent: Decimal | None = None,
    daily_interest_percent: Decimal | None = None,
    purpose: str = '',
    notes: str = '',
) -> RenegotiationResult:
    """Renegocia atomicamente um borderô em aberto/atraso gerando novo contrato vinculado."""
    # Ordem canônica de lock: Company -> Loan -> LoanPayment (PK asc) -> Debtor
    Company.objects.select_for_update(no_key=True).filter(pk=loan.company_id).values_list(
        'pk', flat=True
    ).first()
    locked_loan = (
        Loan.objects.select_for_update(no_key=True, of=('self',))
        .select_related('company', 'debtor')
        .get(pk=loan.pk)
    )

    if not locked_loan.can_be_renegotiated:
        raise ValidationError(
            'Apenas borderôs em aberto ou em atraso podem ser renegociados.'
        )
    if locked_loan.debtor.company_id != locked_loan.company_id:
        raise ValidationError('O cliente vinculado não pertence à empresa ativa.')

    open_payments_locked = list(
        locked_loan.payments.select_for_update(no_key=True)
        .filter(
            status__in=[
                LoanPayment.STATUS_PENDING,
                LoanPayment.STATUS_OVERDUE,
                LoanPayment.STATUS_PARTIALLY_PAID,
            ]
        )
        .order_by('pk')
    )
    for p in open_payments_locked:
        p.loan = locked_loan
    open_payments = sorted(open_payments_locked, key=lambda p: (p.installment_number, p.pk))

    summary = calculate_renegotiation_summary(
        locked_loan,
        reference_date=loan_date,
        open_payments=open_payments,
    )
    quote = compute_renegotiation_quote(
        summary,
        charges_amount=charges_amount,
        discount_amount=discount_amount,
        entry_amount=entry_amount,
    )

    method = entry_payment_method or LoanPayment.METHOD_PIX
    if method not in VALID_PAYMENT_METHODS:
        raise ValidationError('Forma de pagamento da entrada inválida.')

    late_fee = (
        Decimal(str(late_fee_percent))
        if late_fee_percent is not None
        else locked_loan.late_fee_percent
    )
    daily_mora = (
        Decimal(str(daily_interest_percent))
        if daily_interest_percent is not None
        else locked_loan.daily_interest_percent
    )
    if late_fee < Decimal('0.00') or late_fee > Decimal('99.99'):
        raise ValidationError('A multa por atraso deve ficar entre 0% e 99,99%.')
    if daily_mora < Decimal('0.00') or daily_mora > Decimal('99.999'):
        raise ValidationError('A mora diária deve ficar entre 0% e 99,999%.')

    now = timezone.now()
    today = timezone.localdate()
    new_code = generate_bordero_code(locked_loan.company, reference_date=loan_date)
    clean_notes = (notes or '').strip()
    clean_purpose = (purpose or '').strip() or f'Renegociação de {locked_loan.display_code}'

    new_loan = Loan(
        company=locked_loan.company,
        debtor=locked_loan.debtor,
        code=new_code,
        origin_type=Loan.ORIGIN_RENEGOTIATION,
        parent_loan=locked_loan,
        entry_amount=quote.entry_amount,
        amount_borrowed=quote.financed_principal,
        interest_rate=interest_rate,
        bonus_discount_rate=Decimal('0.00'),
        bonus_rule_label='',
        interest_type=interest_type,
        installment_frequency=installment_frequency,
        num_installments=num_installments,
        loan_date=loan_date,
        first_payment_date=first_payment_date,
        late_fee_percent=late_fee,
        daily_interest_percent=daily_mora,
        status=Loan.STATUS_ACTIVE,
        purpose=clean_purpose[:200],
        notes=clean_notes,
        reviewed_by=user,
        reviewed_at=now,
    )
    try:
        calc = new_loan.calculate_interest_and_installments()
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    if calc.final_amount > MAX_MONEY_VALUE:
        raise ValidationError('O valor final do novo borderô excede o limite suportado.')

    new_loan.save(skip_recalculate=True)
    _create_promissories_for_loan(new_loan, calc.schedule)

    if any(item.due_date < today for item in calc.schedule):
        new_loan.status = Loan.STATUS_OVERDUE
        new_loan.save(update_fields=['status', 'updated_at'])

    entry_tx = None
    if quote.entry_amount > Decimal('0.00'):
        anchor_payment = open_payments[0]
        previous_paid = anchor_payment.paid_amount or Decimal('0.00')
        if (
            previous_paid > Decimal('0.00')
            and not anchor_payment.transactions.filter(reversed_at__isnull=True).exists()
        ):
            legacy_date = anchor_payment.paid_date or anchor_payment.due_date
            PaymentTransaction.objects.create(
                payment=anchor_payment,
                company=locked_loan.company,
                amount=previous_paid,
                late_fee_part=anchor_payment.late_fee_amount or Decimal('0.00'),
                discount_part=anchor_payment.discount_amount or Decimal('0.00'),
                paid_at=legacy_date,
                payment_method=anchor_payment.payment_method or LoanPayment.METHOD_PIX,
                receipt_code=generate_receipt_code(
                    locked_loan.company, reference_date=legacy_date
                ),
                notes=anchor_payment.notes or '',
            )

        entry_note = f'Entrada / sinal da renegociação para o borderô {new_loan.code}.'
        entry_tx = PaymentTransaction.objects.create(
            payment=anchor_payment,
            company=locked_loan.company,
            amount=quote.entry_amount,
            late_fee_part=Decimal('0.00'),
            discount_part=Decimal('0.00'),
            paid_at=loan_date,
            payment_method=method,
            receipt_code=generate_receipt_code(locked_loan.company, reference_date=loan_date),
            notes=entry_note,
            recorded_by=user,
        )

        new_paid_total = (previous_paid + quote.entry_amount).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        if new_paid_total > MAX_MONEY_VALUE:
            raise ValidationError('O valor acumulado de recebimento na parcela excede o limite.')

        anchor_payment.paid_amount = new_paid_total
        anchor_payment.paid_date = loan_date
        anchor_payment.payment_method = method
        anchor_payment.notes = (
            f'{anchor_payment.notes}\n{entry_note}'.strip()
            if anchor_payment.notes
            else entry_note
        )
        anchor_payment.status = LoanPayment.STATUS_CANCELLED
        anchor_payment.save(
            update_fields=[
                'paid_amount',
                'paid_date',
                'payment_method',
                'notes',
                'status',
                'updated_at',
            ]
        )

        other_ids = [p.pk for p in open_payments[1:]]
        if other_ids:
            LoanPayment.objects.filter(pk__in=other_ids).update(
                status=LoanPayment.STATUS_CANCELLED,
                updated_at=now,
            )
    else:
        LoanPayment.objects.filter(pk__in=[p.pk for p in open_payments]).update(
            status=LoanPayment.STATUS_CANCELLED,
            updated_at=now,
        )

    CollectionService.close_open_promises_for_payments(
        [p.pk for p in open_payments],
        resolution='superseded',
    )

    locked_loan.status = Loan.STATUS_RENEGOTIATED
    locked_loan.renegotiated_at = now
    locked_loan.renegotiated_by = user
    locked_loan.renegotiation_notes = clean_notes
    locked_loan.save(
        update_fields=[
            'status',
            'renegotiated_at',
            'renegotiated_by',
            'renegotiation_notes',
            'updated_at',
        ]
    )

    trust_event = TrustScoreService.on_bordero_renegotiated(
        locked_loan,
        new_loan,
        entry_amount=quote.entry_amount,
        user=user,
    )

    for attr in (
        'status',
        'renegotiated_at',
        'renegotiated_by',
        'renegotiation_notes',
        'updated_at',
    ):
        setattr(loan, attr, getattr(locked_loan, attr))

    invalidate_company_caches(locked_loan.company_id)
    return RenegotiationResult(
        original_loan=locked_loan,
        new_loan=new_loan,
        open_balance=quote.summary.open_balance,
        charges_amount=quote.charges_amount,
        discount_amount=quote.discount_amount,
        entry_amount=quote.entry_amount,
        financed_principal=quote.financed_principal,
        cancelled_promissories_count=len(open_payments),
        entry_transaction=entry_tx,
        trust_event=trust_event,
    )
