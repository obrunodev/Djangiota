from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.customers.services.trust_score import TrustScoreService
from apps.loans.models import Loan, LoanPayment, PaymentTransaction
from apps.loans.services.calculator import generate_receipt_code
from apps.loans.services.collections import CollectionService
from apps.loans.validators import validate_proof_file
from apps.users.cache import invalidate_company_caches
from apps.users.models import Company

TWO_PLACES = Decimal('0.01')
DEFAULT_OVERDUE_SYNC_TTL_SECONDS = 300
SETTLE_IDEMPOTENCY_TTL_SECONDS = 300


class DuplicateSettlementError(ValidationError):
    """Sinaliza tentativa duplicada de baixa com a mesma chave de idempotência."""


def _overdue_sync_cache_key(company_id: int, ref: date) -> str:
    return f'djangiota:overdue_sync:{company_id}:{ref.isoformat()}'


@dataclass(frozen=True)
class SettlementResult:
    payment: LoanPayment
    loan: Loan
    was_fully_paid: bool
    loan_fully_paid: bool
    amount_received_now: Decimal
    days_overdue_at_payment: int
    trust_events: tuple = field(default_factory=tuple)
    transaction: PaymentTransaction | None = None

    @property
    def total_trust_delta(self) -> int:
        return sum(event.points_delta for event in self.trust_events)


@dataclass(frozen=True)
class EarlyPayoffItem:
    payment: LoanPayment
    remaining_before: Decimal
    installment_interest: Decimal
    days_early: int
    early_discount: Decimal
    overdue_fee: Decimal
    net_to_pay: Decimal


@dataclass(frozen=True)
class EarlyPayoffQuote:
    payoff_date: date
    include_overdue_fees: bool
    items: tuple[EarlyPayoffItem, ...]
    open_installments_count: int
    future_installments_count: int
    overdue_installments_count: int
    gross_open_balance: Decimal
    total_early_discount: Decimal
    total_overdue_fees: Decimal
    total_to_pay: Decimal


@dataclass(frozen=True)
class EarlyPayoffResult:
    loan: Loan
    quote: EarlyPayoffQuote
    transactions: tuple[PaymentTransaction, ...]
    settled_count: int
    total_paid: Decimal
    total_discount: Decimal
    total_trust_delta: int


