import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DateTimeField, Exists, OuterRef, Q, Subquery
from django.utils import timezone

from apps.users.cache import invalidate_company_caches

from ..models import CollectionInteraction, CollectionTemplate, LoanPayment

TWO_PLACES = Decimal('0.01')
PLACEHOLDER_RE = re.compile(r'\{([a-z_]+)\}')

PLACEHOLDER_HELP: tuple[tuple[str, str], ...] = (
    ('{cliente}', 'Nome completo do sacado (cliente)'),
    ('{valor}', 'Valor em aberto da promissória (ex.: R$ 550,00)'),
    ('{vencimento}', 'Data de vencimento formatada (ex.: 15/12/2026)'),
    ('{parcela}', 'Identificação da parcela (ex.: 1 de 3)'),
    ('{bordero}', 'Código do borderô (ex.: BRD-2026-0001)'),
    ('{dias_atraso}', 'Quantidade de dias em atraso (0 se no prazo)'),
    ('{encargos}', 'Linha de encargos estimados por atraso (vazio se não houver)'),
    ('{pix}', 'Bloco completo de pagamento PIX + Copia e Cola (se configurado)'),
    ('{link}', 'Link seguro da Via Digital da Nota Promissória'),
)

DEFAULT_COLLECTION_TEMPLATES: dict[str, dict[str, str]] = {
    CollectionTemplate.CATEGORY_PREVENTIVE: {
        'title': 'Lembrete Preventivo (Antes do Vencimento)',
        'body': (
            'Olá {cliente}, tudo bem?\n\n'
            'Lembrete amigável da parcela {parcela} do borderô {bordero}, '
            'com vencimento em {vencimento} no valor de {valor}.\n\n'
            '{pix}\n\n'
            'Você pode consultar sua Nota Promissória completa neste link seguro:\n'
            '{link}'
        ),
    },
    CollectionTemplate.CATEGORY_DUE_TODAY: {
        'title': 'Aviso de Vencimento Hoje (D0)',
        'body': (
            'Olá {cliente}, tudo bem?\n\n'
            'Lembrete amigável da parcela {parcela} do borderô {bordero}, '
            'que vence hoje ({vencimento}) no valor de {valor}.\n\n'
            '{pix}\n\n'
            'Você pode consultar sua Nota Promissória completa neste link seguro:\n'
            '{link}'
        ),
    },
    CollectionTemplate.CATEGORY_OVERDUE: {
        'title': 'Cobrança de Título em Atraso',
        'body': (
            'Olá {cliente}, tudo bem?\n\n'
            'Lembrete referente à parcela {parcela} do borderô {bordero}.\n'
            '• Vencimento: {vencimento} ({dias_atraso} dia(s) em atraso)\n'
            '• Valor em aberto: {valor}\n'
            '{encargos}\n\n'
            '{pix}\n\n'
            'Você pode consultar sua Nota Promissória completa neste link seguro:\n'
            '{link}\n\n'
            'Podemos combinar a regularização hoje?'
        ),
    },
}


