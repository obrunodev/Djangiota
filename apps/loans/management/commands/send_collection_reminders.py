from datetime import date, timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.loans.models import CollectionInteraction, CollectionTemplate, LoanPayment
from apps.loans.services.collections import CollectionService, CollectionTemplateService
from apps.users.models import Company

STAGE_SPECS: dict[str, tuple[str, int, str]] = {
    'd-3': (CollectionInteraction.STAGE_D_MINUS_3, 3, 'Preventivo D-3'),
    'd0': (CollectionInteraction.STAGE_D0, 0, 'Vencimento Hoje D0'),
    'd+3': (CollectionInteraction.STAGE_D_PLUS_3, -3, 'Atraso D+3'),
}


class Command(BaseCommand):
    help = (
        'Processa a régua automática de lembretes de cobrança (D-3, D0 e D+3), '
        'registrando interações idempotentes na timeline e opcionalmente enviando e-mails.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--date',
            type=str,
            default=None,
            help='Data de referência YYYY-MM-DD (padrão: data local atual).',
        )
        parser.add_argument(
            '--company-id',
            type=int,
            default=None,
            help='Restringe o processamento a uma empresa/carteira específica.',
        )
        parser.add_argument(
            '--stages',
            type=str,
            default='d-3,d0,d+3',
            help='Lista separada por vírgula dos estágios a executar: d-3,d0,d+3.',
        )
        parser.add_argument(
            '--base-url',
            type=str,
            default='',
            help=(
                'URL base absoluta para montar o placeholder {link} '
                '(ex.: https://app.seudominio.com).'
            ),
        )
        parser.add_argument(
            '--send-email',
            action='store_true',
            help='Dispara e-mail real via EMAIL_BACKEND do Django quando o sacado tiver e-mail.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Simula o processamento sem gravar interações nem disparar envios.',
        )

    def handle(self, *args, **options):
        raw_date = options['date']
        if raw_date:
            try:
                ref_date = date.fromisoformat(raw_date)
            except ValueError as exc:
                raise CommandError(f'Data inválida "{raw_date}". Use YYYY-MM-DD.') from exc
        else:
            ref_date = timezone.localdate()

        raw_stages = list(
            dict.fromkeys(
                s.strip().lower() for s in (options['stages'] or '').split(',') if s.strip()
            )
        )
        invalid_stages = [s for s in raw_stages if s not in STAGE_SPECS]
        if not raw_stages or invalid_stages:
            raise CommandError(
                f'Estágio(s) inválido(s): {", ".join(invalid_stages) or "vazio"}. '
                f'Opções válidas: {", ".join(STAGE_SPECS.keys())}.'
            )

        company_id = options['company_id']
        if company_id is not None and not Company.objects.filter(pk=company_id).exists():
            raise CommandError(f'Empresa #{company_id} não encontrada.')

        base_url = (options['base_url'] or '').rstrip('/')
        send_email_flag = bool(options['send_email'])
        dry_run = bool(options['dry_run'])

        tpl_qs = CollectionTemplate.objects.filter(is_active=True).only(
            'company_id', 'category', 'body'
        )
        if company_id is not None:
            tpl_qs = tpl_qs.filter(company_id=company_id)
        preloaded_templates = {
            (tpl.company_id, tpl.category): tpl.body for tpl in tpl_qs
        }

        total_queued = 0
        total_skipped = 0
        total_emailed = 0

        for stage_key in raw_stages:
            stage_code, due_offset, stage_label = STAGE_SPECS[stage_key]
            target_due_date = ref_date + timedelta(days=due_offset)

            payments_qs = (
                LoanPayment.objects.open_for_active_loans()
                .filter(due_date=target_due_date)
                .select_related('loan', 'loan__company', 'loan__debtor')
                .order_by('loan__company_id', 'due_date', 'id')
            )
            if company_id is not None:
                payments_qs = payments_qs.filter(loan__company_id=company_id)

            payments = list(payments_qs)
            payment_ids = [p.pk for p in payments]
            already_sent_ids = (
                set(
                    CollectionInteraction.objects.filter(
                        payment_id__in=payment_ids,
                        reminder_stage=stage_code,
                    ).values_list('payment_id', flat=True)
                )
                if payment_ids
                else set()
            )

            stage_queued = 0
            stage_skipped = 0

            for payment in payments:
                if payment.pk in already_sent_ids:
                    stage_skipped += 1
                    total_skipped += 1
                    continue

                public_path = reverse('public-promissory-view', args=(payment.public_token,))
                public_url = f'{base_url}{public_path}' if base_url else public_path
                rendered_msg = CollectionTemplateService.render_for_payment(
                    payment,
                    public_url=public_url,
                    reference_date=ref_date,
                    preloaded_templates=preloaded_templates,
                )

                debtor = payment.loan.debtor
                if send_email_flag and debtor.email:
                    channel = CollectionInteraction.CHANNEL_EMAIL
                elif debtor.whatsapp:
                    channel = CollectionInteraction.CHANNEL_WHATSAPP
                elif debtor.email:
                    channel = CollectionInteraction.CHANNEL_EMAIL
                else:
                    channel = CollectionInteraction.CHANNEL_OTHER

                if dry_run:
                    stage_queued += 1
                    total_queued += 1
                    self.stdout.write(
                        f'[DRY-RUN][{stage_label}] {payment.loan.company.name} | '
                        f'{debtor.name} | {payment.display_code} | canal={channel}'
                    )
                    continue

                with transaction.atomic():
                    locked_payment = (
                        LoanPayment.objects.select_for_update(no_key=True)
                        .filter(pk=payment.pk)
                        .first()
                    )
                    if locked_payment is None or not locked_payment.is_open:
                        stage_skipped += 1
                        total_skipped += 1
                        continue
                    if CollectionInteraction.objects.filter(
                        payment_id=payment.pk,
                        reminder_stage=stage_code,
                    ).exists():
                        stage_skipped += 1
                        total_skipped += 1
                        continue

                    email_sent = False
                    if send_email_flag and debtor.email:
                        subject = (
                            f'{payment.loan.company.name} — {stage_label} '
                            f'({payment.display_code})'
                        )
                        try:
                            sent = send_mail(
                                subject=subject,
                                message=rendered_msg,
                                from_email=getattr(
                                    settings, 'DEFAULT_FROM_EMAIL', 'noreply@djangiota.local'
                                ),
                                recipient_list=[debtor.email],
                                fail_silently=False,
                            )
                            email_sent = bool(sent)
                        except Exception as exc:
                            self.stderr.write(
                                self.style.WARNING(
                                    f'Falha ao enviar e-mail para {debtor.email} '
                                    f'({payment.display_code}): {exc}'
                                )
                            )
                            continue
                        if not email_sent:
                            self.stderr.write(
                                self.style.WARNING(
                                    f'E-mail não entregue (retorno 0) para {debtor.email} '
                                    f'({payment.display_code}); será tentado novamente.'
                                )
                            )
                            continue
                        total_emailed += 1

                    note_prefix = (
                        f'Régua automática ({stage_label} • e-mail enviado):'
                        if email_sent
                        else f'Régua automática ({stage_label} • lembrete preparado):'
                    )
                    CollectionService.record_interaction(
                        company=payment.loan.company,
                        debtor=debtor,
                        payment=payment,
                        channel=channel,
                        outcome=CollectionInteraction.OUTCOME_REMINDER_SENT,
                        notes=f'{note_prefix}\n{rendered_msg[:600]}',
                        reminder_stage=stage_code,
                        user=None,
                    )
                    stage_queued += 1
                    total_queued += 1

            self.stdout.write(
                f'[{stage_label}] vencimento={target_due_date.isoformat()} '
                f'processados={stage_queued} ignorados_duplicados={stage_skipped}'
            )

        mode_label = 'DRY-RUN concluído' if dry_run else 'Régua de cobrança concluída'
        self.stdout.write(
            self.style.SUCCESS(
                f'{mode_label} ({ref_date.isoformat()}): '
                f'{total_queued} lembrete(s), {total_skipped} já processado(s), '
                f'{total_emailed} e-mail(s) disparado(s).'
            )
        )