def calculate_early_payoff_quote(
    loan: Loan,
    *,
    payoff_date: date | None = None,
    include_overdue_fees: bool = True,
    all_payments: list[LoanPayment] | None = None,
) -> EarlyPayoffQuote:
    """Calcula quitação antecipada com abatimento proporcional de juros futuros não incorridos."""
    ref = payoff_date or timezone.localdate()
    if all_payments is None:
        payments = list(loan.payments.all().order_by('installment_number', 'pk'))
        for p in payments:
            p.loan = loan
    else:
        payments = sorted(all_payments, key=lambda p: (p.installment_number, p.pk))

    # Mapeia o início do período de competência de cada parcela para cálculo pró-rata exato
    period_starts: dict[int, date] = {}
    prev_due = loan.loan_date
    for p in payments:
        period_starts[p.pk] = prev_due
        prev_due = p.due_date

    items: list[EarlyPayoffItem] = []
    gross_open = Decimal('0.00')
    total_discount = Decimal('0.00')
    total_fees = Decimal('0.00')
    total_to_pay = Decimal('0.00')
    future_count = 0
    overdue_count = 0

    for p in payments:
        if not p.is_open:
            continue
        rem = p.remaining_amount
        if rem <= Decimal('0.00'):
            continue

        if p.principal_part > Decimal('0.00') or p.interest_part > Decimal('0.00'):
            inst_interest = p.interest_part
        elif loan.final_amount > Decimal('0.00') and loan.total_interest > Decimal('0.00'):
            inst_interest = (p.amount * (loan.total_interest / loan.final_amount)).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
        else:
            inst_interest = Decimal('0.00')

        days_early = max(0, (p.due_date - ref).days)
        if p.due_date > ref:
            future_count += 1
            overdue_fee = Decimal('0.00')
            p_start = period_starts.get(p.pk, loan.loan_date)
            if ref <= p_start:
                raw_discount = inst_interest
            else:
                total_period_days = max(1, (p.due_date - p_start).days)
                unearned_ratio = Decimal(days_early) / Decimal(total_period_days)
                raw_discount = (inst_interest * unearned_ratio).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
            available_interest = max(Decimal('0.00'), inst_interest - p.discount_amount)
            early_discount = min(raw_discount, available_interest, rem).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
        else:
            if p.days_overdue(ref) > 0:
                overdue_count += 1
            early_discount = Decimal('0.00')
            overdue_fee = (
                p.pending_suggested_fee(reference_date=ref)
                if include_overdue_fees
                else Decimal('0.00')
            )

        net_to_pay = max(
            Decimal('0.00'),
            (rem + overdue_fee - early_discount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        )
        gross_open += rem
        total_discount += early_discount
        total_fees += overdue_fee
        total_to_pay += net_to_pay
        items.append(
            EarlyPayoffItem(
                payment=p,
                remaining_before=rem,
                installment_interest=inst_interest,
                days_early=days_early,
                early_discount=early_discount,
                overdue_fee=overdue_fee,
                net_to_pay=net_to_pay,
            )
        )

    return EarlyPayoffQuote(
        payoff_date=ref,
        include_overdue_fees=include_overdue_fees,
        items=tuple(items),
        open_installments_count=len(items),
        future_installments_count=future_count,
        overdue_installments_count=overdue_count,
        gross_open_balance=gross_open.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        total_early_discount=total_discount.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        total_overdue_fees=total_fees.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        total_to_pay=total_to_pay.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
    )


def sync_bordero_status(loan: Loan, reference_date: date | None = None) -> Loan:
    """Sincroniza o status do Borderô com o estado real das suas Notas Promissórias."""
    if loan.status in {
        Loan.STATUS_PENDING_APPROVAL,
        Loan.STATUS_REJECTED,
        Loan.STATUS_CANCELLED,
        Loan.STATUS_RENEGOTIATED,
    }:
        return loan

    ref = reference_date or timezone.localdate()
    payments = list(loan.payments.exclude(status=LoanPayment.STATUS_CANCELLED))
    if not payments:
        return loan

    all_paid = all(p.status == LoanPayment.STATUS_PAID for p in payments)
    has_overdue = any(
        p.status == LoanPayment.STATUS_OVERDUE or (p.is_open and p.due_date < ref)
        for p in payments
    )

    if all_paid:
        new_status = Loan.STATUS_PAID
    elif has_overdue:
        new_status = Loan.STATUS_OVERDUE
    else:
        new_status = Loan.STATUS_ACTIVE

    if loan.status != new_status:
        loan.status = new_status
        loan.save(update_fields=['status', 'updated_at'])
    return loan


def sync_overdue_for_company(company=None, reference_date: date | None = None) -> dict[str, int]:
    """Marca promissórias vencidas, sincroniza borderôs e aplica penalidades idempotentes."""
    ref = reference_date or timezone.localdate()
    qs = LoanPayment.objects.filter(
        status=LoanPayment.STATUS_PENDING,
        due_date__lt=ref,
        loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE],
    )
    if company is not None:
        qs = qs.filter(loan__company=company)

    affected_loan_ids = set(qs.values_list('loan_id', flat=True))
    updated_payments = (
        qs.update(status=LoanPayment.STATUS_OVERDUE, updated_at=timezone.now())
        if affected_loan_ids
        else 0
    )

    partial_overdue_loans = Loan.objects.filter(
        status=Loan.STATUS_ACTIVE,
        payments__status=LoanPayment.STATUS_PARTIALLY_PAID,
        payments__due_date__lt=ref,
    )
    if company is not None:
        partial_overdue_loans = partial_overdue_loans.filter(company=company)
    affected_loan_ids.update(partial_overdue_loans.values_list('id', flat=True))

    updated_loans = 0
    affected_company_ids: set[int] = set()
    if company is not None:
        affected_company_ids.add(company.pk)

    if affected_loan_ids:
        for loan in Loan.objects.filter(id__in=affected_loan_ids):
            affected_company_ids.add(loan.company_id)
            old_status = loan.status
            sync_bordero_status(loan, reference_date=ref)
            if loan.status != old_status:
                updated_loans += 1

    applied_penalties = TrustScoreService.apply_overdue_penalties_for_company(
        company=company,
        reference_date=ref,
    )

    if updated_payments or updated_loans or applied_penalties:
        for cid in affected_company_ids:
            invalidate_company_caches(cid)

    return {
        'updated_payments': updated_payments,
        'updated_loans': updated_loans,
        'applied_penalties': applied_penalties,
    }