class CollectionTemplateService:
    """Renderização segura (sem str.format) de templates de cobrança por carteira."""

    @staticmethod
    def category_for_payment(payment: LoanPayment, reference_date: date | None = None) -> str:
        ref = reference_date or timezone.localdate()
        if payment.days_overdue(ref) > 0:
            return CollectionTemplate.CATEGORY_OVERDUE
        if payment.due_date == ref:
            return CollectionTemplate.CATEGORY_DUE_TODAY
        return CollectionTemplate.CATEGORY_PREVENTIVE

    @staticmethod
    def _build_pix_block(payment: LoanPayment, reference_date: date) -> str:
        if not payment.is_open or not payment.loan.company.has_pix_configured:
            return ''
        from .pix import PixChargeService

        pix_charge = PixChargeService.for_payment(
            payment,
            reference_date=reference_date,
            include_qr=False,
        )
        if pix_charge is None:
            return ''
        pix_amt_str = LoanPayment._fmt_brl(pix_charge.amount)
        return (
            f'Pagamento via PIX (R$ {pix_amt_str}):\n'
            f'• Chave ({pix_charge.key_type_label}): {pix_charge.key_display}\n'
            f'• PIX Copia e Cola:\n{pix_charge.payload}'
        )

    @classmethod
    def build_placeholder_context(
        cls,
        payment: LoanPayment,
        *,
        public_url: str = '',
        reference_date: date | None = None,
    ) -> dict[str, str]:
        ref = reference_date or timezone.localdate()
        days_late = payment.days_overdue(ref)
        suggested_fee = payment.pending_suggested_fee(ref) if days_late > 0 else Decimal('0.00')
        fee_text = (
            f'• Encargos estimados por atraso: R$ {LoanPayment._fmt_brl(suggested_fee)}'
            if suggested_fee > Decimal('0.00')
            else ''
        )
        return {
            'cliente': payment.loan.debtor.name,
            'valor': f'R$ {LoanPayment._fmt_brl(payment.remaining_amount)}',
            'vencimento': payment.due_date.strftime('%d/%m/%Y'),
            'parcela': f'{payment.installment_number} de {payment.loan.num_installments}',
            'bordero': payment.loan.display_code,
            'dias_atraso': str(days_late),
            'encargos': fee_text,
            'pix': cls._build_pix_block(payment, ref),
            'link': public_url or '',
        }

    @staticmethod
    def render_template_body(template_body: str, context: dict[str, str]) -> str:
        """Substitui apenas placeholders conhecidos sem risco de format-string injection."""
        rendered = PLACEHOLDER_RE.sub(
            lambda m: context[m.group(1)] if m.group(1) in context else m.group(0),
            template_body or '',
        )
        lines = [line.rstrip() for line in rendered.splitlines()]
        collapsed = '\n'.join(lines)
        collapsed = re.sub(r'\n{3,}', '\n\n', collapsed)
        return collapsed.strip()

    @classmethod
    def _render_builtin_message(
        cls,
        payment: LoanPayment,
        *,
        public_url: str = '',
        reference_date: date | None = None,
    ) -> str:
        ref = reference_date or timezone.localdate()
        due_str = payment.due_date.strftime('%d/%m/%Y')
        loan_date_str = payment.loan.loan_date.strftime('%d/%m/%Y')
        borrowed_str = LoanPayment._fmt_brl(payment.loan.amount_borrowed)
        amount_str = LoanPayment._fmt_brl(payment.remaining_amount)
        parcel_desc = (
            f'parcela {payment.installment_number} de {payment.loan.num_installments} '
            f'do seu empréstimo de R$ {borrowed_str} (feito em {loan_date_str})'
        )
        link_block = (
            '\n\nVocê pode consultar sua Nota Promissória completa neste link seguro:\n'
            f'{public_url}'
            if public_url
            else ''
        )
        pix_raw = cls._build_pix_block(payment, ref)
        pix_block = f'\n\n{pix_raw}' if pix_raw else ''
        days_late = payment.days_overdue(ref)

        if days_late > 0:
            suggested_fee = payment.pending_suggested_fee(ref)
            fee_note = (
                f'\n• Encargos estimados por atraso: R$ {LoanPayment._fmt_brl(suggested_fee)}'
                if suggested_fee > Decimal('0.00')
                else ''
            )
            return (
                f'Olá {payment.loan.debtor.name}, tudo bem?\n\n'
                f'Lembrete referente à {parcel_desc}.\n'
                f'• Vencimento: {due_str} ({days_late} dia(s) em atraso)\n'
                f'• Valor em aberto: R$ {amount_str}'
                f'{fee_note}'
                f'{pix_block}'
                f'{link_block}\n\n'
                'Podemos combinar a regularização hoje?'
            )
        if payment.due_date == ref:
            return (
                f'Olá {payment.loan.debtor.name}, tudo bem?\n\n'
                f'Lembrete amigável da {parcel_desc}, que vence hoje ({due_str}) '
                f'no valor de R$ {amount_str}.'
                f'{pix_block}'
                f'{link_block}'
            )
        return (
            f'Olá {payment.loan.debtor.name}, tudo bem?\n\n'
            f'Lembrete da {parcel_desc}, com vencimento em {due_str} '
            f'no valor de R$ {amount_str}.'
            f'{pix_block}'
            f'{link_block}'
        )

    @classmethod
    def render_for_payment(
        cls,
        payment: LoanPayment,
        *,
        public_url: str = '',
        reference_date: date | None = None,
        template_body: str | None = None,
        preloaded_templates: dict[tuple[int, str], str] | None = None,
    ) -> str:
        ref = reference_date or timezone.localdate()
        if template_body is not None:
            ctx = cls.build_placeholder_context(
                payment, public_url=public_url, reference_date=ref
            )
            return cls.render_template_body(template_body, ctx)

        category = cls.category_for_payment(payment, reference_date=ref)
        if preloaded_templates is not None:
            custom_body = preloaded_templates.get((payment.loan.company_id, category))
        else:
            custom_tpl = (
                CollectionTemplate.objects.filter(
                    company_id=payment.loan.company_id,
                    category=category,
                    is_active=True,
                )
                .only('body')
                .first()
            )
            custom_body = custom_tpl.body if custom_tpl is not None else None

        if custom_body and custom_body.strip():
            ctx = cls.build_placeholder_context(
                payment, public_url=public_url, reference_date=ref
            )
            return cls.render_template_body(custom_body, ctx)

        return cls._render_builtin_message(
            payment, public_url=public_url, reference_date=ref
        )

    @classmethod
    def get_templates_for_company(cls, company) -> list[dict]:
        existing = {
            tpl.category: tpl
            for tpl in CollectionTemplate.objects.filter(company=company).select_related(
                'updated_by'
            )
        }
        items: list[dict] = []
        for cat_code, cat_label in CollectionTemplate.CATEGORY_CHOICES:
            tpl = existing.get(cat_code)
            defaults = DEFAULT_COLLECTION_TEMPLATES[cat_code]
            items.append(
                {
                    'category': cat_code,
                    'category_label': cat_label,
                    'instance': tpl,
                    'is_customized': tpl is not None,
                    'is_active': tpl.is_active if tpl is not None else False,
                    'title': tpl.title if tpl is not None else defaults['title'],
                    'body': tpl.body if tpl is not None else defaults['body'],
                    'default_title': defaults['title'],
                    'default_body': defaults['body'],
                    'updated_at': tpl.updated_at if tpl is not None else None,
                    'updated_by': tpl.updated_by if tpl is not None else None,
                }
            )
        return items


