from datetime import date

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.customers.models import Debtor, TrustScoreEvent
from apps.users.cache import invalidate_company_caches


class TrustScoreService:
    """Motor automático e auditável de Rating de Confiança por cliente (0 a 1000)."""

    POINTS_EARLY_PAYMENT = 30
    POINTS_ON_TIME_PAYMENT = 20
    POINTS_BORDERO_CLEAN_BONUS = 50

    POINTS_LATE_LIGHT = -15     # 1 a 7 dias de atraso
    POINTS_LATE_MODERATE = -40  # 8 a 30 dias de atraso
    POINTS_LATE_SEVERE = -80    # > 30 dias de atraso

    # Marcos progressivos idempotentes enquanto a promissória permanece vencida em aberto
    OVERDUE_OPEN_MILESTONES: tuple[tuple[int, int], ...] = (
        (5, -20),
        (15, -25),
        (30, -35),
    )

    MANUAL_MIN_DELTA = -200
    MANUAL_MAX_DELTA = 200

    @classmethod
    def _late_penalty_for_days(cls, days_late: int) -> int:
        if days_late <= 7:
            return cls.POINTS_LATE_LIGHT
        if days_late <= 30:
            return cls.POINTS_LATE_MODERATE
        return cls.POINTS_LATE_SEVERE

    @classmethod
    @transaction.atomic
    def apply_delta(
        cls,
        debtor: Debtor,
        *,
        event_type: str,
        points_delta: int,
        reason: str,
        loan=None,
        payment=None,
        created_by=None,
        idempotency_key: str = '',
    ) -> TrustScoreEvent | None:
        locked_debtor = Debtor.objects.select_for_update(no_key=True).get(pk=debtor.pk)
        if idempotency_key and TrustScoreEvent.objects.filter(
            idempotency_key=idempotency_key
        ).exists():
            return None

        score_before = locked_debtor.trust_score
        score_after = max(0, min(1000, score_before + int(points_delta)))
        effective_delta = score_after - score_before

        locked_debtor.trust_score = score_after
        locked_debtor.save(
            update_fields=['trust_score', 'trust_tier', 'trust_level', 'updated_at']
        )

        # Mantém a instância em memória sincronizada
        debtor.trust_score = locked_debtor.trust_score
        debtor.trust_tier = locked_debtor.trust_tier
        debtor.trust_level = locked_debtor.trust_level

        event = TrustScoreEvent.objects.create(
            debtor=locked_debtor,
            company=locked_debtor.company,
            event_type=event_type,
            points_delta=effective_delta,
            score_before=score_before,
            score_after=score_after,
            reason=reason,
            loan=loan,
            payment=payment,
            idempotency_key=idempotency_key,
            created_by=created_by,
        )
        invalidate_company_caches(locked_debtor.company_id)
        return event

    @classmethod
    @transaction.atomic
    def on_promissory_settled(cls, settlement_result, *, user=None) -> list[TrustScoreEvent]:
        """Pontua automaticamente ao quitar uma Nota Promissória e/ou finalizar um Borderô."""
        if not settlement_result.was_fully_paid:
            return []

        payment = settlement_result.payment
        loan = settlement_result.loan
        debtor = loan.debtor
        events: list[TrustScoreEvent] = []

        paid_date = payment.paid_date or timezone.localdate()
        delta_days = (paid_date - payment.due_date).days
        settlement_idem_key = f'settle-payment-{payment.pk}'

        if delta_days < 0:
            event = cls.apply_delta(
                debtor,
                event_type=TrustScoreEvent.EVENT_EARLY_PAYMENT,
                points_delta=cls.POINTS_EARLY_PAYMENT,
                reason=(
                    f'Nota Promissória {payment.display_code} paga com '
                    f'{abs(delta_days)} dia(s) de antecedência.'
                ),
                loan=loan,
                payment=payment,
                created_by=user,
                idempotency_key=settlement_idem_key,
            )
            if event:
                events.append(event)
        elif delta_days == 0:
            event = cls.apply_delta(
                debtor,
                event_type=TrustScoreEvent.EVENT_ON_TIME_PAYMENT,
                points_delta=cls.POINTS_ON_TIME_PAYMENT,
                reason=f'Nota Promissória {payment.display_code} quitada exatamente no vencimento.',
                loan=loan,
                payment=payment,
                created_by=user,
                idempotency_key=settlement_idem_key,
            )
            if event:
                events.append(event)
        else:
            target_penalty = cls._late_penalty_for_days(delta_days)
            # Desconta penalidades já aplicadas enquanto a promissória estava vencida em aberto
            already_penalized = (
                TrustScoreEvent.objects.filter(
                    payment=payment,
                    event_type=TrustScoreEvent.EVENT_OVERDUE_PENALTY,
                ).aggregate(total=Sum('points_delta'))['total']
                or 0
            )
            remaining_penalty = min(0, target_penalty - already_penalized)
            if remaining_penalty < 0:
                event = cls.apply_delta(
                    debtor,
                    event_type=TrustScoreEvent.EVENT_LATE_PAYMENT,
                    points_delta=remaining_penalty,
                    reason=(
                        f'Nota Promissória {payment.display_code} quitada com '
                        f'{delta_days} dia(s) de atraso.'
                    ),
                    loan=loan,
                    payment=payment,
                    created_by=user,
                    idempotency_key=settlement_idem_key,
                )
                if event:
                    events.append(event)

        # Bônus de quitação total do Borderô sem nenhum atraso
        if settlement_result.loan_fully_paid:
            from apps.loans.models import LoanPayment

            active_payments = loan.payments.exclude(status=LoanPayment.STATUS_CANCELLED)
            all_on_time = all(
                p.paid_date is not None and p.paid_date <= p.due_date for p in active_payments
            )
            if all_on_time:
                clean_event = cls.apply_delta(
                    debtor,
                    event_type=TrustScoreEvent.EVENT_BORDERO_CLEAN,
                    points_delta=cls.POINTS_BORDERO_CLEAN_BONUS,
                    reason=f'Bônus: Borderô {loan.display_code} quitado 100% sem atrasos.',
                    loan=loan,
                    created_by=user,
                    idempotency_key=f'clean-bordero-{loan.pk}',
                )
                if clean_event:
                    events.append(clean_event)

        return events

    @classmethod
    @transaction.atomic
    def on_promissory_reversed(cls, payment, *, user=None) -> list[TrustScoreEvent]:
        """Reverte os pontos concedidos/deduzidos pela quitação da Nota Promissória estornada."""
        loan = payment.loan
        debtor = loan.debtor
        events: list[TrustScoreEvent] = []

        payment_net = (
            TrustScoreEvent.objects.filter(
                payment=payment,
                event_type__in=[
                    TrustScoreEvent.EVENT_EARLY_PAYMENT,
                    TrustScoreEvent.EVENT_ON_TIME_PAYMENT,
                    TrustScoreEvent.EVENT_LATE_PAYMENT,
                    TrustScoreEvent.EVENT_REVERSAL,
                ],
            ).aggregate(total=Sum('points_delta'))['total']
            or 0
        )
        if payment_net != 0:
            rev = cls.apply_delta(
                debtor,
                event_type=TrustScoreEvent.EVENT_REVERSAL,
                points_delta=-payment_net,
                reason=f'Estorno da pontuação referente à Nota Promissória {payment.display_code}.',
                loan=loan,
                payment=payment,
                created_by=user,
            )
            if rev:
                events.append(rev)

        # Libera a chave de idempotência da baixa para permitir futura re-quitação
        settlement_idem_key = f'settle-payment-{payment.pk}'
        TrustScoreEvent.objects.filter(idempotency_key=settlement_idem_key).update(
            idempotency_key=''
        )

        # Se o borderô havia ganhado bônus de quitação limpa, reverte também
        clean_key = f'clean-bordero-{loan.pk}'
        clean_event = TrustScoreEvent.objects.filter(idempotency_key=clean_key).first()
        if clean_event is not None:
            clean_event.idempotency_key = ''
            clean_event.save(update_fields=['idempotency_key'])
            if clean_event.points_delta != 0:
                rev_clean = cls.apply_delta(
                    debtor,
                    event_type=TrustScoreEvent.EVENT_REVERSAL,
                    points_delta=-clean_event.points_delta,
                    reason=(
                        f'Estorno do bônus de quitação limpa do Borderô {loan.display_code} '
                        'após reabertura de parcela.'
                    ),
                    loan=loan,
                    created_by=user,
                )
                if rev_clean:
                    events.append(rev_clean)

        return events

    @classmethod
    @transaction.atomic
    def on_bordero_renegotiated(
        cls,
        original_loan,
        new_loan,
        *,
        entry_amount=None,
        user=None,
    ) -> TrustScoreEvent | None:
        """Registra evento neutro e auditável de acordo/renegociação no histórico do cliente."""
        from decimal import Decimal

        entry = entry_amount if entry_amount is not None else Decimal('0.00')
        entry_suffix = ''
        if entry > Decimal('0.00'):
            formatted_entry = f'{entry:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
            entry_suffix = f' com entrada de R$ {formatted_entry}'

        reason = (
            f'Acordo formalizado: Borderô {original_loan.display_code} renegociado '
            f'no novo contrato {new_loan.display_code}{entry_suffix}.'
        )[:255]

        return cls.apply_delta(
            original_loan.debtor,
            event_type=TrustScoreEvent.EVENT_RENEGOTIATION,
            points_delta=0,
            reason=reason,
            loan=new_loan,
            created_by=user,
            idempotency_key=f'renegotiate-loan-{original_loan.pk}',
        )

    @staticmethod
    def _fetch_existing_idempotency_keys(keys: list[str], chunk_size: int = 500) -> set[str]:
        existing: set[str] = set()
        for idx in range(0, len(keys), chunk_size):
            batch = keys[idx : idx + chunk_size]
            existing.update(
                TrustScoreEvent.objects.filter(idempotency_key__in=batch).values_list(
                    'idempotency_key', flat=True
                )
            )
        return existing

    @classmethod
    def apply_overdue_penalties_for_company(
        cls, company=None, reference_date: date | None = None
    ) -> int:
        """Aplica penalidades idempotentes por inadimplência em aberto (sem duplicar)."""
        from apps.loans.models import Loan, LoanPayment

        ref = reference_date or timezone.localdate()
        qs = LoanPayment.objects.filter(
            status__in=[LoanPayment.STATUS_OVERDUE, LoanPayment.STATUS_PARTIALLY_PAID],
            due_date__lt=ref,
            loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE],
        ).select_related('loan')
        if company is not None:
            qs = qs.filter(loan__company=company)

        payments = list(qs)
        if not payments:
            return 0

        candidates: list[tuple] = []
        for payment in payments:
            days_late = (ref - payment.due_date).days
            for threshold_days, penalty in cls.OVERDUE_OPEN_MILESTONES:
                if days_late >= threshold_days:
                    key = f'overdue-{payment.pk}-d{threshold_days}'
                    candidates.append((payment, days_late, threshold_days, penalty, key))

        if not candidates:
            return 0

        existing_keys = cls._fetch_existing_idempotency_keys([item[4] for item in candidates])
        pending = [item for item in candidates if item[4] not in existing_keys]
        if not pending:
            return 0

        grouped: dict[int, list[tuple]] = {}
        for item in pending:
            grouped.setdefault(item[0].loan.debtor_id, []).append(item)

        pending_keys = [item[4] for item in pending]
        with transaction.atomic():
            debtor_ids = sorted(grouped.keys())
            locked_debtors = {
                debtor.pk: debtor
                for debtor in Debtor.objects.select_for_update(no_key=True)
                .filter(pk__in=debtor_ids)
                .order_by('pk')
            }
            already_in_tx = cls._fetch_existing_idempotency_keys(pending_keys)

            new_events: list[TrustScoreEvent] = []
            for debtor_id in debtor_ids:
                debtor = locked_debtors.get(debtor_id)
                if debtor is None:
                    continue
                current_score = debtor.trust_score
                changed = False
                for payment, days_late, threshold_days, penalty, key in grouped[debtor_id]:
                    if key in already_in_tx:
                        continue
                    already_in_tx.add(key)
                    score_before = current_score
                    score_after = max(0, min(1000, score_before + int(penalty)))
                    effective_delta = score_after - score_before
                    current_score = score_after
                    changed = True
                    new_events.append(
                        TrustScoreEvent(
                            debtor=debtor,
                            company_id=debtor.company_id,
                            event_type=TrustScoreEvent.EVENT_OVERDUE_PENALTY,
                            points_delta=effective_delta,
                            score_before=score_before,
                            score_after=score_after,
                            reason=(
                                f'Inadimplência em aberto: {payment.display_code} '
                                f'com {days_late} dia(s) de atraso (marco {threshold_days}d).'
                            ),
                            loan=payment.loan,
                            payment=payment,
                            idempotency_key=key,
                        )
                    )
                if changed:
                    debtor.trust_score = current_score
                    debtor.save(
                        update_fields=['trust_score', 'trust_tier', 'trust_level', 'updated_at']
                    )

            if new_events:
                TrustScoreEvent.objects.bulk_create(new_events)
                for cid in {ev.company_id for ev in new_events}:
                    invalidate_company_caches(cid)

        return len(new_events)

    @classmethod
    @transaction.atomic
    def adjust_manually(
        cls,
        debtor: Debtor,
        *,
        delta: int,
        reason: str,
        user,
    ) -> TrustScoreEvent:
        clean_reason = (reason or '').strip()
        if not clean_reason:
            raise ValidationError('Informe uma justificativa para o ajuste manual de score.')
        if delta == 0:
            raise ValidationError('A variação de pontos deve ser diferente de zero.')
        if delta < cls.MANUAL_MIN_DELTA or delta > cls.MANUAL_MAX_DELTA:
            raise ValidationError(
                f'O ajuste manual deve estar entre {cls.MANUAL_MIN_DELTA} e '
                f'+{cls.MANUAL_MAX_DELTA} pontos.'
            )

        return cls.apply_delta(
            debtor,
            event_type=TrustScoreEvent.EVENT_MANUAL,
            points_delta=delta,
            reason=clean_reason,
            created_by=user,
        )
