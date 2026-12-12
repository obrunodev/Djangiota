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