class CollectionService:
    """Serviço transacional de registro de interações de cobrança e gestão de promessas (PTP)."""

    @classmethod
    @transaction.atomic
    def record_interaction(
        cls,
        *,
        company,
        debtor,
        payment: LoanPayment | None = None,
        channel: str = CollectionInteraction.CHANNEL_WHATSAPP,
        outcome: str = CollectionInteraction.OUTCOME_REMINDER_SENT,
        promised_date: date | None = None,
        promised_amount: Decimal | None = None,
        notes: str = '',
        reminder_stage: str = CollectionInteraction.STAGE_MANUAL,
        user=None,
    ) -> CollectionInteraction:
        if debtor is None or debtor.company_id != company.pk:
            raise ValidationError('O cliente informado não pertence à carteira ativa.')

        if payment is not None:
            if payment.loan.company_id != company.pk or payment.loan.debtor_id != debtor.pk:
                raise ValidationError(
                    'A nota promissória selecionada não pertence a este cliente/carteira.'
                )

        valid_channels = {code for code, _ in CollectionInteraction.CHANNEL_CHOICES}
        valid_outcomes = {code for code, _ in CollectionInteraction.OUTCOME_CHOICES}
        if channel not in valid_channels:
            raise ValidationError('Canal de contato inválido.')
        if outcome not in valid_outcomes:
            raise ValidationError('Resultado do contato inválido.')

        clean_notes = (notes or '').strip()
        clean_amount: Decimal | None = None
        if outcome == CollectionInteraction.OUTCOME_PROMISED:
            if promised_date is None:
                raise ValidationError(
                    'Informe a data prometida para registrar uma Promessa de Pagamento.'
                )
            if promised_amount is not None:
                clean_amount = Decimal(str(promised_amount)).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
                if clean_amount <= Decimal('0.00'):
                    raise ValidationError('O valor prometido deve ser maior que zero.')
        else:
            promised_date = None
            clean_amount = None

        now = timezone.now()
        target_payment = payment
        if outcome == CollectionInteraction.OUTCOME_PROMISED:
            from apps.customers.models import Debtor

            from ..models import Loan

            # Ordem canônica de locks: Loan -> LoanPayment -> Debtor (evita corrida/deadlock)
            if payment is not None:
                locked_loan = Loan.objects.select_for_update(no_key=True, of=('self',)).get(
                    pk=payment.loan_id,
                    company=company,
                )
                locked_payment = LoanPayment.objects.select_for_update(no_key=True).get(
                    pk=payment.pk,
                    loan=locked_loan,
                )
                locked_payment.loan = locked_loan
                Debtor.objects.select_for_update(no_key=True).filter(
                    pk=debtor.pk,
                    company=company,
                ).values_list('pk', flat=True).first()
                if (
                    locked_loan.status not in {Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE}
                    or not locked_payment.is_open
                ):
                    raise ValidationError(
                        'Não é possível registrar promessa de pagamento para uma nota '
                        'promissória já quitada ou cancelada.'
                    )
                target_payment = locked_payment
            else:
                Debtor.objects.select_for_update(no_key=True).filter(
                    pk=debtor.pk,
                    company=company,
                ).values_list('pk', flat=True).first()

            prior_qs = CollectionInteraction.objects.filter(
                company=company,
                debtor=debtor,
                outcome=CollectionInteraction.OUTCOME_PROMISED,
                promise_resolved_at__isnull=True,
            )
            if target_payment is not None:
                prior_qs = prior_qs.filter(payment=target_payment)
            else:
                prior_qs = prior_qs.filter(payment__isnull=True)
            prior_qs.update(
                promise_resolved_at=now,
                promise_resolution=CollectionInteraction.RESOLUTION_SUPERSEDED,
            )

        interaction = CollectionInteraction.objects.create(
            company=company,
            debtor=debtor,
            payment=target_payment,
            channel=channel,
            outcome=outcome,
            promised_date=promised_date,
            promised_amount=clean_amount,
            reminder_stage=(reminder_stage or '')[:20],
            notes=clean_notes,
            created_by=user if (user and getattr(user, 'is_authenticated', False)) else None,
        )
        invalidate_company_caches(company.pk)
        return interaction

    @classmethod
    def record_whatsapp_click(
        cls,
        *,
        company,
        payment: LoanPayment,
        user=None,
    ) -> CollectionInteraction:
        """Registra automaticamente o disparo de cobrança via WhatsApp na timeline."""
        ref = timezone.localdate()
        days_late = payment.days_overdue(ref)
        if days_late > 0:
            note = (
                f'Cobrança WhatsApp enviada para {payment.display_code} '
                f'({days_late} dia(s) em atraso • saldo R$ '
                f'{LoanPayment._fmt_brl(payment.remaining_amount)}).'
            )
        elif payment.due_date == ref:
            note = (
                f'Lembrete WhatsApp enviado para {payment.display_code} '
                f'(vence hoje • R$ {LoanPayment._fmt_brl(payment.remaining_amount)}).'
            )
        else:
            note = (
                f'Lembrete preventivo WhatsApp enviado para {payment.display_code} '
                f'(vence em {payment.due_date.strftime("%d/%m/%Y")} • '
                f'R$ {LoanPayment._fmt_brl(payment.remaining_amount)}).'
            )
        return cls.record_interaction(
            company=company,
            debtor=payment.loan.debtor,
            payment=payment,
            channel=CollectionInteraction.CHANNEL_WHATSAPP,
            outcome=CollectionInteraction.OUTCOME_REMINDER_SENT,
            notes=note,
            reminder_stage=CollectionInteraction.STAGE_WHATSAPP_CLICK,
            user=user,
        )

    @classmethod
    @transaction.atomic
    def resolve_promise(
        cls,
        *,
        company,
        interaction: CollectionInteraction,
        resolution: str,
        user=None,
    ) -> CollectionInteraction:
        locked = CollectionInteraction.objects.select_for_update(no_key=True).get(
            pk=interaction.pk,
            company=company,
        )
        if locked.outcome != CollectionInteraction.OUTCOME_PROMISED:
            raise ValidationError('Esta interação não é uma promessa de pagamento.')
        if locked.promise_resolved_at is not None:
            raise ValidationError('Esta promessa de pagamento já foi encerrada.')
        if resolution not in {
            CollectionInteraction.RESOLUTION_FULFILLED,
            CollectionInteraction.RESOLUTION_CANCELLED,
        }:
            raise ValidationError('Resolução inválida para promessa de pagamento.')

        locked.promise_resolved_at = timezone.now()
        locked.promise_resolution = resolution
        locked.save(update_fields=['promise_resolved_at', 'promise_resolution'])
        invalidate_company_caches(company.pk)
        return locked

    @classmethod
    def close_open_promises_for_payments(
        cls,
        payment_ids: list[int] | tuple[int, ...],
        *,
        resolution: str = CollectionInteraction.RESOLUTION_FULFILLED,
    ) -> int:
        """Encerra automaticamente promessas abertas quando promissórias são quitadas/canceladas."""
        if not payment_ids:
            return 0
        return CollectionInteraction.objects.filter(
            payment_id__in=payment_ids,
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promise_resolved_at__isnull=True,
        ).update(
            promise_resolved_at=timezone.now(),
            promise_resolution=resolution,
        )