def ensure_overdue_synced(
    company,
    reference_date: date | None = None,
    *,
    ttl_seconds: int | None = None,
) -> dict[str, int] | None:
    """Executa sincronização de atrasos no máximo uma vez por janela de cache para a empresa."""
    if company is None:
        return None
    ref = reference_date or timezone.localdate()
    ttl = (
        ttl_seconds
        if ttl_seconds is not None
        else getattr(settings, 'OVERDUE_SYNC_THROTTLE_SECONDS', DEFAULT_OVERDUE_SYNC_TTL_SECONDS)
    )
    if ttl <= 0:
        return sync_overdue_for_company(company=company, reference_date=ref)

    key = _overdue_sync_cache_key(company.pk, ref)
    if not cache.add(key, 1, timeout=ttl):
        return None

    try:
        return sync_overdue_for_company(company=company, reference_date=ref)
    except Exception:
        cache.delete(key)
        raise


class PromissoryPaymentService:
    """Serviço transacional para baixa total, baixa parcial, estorno e pontuação de confiança."""

    @staticmethod
    def _sync_payment_instance(target: LoanPayment, source: LoanPayment, loan: Loan) -> None:
        for attr in (
            'paid_amount',
            'paid_date',
            'late_fee_amount',
            'discount_amount',
            'payment_method',
            'notes',
            'status',
            'updated_at',
        ):
            setattr(target, attr, getattr(source, attr))
        target.loan = loan

    @staticmethod
    def _recalculate_payment_from_ledger(
        locked_payment: LoanPayment,
        *,
        reference_date: date,
    ) -> None:
        """Recalcula paid_amount, encargos, data, forma e status a partir das transações ativas."""
        active_txs = list(
            locked_payment.transactions.filter(reversed_at__isnull=True).order_by(
                'paid_at', 'created_at', 'id'
            )
        )
        if active_txs:
            total_paid = sum((t.amount for t in active_txs), Decimal('0.00')).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
            total_fee = Decimal('0.00')
            total_discount = Decimal('0.00')
            for t in sorted(active_txs, key=lambda item: (item.created_at, item.pk)):
                total_fee = max(Decimal('0.00'), total_fee + t.late_fee_part)
                total_discount = max(Decimal('0.00'), total_discount + t.discount_part)
            total_fee = total_fee.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            total_discount = total_discount.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            latest = active_txs[-1]

            locked_payment.paid_amount = total_paid
            locked_payment.paid_date = latest.paid_at
            locked_payment.payment_method = latest.payment_method
            locked_payment.late_fee_amount = total_fee
            locked_payment.discount_amount = total_discount
            locked_payment.status = (
                LoanPayment.STATUS_PAID
                if total_paid >= locked_payment.expected_total
                else LoanPayment.STATUS_PARTIALLY_PAID
            )
        else:
            locked_payment.paid_amount = None
            locked_payment.paid_date = None
            locked_payment.payment_method = ''
            locked_payment.late_fee_amount = Decimal('0.00')
            locked_payment.discount_amount = Decimal('0.00')
            locked_payment.status = (
                LoanPayment.STATUS_OVERDUE
                if locked_payment.due_date < reference_date
                else LoanPayment.STATUS_PENDING
            )
        locked_payment.save()

    @classmethod
    def settle(
        cls,
        *,
        payment: LoanPayment,
        received_amount: Decimal,
        paid_date: date | None = None,
        late_fee_amount: Decimal | None = None,
        discount_amount: Decimal | None = None,
        payment_method: str = LoanPayment.METHOD_PIX,
        notes: str = '',
        proof_file=None,
        user=None,
        on_settled: Callable[[SettlementResult], None] | None = None,
        idempotency_key: str | None = None,
    ) -> SettlementResult:
        idem_cache_key = (
            f'djangiota:settle_idem:{payment.pk}:{idempotency_key}' if idempotency_key else None
        )
        if idem_cache_key and not cache.add(
            idem_cache_key, 1, timeout=SETTLE_IDEMPOTENCY_TTL_SECONDS
        ):
            raise DuplicateSettlementError(
                'Esta baixa já foi registrada ou está em processamento.'
            )

        try:
            if proof_file:
                validate_proof_file(proof_file)

            with transaction.atomic():
                # Ordem estrita de lock: Company -> Loan -> LoanPayment -> Debtor
                company_id = (
                    Loan.objects.filter(pk=payment.loan_id)
                    .values_list('company_id', flat=True)
                    .first()
                )
                if company_id is not None:
                    Company.objects.select_for_update(no_key=True).filter(
                        pk=company_id
                    ).values_list('pk', flat=True).first()

                locked_loan = (
                    Loan.objects.select_for_update(no_key=True, of=('self',))
                    .select_related('debtor', 'company')
                    .get(pk=payment.loan_id)
                )
                locked_payment = LoanPayment.objects.select_for_update(no_key=True).get(
                    pk=payment.pk
                )
                locked_payment.loan = locked_loan

                if locked_loan.status in {
                    Loan.STATUS_CANCELLED,
                    Loan.STATUS_REJECTED,
                    Loan.STATUS_PENDING_APPROVAL,
                    Loan.STATUS_RENEGOTIATED,
                }:
                    raise ValidationError(
                        'Não é possível registrar baixa em uma nota promissória de borderô inativo.'
                    )
                if locked_payment.status == LoanPayment.STATUS_PAID:
                    raise ValidationError('Esta nota promissória já está quitada.')
                if locked_payment.status == LoanPayment.STATUS_CANCELLED:
                    raise ValidationError(
                        'Não é possível dar baixa em uma nota promissória cancelada.'
                    )

                amount_now = Decimal(str(received_amount)).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
                if amount_now <= Decimal('0.00'):
                    raise ValidationError('O valor recebido deve ser maior que zero.')

                pay_date = paid_date or timezone.localdate()
                days_late = max(0, (pay_date - locked_payment.due_date).days)

                old_fee = locked_payment.late_fee_amount or Decimal('0.00')
                old_discount = locked_payment.discount_amount or Decimal('0.00')

                if late_fee_amount is not None:
                    fee = Decimal(str(late_fee_amount)).quantize(
                        TWO_PLACES, rounding=ROUND_HALF_UP
                    )
                    if fee < Decimal('0.00'):
                        raise ValidationError('Multa/mora não pode ser negativa.')
                else:
                    fee = old_fee

                if discount_amount is not None:
                    disc = Decimal(str(discount_amount)).quantize(
                        TWO_PLACES, rounding=ROUND_HALF_UP
                    )
                    if disc < Decimal('0.00'):
                        raise ValidationError('Desconto não pode ser negativo.')
                else:
                    disc = old_discount

                # Backfill defensivo caso um registro legado tenha paid_amount sem ledger prévio
                previous_paid = locked_payment.paid_amount or Decimal('0.00')
                if (
                    previous_paid > Decimal('0.00')
                    and not locked_payment.transactions.filter(reversed_at__isnull=True).exists()
                ):
                    legacy_date = locked_payment.paid_date or locked_payment.due_date
                    PaymentTransaction.objects.create(
                        payment=locked_payment,
                        company=locked_loan.company,
                        amount=previous_paid,
                        late_fee_part=old_fee,
                        discount_part=old_discount,
                        paid_at=legacy_date,
                        payment_method=locked_payment.payment_method or LoanPayment.METHOD_PIX,
                        receipt_code=generate_receipt_code(
                            locked_loan.company, reference_date=legacy_date
                        ),
                        notes=locked_payment.notes or '',
                    )

                fee_delta = (fee - old_fee).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                discount_delta = (disc - old_discount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                method = payment_method or LoanPayment.METHOD_PIX
                clean_notes = (notes or '').strip()
                receipt_code = generate_receipt_code(locked_loan.company, reference_date=pay_date)

                tx = PaymentTransaction.objects.create(
                    payment=locked_payment,
                    company=locked_loan.company,
                    amount=amount_now,
                    late_fee_part=fee_delta,
                    discount_part=discount_delta,
                    paid_at=pay_date,
                    payment_method=method,
                    receipt_code=receipt_code,
                    proof_file=proof_file,
                    notes=clean_notes,
                    recorded_by=user,
                )

                if clean_notes:
                    locked_payment.notes = (
                        f'{locked_payment.notes}\n{clean_notes}'.strip()
                        if locked_payment.notes
                        else clean_notes
                    )

                cls._recalculate_payment_from_ledger(locked_payment, reference_date=pay_date)
                was_fully_paid = locked_payment.status == LoanPayment.STATUS_PAID
                if was_fully_paid:
                    CollectionService.close_open_promises_for_payments(
                        [locked_payment.pk],
                        resolution='fulfilled',
                    )

                loan = sync_bordero_status(locked_loan, reference_date=pay_date)
                cls._sync_payment_instance(payment, locked_payment, loan)

                base_result = SettlementResult(
                    payment=locked_payment,
                    loan=loan,
                    was_fully_paid=was_fully_paid,
                    loan_fully_paid=loan.status == Loan.STATUS_PAID,
                    amount_received_now=amount_now,
                    days_overdue_at_payment=days_late,
                    transaction=tx,
                )

                trust_events = tuple(
                    TrustScoreService.on_promissory_settled(base_result, user=user)
                )
                result = SettlementResult(
                    payment=base_result.payment,
                    loan=base_result.loan,
                    was_fully_paid=base_result.was_fully_paid,
                    loan_fully_paid=base_result.loan_fully_paid,
                    amount_received_now=base_result.amount_received_now,
                    days_overdue_at_payment=base_result.days_overdue_at_payment,
                    trust_events=trust_events,
                    transaction=tx,
                )

                if on_settled is not None:
                    on_settled(result)

                invalidate_company_caches(loan.company_id)
                return result
        except Exception:
            if idem_cache_key:
                cache.delete(idem_cache_key)
            raise

    @classmethod
    @transaction.atomic
    def reverse_transaction(
        cls,
        *,
        tx: PaymentTransaction,
        user=None,
    ) -> PaymentTransaction:
        """Estorna granularmente um único lançamento preservando a trilha de auditoria."""
        locked_loan = (
            Loan.objects.select_for_update(no_key=True, of=('self',))
            .select_related('debtor')
            .get(pk=tx.payment.loan_id)
        )
        locked_payment = LoanPayment.objects.select_for_update(no_key=True).get(pk=tx.payment_id)
        locked_payment.loan = locked_loan
        locked_tx = PaymentTransaction.objects.select_for_update(no_key=True).get(pk=tx.pk)
        locked_tx.payment = locked_payment

        if locked_loan.status in {Loan.STATUS_CANCELLED, Loan.STATUS_RENEGOTIATED}:
            raise ValidationError(
                'Não é possível estornar lançamentos de um borderô cancelado ou renegociado.'
            )
        if locked_payment.status == LoanPayment.STATUS_CANCELLED:
            raise ValidationError(
                'Não é possível estornar lançamentos de uma nota promissória cancelada.'
            )
        if locked_tx.reversed_at is not None:
            raise ValidationError('Este lançamento de recebimento já foi estornado.')

        was_paid_before = locked_payment.status == LoanPayment.STATUS_PAID
        today = timezone.localdate()

        locked_tx.reversed_at = timezone.now()
        locked_tx.reversed_by = user
        locked_tx.save(update_fields=['reversed_at', 'reversed_by'])

        cls._recalculate_payment_from_ledger(locked_payment, reference_date=today)
        loan = sync_bordero_status(locked_loan, reference_date=today)

        if was_paid_before and locked_payment.status != LoanPayment.STATUS_PAID:
            TrustScoreService.on_promissory_reversed(locked_payment, user=user)

        tx.reversed_at = locked_tx.reversed_at
        tx.reversed_by = locked_tx.reversed_by
        tx.payment = locked_payment
        invalidate_company_caches(loan.company_id)
        return locked_tx

    @classmethod
    @transaction.atomic
    def reverse(
        cls,
        *,
        payment: LoanPayment,
        user=None,
        on_reversed: Callable[[LoanPayment], None] | None = None,
    ) -> LoanPayment:
        locked_loan = (
            Loan.objects.select_for_update(no_key=True, of=('self',))
            .select_related('debtor')
            .get(pk=payment.loan_id)
        )
        locked_payment = LoanPayment.objects.select_for_update(no_key=True).get(pk=payment.pk)
        locked_payment.loan = locked_loan

        if locked_loan.status in {Loan.STATUS_CANCELLED, Loan.STATUS_RENEGOTIATED}:
            raise ValidationError(
                'Não é possível estornar notas promissórias de um borderô cancelado ou renegociado.'
            )
        if locked_payment.status not in {
            LoanPayment.STATUS_PAID,
            LoanPayment.STATUS_PARTIALLY_PAID,
        }:
            raise ValidationError(
                'Apenas notas promissórias pagas ou parciais podem ser estornadas.'
            )

        now = timezone.now()
        today = timezone.localdate()
        locked_payment.transactions.filter(reversed_at__isnull=True).update(
            reversed_at=now,
            reversed_by=user,
        )
        cls._recalculate_payment_from_ledger(locked_payment, reference_date=today)

        loan = sync_bordero_status(locked_loan, reference_date=today)
        cls._sync_payment_instance(payment, locked_payment, loan)
        TrustScoreService.on_promissory_reversed(locked_payment, user=user)

        if on_reversed is not None:
            on_reversed(locked_payment)

        invalidate_company_caches(loan.company_id)
        return locked_payment

    @classmethod
    @transaction.atomic
    def early_payoff(
        cls,
        *,
        loan: Loan,
        payoff_date: date | None = None,
        payment_method: str = LoanPayment.METHOD_PIX,
        include_overdue_fees: bool = True,
        notes: str = '',
        user=None,
    ) -> EarlyPayoffResult:
        """Liquida atomicamente todas as promissórias em aberto com desconto de antecipação."""
        from apps.customers.models import Debtor

        # Ordem canônica de lock: Company -> Loan -> LoanPayment (PK asc) -> Debtor
        Company.objects.select_for_update(no_key=True).filter(pk=loan.company_id).values_list(
            'pk', flat=True
        ).first()
        locked_loan = (
            Loan.objects.select_for_update(no_key=True, of=('self',))
            .select_related('company', 'debtor')
            .get(pk=loan.pk)
        )
        if not locked_loan.can_early_payoff:
            raise ValidationError(
                'Apenas borderôs em aberto ou em atraso podem receber quitação antecipada.'
            )

        all_payments_locked = list(
            locked_loan.payments.select_for_update(no_key=True).order_by('pk')
        )
        for p in all_payments_locked:
            p.loan = locked_loan
        Debtor.objects.select_for_update(no_key=True).filter(pk=locked_loan.debtor_id).values_list(
            'pk', flat=True
        ).first()

        ref = payoff_date or timezone.localdate()
        quote = calculate_early_payoff_quote(
            locked_loan,
            payoff_date=ref,
            include_overdue_fees=include_overdue_fees,
            all_payments=all_payments_locked,
        )
        if quote.open_installments_count <= 0:
            raise ValidationError('Este borderô não possui notas promissórias em aberto.')

        valid_methods = {code for code, _ in LoanPayment.PAYMENT_METHOD_CHOICES}
        method = payment_method or LoanPayment.METHOD_PIX
        if method not in valid_methods:
            raise ValidationError('Forma de pagamento inválida.')

        clean_notes = (notes or '').strip()
        base_note = (
            f'Quitação antecipada do borderô {locked_loan.display_code}. '
            f'{clean_notes}'.strip()
        )

        created_txs: list[PaymentTransaction] = []
        total_paid = Decimal('0.00')
        total_trust_delta = 0

        for item in quote.items:
            payment_obj = item.payment
            target_fee = (payment_obj.late_fee_amount + item.overdue_fee).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
            target_discount = (payment_obj.discount_amount + item.early_discount).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
            if item.net_to_pay > Decimal('0.00'):
                res = cls.settle(
                    payment=payment_obj,
                    received_amount=item.net_to_pay,
                    paid_date=ref,
                    late_fee_amount=target_fee,
                    discount_amount=target_discount,
                    payment_method=method,
                    notes=base_note,
                    user=user,
                )
                if res.transaction is not None:
                    created_txs.append(res.transaction)
                total_paid += res.amount_received_now
                total_trust_delta += res.total_trust_delta
            else:
                # Parcela já quitada no principal (desconto de antecipação cobre o saldo de juros):
                # registra no ledger com amount=0,00 para preservar auditoria, estorno e TrustScore
                previous_paid = payment_obj.paid_amount or Decimal('0.00')
                if (
                    previous_paid > Decimal('0.00')
                    and not payment_obj.transactions.filter(reversed_at__isnull=True).exists()
                ):
                    legacy_date = payment_obj.paid_date or payment_obj.due_date
                    PaymentTransaction.objects.create(
                        payment=payment_obj,
                        company=locked_loan.company,
                        amount=previous_paid,
                        late_fee_part=payment_obj.late_fee_amount or Decimal('0.00'),
                        discount_part=payment_obj.discount_amount or Decimal('0.00'),
                        paid_at=legacy_date,
                        payment_method=payment_obj.payment_method or LoanPayment.METHOD_PIX,
                        receipt_code=generate_receipt_code(
                            locked_loan.company, reference_date=legacy_date
                        ),
                        notes=payment_obj.notes or '',
                    )

                zero_tx = PaymentTransaction.objects.create(
                    payment=payment_obj,
                    company=locked_loan.company,
                    amount=Decimal('0.00'),
                    late_fee_part=item.overdue_fee,
                    discount_part=item.early_discount,
                    paid_at=ref,
                    payment_method=method,
                    receipt_code=generate_receipt_code(locked_loan.company, reference_date=ref),
                    notes=base_note,
                    recorded_by=user,
                )
                created_txs.append(zero_tx)

                payment_obj.notes = (
                    f'{payment_obj.notes}\n{base_note}'.strip()
                    if payment_obj.notes
                    else base_note
                )
                cls._recalculate_payment_from_ledger(payment_obj, reference_date=ref)
                if payment_obj.status == LoanPayment.STATUS_PAID:
                    CollectionService.close_open_promises_for_payments(
                        [payment_obj.pk],
                        resolution='fulfilled',
                    )
                synced_loan = sync_bordero_status(locked_loan, reference_date=ref)
                days_late = max(0, (ref - payment_obj.due_date).days)
                zero_result = SettlementResult(
                    payment=payment_obj,
                    loan=synced_loan,
                    was_fully_paid=payment_obj.status == LoanPayment.STATUS_PAID,
                    loan_fully_paid=synced_loan.status == Loan.STATUS_PAID,
                    amount_received_now=Decimal('0.00'),
                    days_overdue_at_payment=days_late,
                    transaction=zero_tx,
                )
                trust_events = TrustScoreService.on_promissory_settled(zero_result, user=user)
                total_trust_delta += sum(ev.points_delta for ev in trust_events)

        locked_loan.refresh_from_db()
        locked_loan = sync_bordero_status(locked_loan, reference_date=ref)
        loan.status = locked_loan.status
        loan.updated_at = locked_loan.updated_at
        invalidate_company_caches(locked_loan.company_id)

        return EarlyPayoffResult(
            loan=locked_loan,
            quote=quote,
            transactions=tuple(created_txs),
            settled_count=len(quote.items),
            total_paid=total_paid.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
            total_discount=quote.total_early_discount,
            total_trust_delta=total_trust_delta,
        )