@dataclass(frozen=True)
class DailyCollectionQueue:
    reference_date: date
    promises_due_or_broken: list[CollectionInteraction]
    overdue_no_contact: list[LoanPayment]
    due_today: list[LoanPayment]
    preventive_d2: list[LoanPayment]
    scheduled_promises: list[CollectionInteraction]
    broken_promises_count: int
    promises_due_today_count: int
    overdue_no_contact_count: int
    due_today_count: int
    preventive_d2_count: int
    scheduled_promises_count: int
    total_actionable_count: int
    total_actionable_amount: Decimal


class CollectionQueueService:
    """Central de Cobrança do Dia: fila priorizada sem N+1 e isolada por carteira."""

    STALE_OVERDUE_DAYS = 3
    PREVENTIVE_WINDOW_DAYS = 2

    @classmethod
    def build_daily_queue(
        cls,
        company,
        *,
        reference_date: date | None = None,
        search: str = '',
    ) -> DailyCollectionQueue:
        ref = reference_date or timezone.localdate()
        now = timezone.now()
        stale_cutoff = now - timedelta(days=cls.STALE_OVERDUE_DAYS)
        preventive_end = ref + timedelta(days=cls.PREVENTIVE_WINDOW_DAYS)
        clean_search = (search or '').strip()

        # 1) Promessas de Pagamento (vencendo hoje ou quebradas + agendadas futuras)
        promises_base = (
            CollectionInteraction.objects.filter(company=company)
            .open_promises()
            .select_related('debtor', 'payment', 'payment__loan', 'created_by')
        )
        if clean_search:
            promises_base = promises_base.filter(
                Q(debtor__name__icontains=clean_search)
                | Q(payment__promissory_code__icontains=clean_search)
                | Q(payment__loan__code__icontains=clean_search)
                | Q(notes__icontains=clean_search)
            )

        promises_due_or_broken = list(
            promises_base.filter(promised_date__lte=ref).order_by('promised_date', 'id')
        )
        scheduled_promises = list(
            promises_base.filter(promised_date__gt=ref).order_by('promised_date', 'id')[:50]
        )

        # Subquery: existe promessa aberta para esta promissória?
        open_promise_for_payment = CollectionInteraction.objects.filter(
            company=company,
            payment_id=OuterRef('pk'),
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date__isnull=False,
            promise_resolved_at__isnull=True,
        )
        # Subquery: último contato registrado para esta promissória ou no nível geral do cliente
        last_contact_for_payment = (
            CollectionInteraction.objects.filter(company=company)
            .filter(
                Q(payment_id=OuterRef('pk'))
                | Q(debtor_id=OuterRef('loan__debtor_id'), payment__isnull=True)
            )
            .order_by('-created_at', '-id')
            .values('created_at')[:1]
        )
        base_payments = (
            LoanPayment.objects.filter(loan__company=company)
            .open_for_active_loans()
            .select_related('loan', 'loan__debtor')
            .annotate(
                has_open_promise=Exists(open_promise_for_payment),
                last_contact_at=Subquery(
                    last_contact_for_payment,
                    output_field=DateTimeField(),
                ),
            )
        )
        if clean_search:
            base_payments = base_payments.filter(
                Q(loan__debtor__name__icontains=clean_search)
                | Q(promissory_code__icontains=clean_search)
                | Q(loan__code__icontains=clean_search)
            )

        # 2) Atrasados sem contato há > 3 dias (e sem promessa aberta)
        overdue_no_contact = list(
            base_payments.filter(
                has_open_promise=False,
            )
            .filter(Q(status=LoanPayment.STATUS_OVERDUE) | Q(due_date__lt=ref))
            .filter(Q(last_contact_at__isnull=True) | Q(last_contact_at__lt=stale_cutoff))
            .order_by('due_date', 'id')
        )

        # 3) Vencem hoje (D0) sem promessa aberta (exclui status=overdue para evitar duplicidade)
        due_today = list(
            base_payments.filter(
                has_open_promise=False,
                status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
                due_date=ref,
            ).order_by('loan__debtor__name', 'id')
        )

        # 4) Preventivo próximos 2 dias sem promessa aberta
        preventive_d2 = list(
            base_payments.filter(
                has_open_promise=False,
                status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
                due_date__gt=ref,
                due_date__lte=preventive_end,
            ).order_by('due_date', 'loan__debtor__name', 'id')
        )

        broken_count = sum(1 for item in promises_due_or_broken if item.promised_date < ref)
        due_today_ptp_count = len(promises_due_or_broken) - broken_count

        total_amount = Decimal('0.00')
        seen_payment_ids: set[int] = set()
        for ptp in promises_due_or_broken:
            if ptp.payment_id is not None:
                seen_payment_ids.add(ptp.payment_id)
                total_amount += ptp.promised_amount or ptp.payment.remaining_amount
            elif ptp.promised_amount:
                total_amount += ptp.promised_amount

        for bucket in (overdue_no_contact, due_today, preventive_d2):
            for pay in bucket:
                if pay.pk not in seen_payment_ids:
                    seen_payment_ids.add(pay.pk)
                    total_amount += pay.remaining_amount

        total_actionable = (
            len(promises_due_or_broken)
            + len(overdue_no_contact)
            + len(due_today)
            + len(preventive_d2)
        )

        return DailyCollectionQueue(
            reference_date=ref,
            promises_due_or_broken=promises_due_or_broken,
            overdue_no_contact=overdue_no_contact,
            due_today=due_today,
            preventive_d2=preventive_d2,
            scheduled_promises=scheduled_promises,
            broken_promises_count=broken_count,
            promises_due_today_count=due_today_ptp_count,
            overdue_no_contact_count=len(overdue_no_contact),
            due_today_count=len(due_today),
            preventive_d2_count=len(preventive_d2),
            scheduled_promises_count=len(scheduled_promises),
            total_actionable_count=total_actionable,
            total_actionable_amount=total_amount.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        )
