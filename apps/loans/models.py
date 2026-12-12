import secrets
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import models
from django.db.models import DecimalField, F, Q, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from apps.customers.validators import (
    build_whatsapp_url,
    format_cpf_cnpj,
    format_phone_br,
    mask_cpf_cnpj,
    normalize_digits,
    validate_cpf_cnpj,
)

from .services.calculator import BorderoCalculatorService
from .validators import payment_proof_upload_to, validate_proof_file


def generate_public_token() -> str:
    return secrets.token_urlsafe(24)


class Loan(models.Model):
    """Borderô de Operação de Crédito (inclui fase inicial de Pedido Pendente)."""

    STATUS_PENDING_APPROVAL = 'pending_approval'
    STATUS_ACTIVE = 'active'
    STATUS_OVERDUE = 'overdue'
    STATUS_PAID = 'paid'
    STATUS_RENEGOTIATED = 'renegotiated'
    STATUS_REJECTED = 'rejected'
    STATUS_CANCELLED = 'cancelled'

    STATUS_CHOICES = [
        (STATUS_PENDING_APPROVAL, 'Pedido Pendente'),
        (STATUS_ACTIVE, 'Em Aberto'),
        (STATUS_OVERDUE, 'Em Atraso'),
        (STATUS_PAID, 'Quitado'),
        (STATUS_RENEGOTIATED, 'Renegociado'),
        (STATUS_REJECTED, 'Recusado'),
        (STATUS_CANCELLED, 'Cancelado'),
    ]

    ORIGIN_NEW = 'new'
    ORIGIN_RENEGOTIATION = 'renegotiation'

    ORIGIN_TYPE_CHOICES = [
        (ORIGIN_NEW, 'Originação Nova'),
        (ORIGIN_RENEGOTIATION, 'Renegociação / Acordo'),
    ]

    INTEREST_SIMPLE_MONTHLY = 'simple_monthly'
    INTEREST_FIXED_PERCENT = 'fixed_percent'
    INTEREST_PRICE = 'price'
    INTEREST_SAC = 'sac'
    INTEREST_COMPOUND_MONTHLY = 'compound_monthly'

    INTEREST_TYPE_CHOICES = [
        (INTEREST_SIMPLE_MONTHLY, 'Juros Simples Mensal (% a.m.)'),
        (INTEREST_FIXED_PERCENT, 'Percentual Fixo sobre o Capital (%)'),
        (INTEREST_PRICE, 'Tabela Price (Parcelas fixas — amortização crescente)'),
        (INTEREST_SAC, 'Sistema SAC (Amortização constante — parcelas decrescentes)'),
        (INTEREST_COMPOUND_MONTHLY, 'Juros Compostos Mensal (% a.m.)'),
    ]

    FREQ_MONTHLY = 'monthly'
    FREQ_BIWEEKLY = 'biweekly'
    FREQ_WEEKLY = 'weekly'
    FREQ_SINGLE = 'single'

    FREQUENCY_CHOICES = [
        (FREQ_MONTHLY, 'Mensal'),
        (FREQ_BIWEEKLY, 'Quinzenal (15 dias)'),
        (FREQ_WEEKLY, 'Semanal (7 dias)'),
        (FREQ_SINGLE, 'Parcela Única'),
    ]

    debtor = models.ForeignKey(
        'customers.Debtor',
        on_delete=models.RESTRICT,
        related_name='loans',
        verbose_name='Cliente (Sacado)',
    )
    company = models.ForeignKey(
        'users.Company',
        on_delete=models.CASCADE,
        related_name='loans',
        verbose_name='Empresa / Carteira',
    )

    code = models.CharField(
        'Código do Borderô',
        max_length=32,
        blank=True,
        default='',
        help_text='Numeração sequencial formal gerada na emissão do borderô (ex.: BRD-2026-0001).',
    )
    public_token = models.CharField(
        'Token do portal público',
        max_length=64,
        unique=True,
        default=generate_public_token,
        editable=False,
        help_text=(
            'Token criptográfico de 192 bits para acesso seguro do sacado ao carnê completo.'
        ),
    )

    # Informações básicas da operação
    amount_borrowed = models.DecimalField(
        'Valor principal emprestado',
        max_digits=10,
        decimal_places=2,
        help_text='Valor inicial emprestado',
    )
    loan_date = models.DateField(
        'Data da operação',
        default=timezone.localdate,
        help_text='Data de liberação / emissão do borderô',
    )
    due_date = models.DateField(
        'Vencimento final',
        help_text='Data prevista para quitação da última nota promissória',
    )

    # Configuração de juros e bonificação
    interest_type = models.CharField(
        'Modalidade de juros',
        max_length=20,
        choices=INTEREST_TYPE_CHOICES,
        default=INTEREST_SIMPLE_MONTHLY,
    )
    interest_rate = models.DecimalField(
        'Taxa de juros base (%)',
        max_digits=5,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Taxa base em percentual (ex.: 5.00 para 5%)',
    )
    bonus_discount_rate = models.DecimalField(
        'Desconto bonificação (%)',
        max_digits=5,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Desconto de juros aplicado por bom pagamento/rating',
    )
    effective_interest_rate = models.DecimalField(
        'Taxa efetiva aplicada (%)',
        max_digits=5,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Taxa líquida após eventual bonificação',
    )
    bonus_rule_label = models.CharField(
        'Regra de bonificação aplicada',
        max_length=120,
        blank=True,
        default='',
    )
    late_fee_percent = models.DecimalField(
        'Multa por atraso (%)',
        max_digits=5,
        decimal_places=2,
        default=Decimal('2.00'),
        help_text='Percentual de multa sobre parcela em atraso',
    )
    daily_interest_percent = models.DecimalField(
        'Juros de mora diário (%)',
        max_digits=5,
        decimal_places=3,
        default=Decimal('0.033'),
        help_text='Percentual de mora por dia de atraso (ex.: 0.033% = ~1% a.m.)',
    )

    # Configuração de parcelamento / promissórias
    installment_frequency = models.CharField(
        'Periodicidade',
        max_length=16,
        choices=FREQUENCY_CHOICES,
        default=FREQ_MONTHLY,
    )
    num_installments = models.IntegerField(
        'Qtd. de Notas Promissórias',
        default=1,
        help_text='Número de parcelas / notas promissórias',
    )
    first_payment_date = models.DateField(
        '1º Vencimento',
        help_text='Data de vencimento da primeira nota promissória',
    )

    # Campos calculados
    final_amount = models.DecimalField(
        'Valor total do Borderô',
        max_digits=10,
        decimal_places=2,
        editable=False,
        help_text='Valor final com juros',
    )
    installment_amount = models.DecimalField(
        'Valor base da promissória',
        max_digits=10,
        decimal_places=2,
        editable=False,
        help_text='Valor base de cada nota promissória',
    )
    total_interest = models.DecimalField(
        'Total de juros',
        max_digits=10,
        decimal_places=2,
        editable=False,
        help_text='Total de juros da operação',
    )

    # Status, análise de pedido e observações
    status = models.CharField(
        'Status',
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
    )
    purpose = models.CharField(
        'Finalidade do crédito',
        max_length=200,
        blank=True,
        default='',
    )
    notes = models.TextField(
        'Observações',
        blank=True,
        help_text='Notas adicionais sobre a operação',
    )
    requested_at = models.DateTimeField(default=timezone.now)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reviewed_loans',
        verbose_name='Analisado por',
    )
    rejection_reason = models.TextField('Motivo da recusa', blank=True, default='')
    cancellation_reason = models.TextField('Motivo do cancelamento', blank=True, default='')
    cancelled_at = models.DateTimeField('Cancelado em', null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='cancelled_loans',
        verbose_name='Cancelado por',
    )

    # Origem, rastreabilidade de renegociação e sinal/entrada do acordo
    origin_type = models.CharField(
        'Origem da operação',
        max_length=20,
        choices=ORIGIN_TYPE_CHOICES,
        default=ORIGIN_NEW,
    )
    parent_loan = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='renegotiations',
        verbose_name='Borderô original',
        help_text='Contrato original que deu origem a esta renegociação/acordo.',
    )
    entry_amount = models.DecimalField(
        'Entrada / Sinal no acordo',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Valor pago como entrada no ato da renegociação.',
    )
    renegotiated_at = models.DateTimeField('Renegociado em', null=True, blank=True)
    renegotiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='renegotiated_loans',
        verbose_name='Renegociado por',
    )
    renegotiation_notes = models.TextField(
        'Termos / Motivo da renegociação',
        blank=True,
        default='',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-loan_date', '-created_at']
        verbose_name = 'Borderô'
        verbose_name_plural = 'Borderôs'
        constraints = [
            models.UniqueConstraint(
                fields=['company', 'code'],
                condition=~Q(code=''),
                name='unique_bordero_code_per_company',
            )
        ]
        indexes = [
            models.Index(fields=['company', 'status'], name='loan_company_status_idx'),
            models.Index(fields=['company', '-loan_date'], name='loan_company_loan_date_idx'),
            models.Index(fields=['company', 'debtor'], name='loan_company_debtor_idx'),
            models.Index(fields=['company', 'origin_type'], name='loan_company_origin_idx'),
        ]

    @property
    def display_code(self) -> str:
        if self.code:
            return self.code
        if self.status == self.STATUS_PENDING_APPROVAL:
            return f'PED-{self.pk}' if self.pk else 'Novo Pedido'
        return f'BRD-#{self.pk}' if self.pk else 'Novo Borderô'

    @property
    def is_proposal(self) -> bool:
        return self.status == self.STATUS_PENDING_APPROVAL

    @property
    def has_paid_installments(self) -> bool:
        return self.payments.filter(
            Q(status__in=[LoanPayment.STATUS_PAID, LoanPayment.STATUS_PARTIALLY_PAID])
            | Q(paid_amount__gt=Decimal('0.00'))
        ).exists()

    @property
    def is_renegotiation(self) -> bool:
        return self.origin_type == self.ORIGIN_RENEGOTIATION or self.parent_loan_id is not None

    @property
    def can_be_cancelled(self) -> bool:
        return self.status in {self.STATUS_ACTIVE, self.STATUS_OVERDUE}

    @property
    def can_be_renegotiated(self) -> bool:
        return self.status in {self.STATUS_ACTIVE, self.STATUS_OVERDUE}

    @property
    def can_early_payoff(self) -> bool:
        return self.status in {self.STATUS_ACTIVE, self.STATUS_OVERDUE}

    @property
    def can_access_public_portal(self) -> bool:
        return self.status in {
            self.STATUS_ACTIVE,
            self.STATUS_OVERDUE,
            self.STATUS_PAID,
            self.STATUS_RENEGOTIATED,
        }

    @property
    def guarantor_info(self):
        try:
            guarantor = self.guarantor
        except LoanGuarantor.DoesNotExist:
            return None
        return guarantor if guarantor.has_any_data else None

    def rotate_public_token(self) -> str:
        """Revoga o link anterior do portal do contrato e gera um novo token criptográfico."""
        self.public_token = generate_public_token()
        self.save(update_fields=['public_token', 'updated_at'])
        return self.public_token

    def build_whatsapp_portal_url(self, *, public_url: str) -> str:
        """Monta link WhatsApp com acesso ao Portal do Sacado (carnê completo do borderô)."""
        if not self.debtor.whatsapp:
            return ''
        lines = [
            f'Olá, {self.debtor.name}! 👋',
            f'Segue o acesso ao carnê digital completo do contrato *{self.display_code}*:',
            f'🔗 {public_url}',
            'Por lá você acompanha todas as parcelas, baixa recibos e copia o PIX Copia e Cola '
            'com segurança.',
        ]
        return build_whatsapp_url(self.debtor.whatsapp, message='\n\n'.join(lines))

    @property
    def can_be_deleted(self) -> bool:
        return (
            self.status not in {self.STATUS_PAID, self.STATUS_RENEGOTIATED}
            and not self.is_renegotiation
            and not self.has_paid_installments
            and not self.renegotiations.exists()
        )

    @property
    def remaining_amount(self) -> Decimal:
        if self.status in {
            self.STATUS_PAID,
            self.STATUS_CANCELLED,
            self.STATUS_REJECTED,
            self.STATUS_RENEGOTIATED,
        }:
            return Decimal('0.00')
        if self.status == self.STATUS_PENDING_APPROVAL:
            return self.final_amount
        total = (
            self.payments.open_for_active_loans().aggregate(
                total=Sum(LoanPaymentQuerySet.remaining_amount_expression())
            )['total']
            or Decimal('0.00')
        )
        return max(Decimal('0.00'), total).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @property
    def overdue_installments_count(self) -> int:
        if self.status not in {self.STATUS_ACTIVE, self.STATUS_OVERDUE}:
            return 0
        return self.payments.overdue().count()

    def __str__(self):
        return f'{self.display_code} — {self.debtor.name} (R$ {self.amount_borrowed})'

    def save(self, *args, skip_recalculate: bool = False, **kwargs):
        """Mantém os campos financeiros sempre consistentes antes de persistir."""
        if not skip_recalculate and not kwargs.get('update_fields'):
            self.calculate_interest_and_installments()
        super().save(*args, **kwargs)

    def calculate_interest_and_installments(self):
        result = BorderoCalculatorService.calculate(
            amount_borrowed=self.amount_borrowed,
            base_interest_rate=self.interest_rate,
            bonus_discount_rate=self.bonus_discount_rate,
            num_installments=self.num_installments,
            loan_date=self.loan_date,
            first_payment_date=self.first_payment_date,
            interest_type=self.interest_type,
            installment_frequency=self.installment_frequency,
        )
        self.num_installments = result.num_installments
        self.effective_interest_rate = result.effective_interest_rate
        self.total_interest = result.total_interest
        self.final_amount = result.final_amount
        self.installment_amount = result.installment_amount
        self.due_date = result.due_date
        return result

    def get_paid_amount(self) -> Decimal:
        """Retorna o total efetivamente recebido em todas as promissórias deste borderô."""
        total = self.payments.filter(paid_amount__isnull=False).aggregate(
            total=Sum('paid_amount')
        )['total']
        return total or Decimal('0.00')

    def get_remaining_amount(self) -> Decimal:
        return self.remaining_amount

    def get_paid_installments(self) -> int:
        return self.payments.filter(status='paid').count()

    def get_pending_installments(self) -> int:
        return self.payments.filter(status__in=['pending', 'overdue', 'partially_paid']).count()


class LoanPaymentQuerySet(models.QuerySet):
    """QuerySet canônico de Notas Promissórias para filtros de aberto/atraso e saldo."""

    @staticmethod
    def remaining_amount_expression():
        return Greatest(
            F('amount')
            + F('late_fee_amount')
            - F('discount_amount')
            - Coalesce(F('paid_amount'), Value(Decimal('0.00'))),
            Value(Decimal('0.00')),
            output_field=DecimalField(max_digits=12, decimal_places=2),
        )

    def open_for_active_loans(self):
        return self.filter(
            loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE],
            status__in=[
                LoanPayment.STATUS_PENDING,
                LoanPayment.STATUS_OVERDUE,
                LoanPayment.STATUS_PARTIALLY_PAID,
            ],
        )

    def overdue(self, reference_date=None):
        ref = reference_date or timezone.localdate()
        return self.filter(
            loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE],
        ).filter(
            Q(status=LoanPayment.STATUS_OVERDUE)
            | Q(
                status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
                due_date__lt=ref,
            )
        )


class LoanPayment(models.Model):
    """Nota Promissória vinculada a um Borderô de Operação."""

    STATUS_PENDING = 'pending'
    STATUS_OVERDUE = 'overdue'
    STATUS_PARTIALLY_PAID = 'partially_paid'
    STATUS_PAID = 'paid'
    STATUS_CANCELLED = 'cancelled'

    STATUS_CHOICES = [
        (STATUS_PENDING, 'A Vencer'),
        (STATUS_OVERDUE, 'Vencida'),
        (STATUS_PARTIALLY_PAID, 'Paga Parcialmente'),
        (STATUS_PAID, 'Quitada'),
        (STATUS_CANCELLED, 'Cancelada'),
    ]

    METHOD_PIX = 'pix'
    METHOD_CASH = 'cash'
    METHOD_TRANSFER = 'transfer'
    METHOD_BOLETO = 'boleto'
    METHOD_OTHER = 'other'

    PAYMENT_METHOD_CHOICES = [
        (METHOD_PIX, 'PIX'),
        (METHOD_CASH, 'Dinheiro'),
        (METHOD_TRANSFER, 'Transferência'),
        (METHOD_BOLETO, 'Boleto'),
        (METHOD_OTHER, 'Outro'),
    ]

    loan = models.ForeignKey(
        Loan,
        on_delete=models.CASCADE,
        related_name='payments',
        verbose_name='Borderô',
    )

    promissory_code = models.CharField(
        'Código da Nota Promissória',
        max_length=40,
        blank=True,
        default='',
        help_text='Identificador formal da promissória (ex.: NP-2026-0001-01/03).',
    )
    public_token = models.CharField(
        'Token de acesso público',
        max_length=64,
        unique=True,
        default=generate_public_token,
        editable=False,
        help_text='Token criptográfico não enumerável para envio seguro ao cliente.',
    )
    installment_number = models.IntegerField(
        'Nº da Parcela',
        help_text='Número sequencial da nota promissória (1, 2, 3...)',
    )
    amount = models.DecimalField(
        'Valor nominal',
        max_digits=10,
        decimal_places=2,
        help_text='Valor nominal da nota promissória',
    )
    principal_part = models.DecimalField(
        'Amortização do principal',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Parcela de amortização do capital principal nesta nota promissória',
    )
    interest_part = models.DecimalField(
        'Parcela de juros',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Parcela de juros embutida nesta nota promissória',
    )
    remaining_balance = models.DecimalField(
        'Saldo devedor após parcela',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Saldo principal remanescente após o pagamento desta parcela',
    )
    due_date = models.DateField(
        'Vencimento',
        help_text='Data prevista para quitação',
    )

    # Status e quitação
    status = models.CharField(
        'Status',
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
    )
    paid_date = models.DateField(
        'Data do pagamento',
        null=True,
        blank=True,
        help_text='Data em que foi efetivamente quitada',
    )
    paid_amount = models.DecimalField(
        'Valor pago',
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Valor acumulado efetivamente pago',
    )
    late_fee_amount = models.DecimalField(
        'Multa / Mora aplicada',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    discount_amount = models.DecimalField(
        'Desconto concedido',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    payment_method = models.CharField(
        'Forma de pagamento',
        max_length=20,
        choices=PAYMENT_METHOD_CHOICES,
        blank=True,
        default='',
    )

    notes = models.TextField(
        'Observações',
        blank=True,
        help_text='Notas sobre o recebimento',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = LoanPaymentQuerySet.as_manager()

    class Meta:
        ordering = ['due_date', 'loan', 'installment_number']
        unique_together = ('loan', 'installment_number')
        verbose_name = 'Nota Promissória'
        verbose_name_plural = 'Notas Promissórias'
        indexes = [
            models.Index(fields=['status', 'due_date'], name='lp_status_due_date_idx'),
            models.Index(fields=['loan', 'status'], name='lp_loan_status_idx'),
            models.Index(fields=['paid_date'], name='lp_paid_date_idx'),
            models.Index(fields=['due_date'], name='lp_due_date_idx'),
        ]

    @property
    def display_code(self) -> str:
        if self.promissory_code:
            return self.promissory_code
        return f'NP-#{self.loan_id}-{self.installment_number:02d}'

    @property
    def expected_total(self) -> Decimal:
        return max(Decimal('0.00'), self.amount + self.late_fee_amount - self.discount_amount)

    @property
    def remaining_amount(self) -> Decimal:
        if self.status in {self.STATUS_PAID, self.STATUS_CANCELLED}:
            return Decimal('0.00')
        paid = self.paid_amount or Decimal('0.00')
        return max(Decimal('0.00'), self.expected_total - paid)

    @property
    def is_open(self) -> bool:
        return self.status in {
            self.STATUS_PENDING,
            self.STATUS_OVERDUE,
            self.STATUS_PARTIALLY_PAID,
        }

    @property
    def is_overdue(self) -> bool:
        if self.status in {self.STATUS_PAID, self.STATUS_CANCELLED}:
            return False
        return self.status == self.STATUS_OVERDUE or self.due_date < timezone.localdate()

    def days_overdue(self, reference_date=None) -> int:
        if self.status in {self.STATUS_PAID, self.STATUS_CANCELLED}:
            return 0
        ref = reference_date or timezone.localdate()
        delta = (ref - self.due_date).days
        return max(0, delta)

    def suggested_late_fee(self, reference_date=None) -> Decimal:
        days = self.days_overdue(reference_date)
        if days <= 0:
            return Decimal('0.00')
        base = max(Decimal('0.00'), self.amount - (self.paid_amount or Decimal('0.00')))
        fine = base * (self.loan.late_fee_percent / Decimal('100'))
        daily_mora = base * (self.loan.daily_interest_percent / Decimal('100')) * Decimal(days)
        return (fine + daily_mora).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def pending_suggested_fee(self, reference_date=None) -> Decimal:
        """Retorna encargos sugeridos ainda não incorporados ao campo late_fee_amount."""
        if not self.is_open or self.late_fee_amount > Decimal('0.00'):
            return Decimal('0.00')
        return self.suggested_late_fee(reference_date=reference_date)

    def estimated_total_to_pay(self, reference_date=None) -> Decimal:
        """Total estimado para quitação na data de referência sem duplicar multas já lançadas."""
        if not self.is_open:
            return Decimal('0.00')
        effective_fee = self.late_fee_amount + self.pending_suggested_fee(
            reference_date=reference_date
        )
        paid = self.paid_amount or Decimal('0.00')
        total = max(
            Decimal('0.00'),
            self.amount + effective_fee - self.discount_amount - paid,
        )
        return total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def rotate_public_token(self) -> str:
        """Gera um novo token público, revogando imediatamente qualquer link anterior."""
        self.public_token = generate_public_token()
        self.save(update_fields=['public_token', 'updated_at'])
        return self.public_token

    @staticmethod
    def _fmt_brl(value: Decimal) -> str:
        return f'{value:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')

    def build_whatsapp_collection_url(
        self,
        public_url: str = '',
        *,
        reference_date=None,
        template_body: str | None = None,
    ) -> str:
        from .services.collections import CollectionTemplateService

        msg = CollectionTemplateService.render_for_payment(
            self,
            public_url=public_url,
            reference_date=reference_date,
            template_body=template_body,
        )
        return self.loan.debtor.get_whatsapp_link(msg)

    def whatsapp_collection_url(self) -> str:
        return self.build_whatsapp_collection_url()

    def __str__(self):
        return f'{self.display_code} — {self.loan.debtor.name}'


class PaymentTransaction(models.Model):
    """Ledger imutável de recebimentos (baixas parciais ou totais) com recibo e estorno granular."""

    payment = models.ForeignKey(
        LoanPayment,
        on_delete=models.CASCADE,
        related_name='transactions',
        verbose_name='Nota Promissória',
    )
    company = models.ForeignKey(
        'users.Company',
        on_delete=models.CASCADE,
        related_name='payment_transactions',
        verbose_name='Empresa',
    )
    amount = models.DecimalField(
        'Valor recebido',
        max_digits=10,
        decimal_places=2,
        help_text='Valor efetivamente recebido neste lançamento.',
    )
    late_fee_part = models.DecimalField(
        'Variação de multa/mora',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Encargos adicionados (ou ajustados) à promissória neste lançamento.',
    )
    discount_part = models.DecimalField(
        'Variação de desconto',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Desconto concedido (ou ajustado) à promissória neste lançamento.',
    )
    paid_at = models.DateField(
        'Data do recebimento',
        help_text='Data real em que o dinheiro entrou no caixa.',
    )
    payment_method = models.CharField(
        'Forma de pagamento',
        max_length=20,
        choices=LoanPayment.PAYMENT_METHOD_CHOICES,
        default=LoanPayment.METHOD_PIX,
    )
    receipt_code = models.CharField(
        'Código do recibo',
        max_length=24,
        blank=True,
        default='',
        db_index=True,
        help_text='Código sequencial do recibo (ex.: REC-2026-000001).',
    )
    public_token = models.CharField(
        'Token público do recibo',
        max_length=48,
        unique=True,
        default=generate_public_token,
        editable=False,
        db_index=True,
        help_text='Token criptográfico para compartilhamento seguro do Recibo Digital.',
    )
    proof_file = models.FileField(
        'Comprovante digital',
        upload_to=payment_proof_upload_to,
        validators=[validate_proof_file],
        blank=True,
        null=True,
        help_text='Comprovante PIX/transferência opcional (JPG, PNG, WEBP ou PDF até 5 MB).',
    )
    notes = models.TextField(
        'Observações',
        blank=True,
        default='',
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='recorded_payment_transactions',
        verbose_name='Registrado por',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reversed_at = models.DateTimeField(
        'Estornado em',
        null=True,
        blank=True,
    )
    reversed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reversed_payment_transactions',
        verbose_name='Estornado por',
    )

    class Meta:
        ordering = ['-paid_at', '-created_at', '-id']
        verbose_name = 'Lançamento de Recebimento'
        verbose_name_plural = 'Ledger de Recebimentos'
        constraints = [
            models.UniqueConstraint(
                fields=['company', 'receipt_code'],
                condition=~Q(receipt_code=''),
                name='unique_receipt_code_per_company',
            ),
        ]
        indexes = [
            models.Index(fields=['company', 'paid_at'], name='ptx_company_paid_at_idx'),
            models.Index(fields=['payment', 'reversed_at'], name='ptx_payment_rev_idx'),
        ]

    @property
    def is_reversed(self) -> bool:
        return self.reversed_at is not None

    @property
    def is_active(self) -> bool:
        return self.reversed_at is None

    @property
    def display_code(self) -> str:
        return self.receipt_code or f'REC-#{self.pk}'

    @property
    def proof_extension(self) -> str:
        if not self.proof_file or not self.proof_file.name:
            return ''
        import os

        return os.path.splitext(self.proof_file.name)[1].lower()

    @property
    def proof_is_image(self) -> bool:
        return self.proof_extension in {'.jpg', '.jpeg', '.png', '.webp'}

    @property
    def proof_is_pdf(self) -> bool:
        return self.proof_extension == '.pdf'

    def build_whatsapp_receipt_url(self, public_url: str = '') -> str:
        amount_str = LoanPayment._fmt_brl(self.amount)
        paid_str = self.paid_at.strftime('%d/%m/%Y')
        method_label = self.get_payment_method_display()
        link_block = (
            f'\n\nAcesse seu Recibo Digital completo:\n{public_url}'
            if public_url
            else ''
        )
        msg = (
            f'Olá {self.payment.loan.debtor.name}, obrigado pelo pagamento!\n\n'
            f'Confirmamos o recebimento referente à Nota Promissória '
            f'{self.payment.display_code} (Borderô {self.payment.loan.display_code}):\n'
            f'• Recibo: {self.display_code}\n'
            f'• Valor recebido: R$ {amount_str}\n'
            f'• Data: {paid_str} ({method_label})'
            f'{link_block}'
        )
        return self.payment.loan.debtor.get_whatsapp_link(msg)

    def __str__(self):
        status = ' [ESTORNADO]' if self.is_reversed else ''
        return f'{self.display_code} — {self.payment.display_code} (R$ {self.amount}){status}'


class CollectionTemplate(models.Model):
    """Template editável de mensagem de cobrança por empresa e estágio do título."""

    CATEGORY_PREVENTIVE = 'preventive'
    CATEGORY_DUE_TODAY = 'due_today'
    CATEGORY_OVERDUE = 'overdue'

    CATEGORY_CHOICES = [
        (CATEGORY_PREVENTIVE, 'Lembrete Preventivo (antes do vencimento)'),
        (CATEGORY_DUE_TODAY, 'Vencimento Hoje (D0)'),
        (CATEGORY_OVERDUE, 'Cobrança de Atraso'),
    ]

    company = models.ForeignKey(
        'users.Company',
        on_delete=models.CASCADE,
        related_name='collection_templates',
        verbose_name='Empresa / Carteira',
    )
    category = models.CharField(
        'Estágio da régua',
        max_length=24,
        choices=CATEGORY_CHOICES,
    )
    title = models.CharField(
        'Título do modelo',
        max_length=120,
    )
    body = models.TextField(
        'Mensagem',
        help_text=(
            'Placeholders disponíveis: {cliente}, {valor}, {vencimento}, {link}, {pix}, '
            '{parcela}, {bordero}, {dias_atraso}, {encargos}.'
        ),
    )
    is_active = models.BooleanField(
        'Ativo',
        default=True,
        help_text='Desative para usar o modelo padrão do sistema neste estágio.',
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_collection_templates',
        verbose_name='Atualizado por',
    )

    class Meta:
        ordering = ['category']
        verbose_name = 'Template de Cobrança'
        verbose_name_plural = 'Templates de Cobrança'
        constraints = [
            models.UniqueConstraint(
                fields=['company', 'category'],
                name='unique_collection_template_company_cat',
            ),
        ]

    def __str__(self):
        return f'{self.company.name} — {self.get_category_display()}'


class CollectionInteractionQuerySet(models.QuerySet):
    """QuerySet canônico de interações de cobrança e Promessas de Pagamento (PTP)."""

    def open_promises(self):
        return self.filter(
            outcome=CollectionInteraction.OUTCOME_PROMISED,
            promised_date__isnull=False,
            promise_resolved_at__isnull=True,
        ).filter(
            Q(payment__isnull=True)
            | Q(
                payment__status__in=[
                    LoanPayment.STATUS_PENDING,
                    LoanPayment.STATUS_OVERDUE,
                    LoanPayment.STATUS_PARTIALLY_PAID,
                ],
                payment__loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE],
            )
        )

    def broken_promises(self, reference_date=None):
        ref = reference_date or timezone.localdate()
        return self.open_promises().filter(promised_date__lt=ref)

    def due_today_promises(self, reference_date=None):
        ref = reference_date or timezone.localdate()
        return self.open_promises().filter(promised_date=ref)

    def due_or_broken_promises(self, reference_date=None):
        ref = reference_date or timezone.localdate()
        return self.open_promises().filter(promised_date__lte=ref)

    def scheduled_promises(self, reference_date=None):
        ref = reference_date or timezone.localdate()
        return self.open_promises().filter(promised_date__gt=ref)


class CollectionInteraction(models.Model):
    """Histórico auditável de contatos de cobrança e Promessas de Pagamento (PTP)."""

    CHANNEL_WHATSAPP = 'whatsapp'
    CHANNEL_PHONE = 'phone'
    CHANNEL_IN_PERSON = 'in_person'
    CHANNEL_EMAIL = 'email'
    CHANNEL_OTHER = 'other'

    CHANNEL_CHOICES = [
        (CHANNEL_WHATSAPP, 'WhatsApp'),
        (CHANNEL_PHONE, 'Ligação'),
        (CHANNEL_IN_PERSON, 'Presencial'),
        (CHANNEL_EMAIL, 'E-mail'),
        (CHANNEL_OTHER, 'Outro'),
    ]

    OUTCOME_REMINDER_SENT = 'reminder_sent'
    OUTCOME_PROMISED = 'promised_to_pay'
    OUTCOME_NO_ANSWER = 'no_answer'
    OUTCOME_REFUSED = 'refused_dispute'
    OUTCOME_OTHER = 'other'

    OUTCOME_CHOICES = [
        (OUTCOME_REMINDER_SENT, 'Lembrete enviado'),
        (OUTCOME_PROMISED, 'Prometeu pagar'),
        (OUTCOME_NO_ANSWER, 'Sem resposta'),
        (OUTCOME_REFUSED, 'Recusou / Disputa'),
        (OUTCOME_OTHER, 'Outro registro'),
    ]

    RESOLUTION_FULFILLED = 'fulfilled'
    RESOLUTION_SUPERSEDED = 'superseded'
    RESOLUTION_CANCELLED = 'cancelled'

    RESOLUTION_CHOICES = [
        (RESOLUTION_FULFILLED, 'Cumprida'),
        (RESOLUTION_SUPERSEDED, 'Substituída'),
        (RESOLUTION_CANCELLED, 'Cancelada'),
    ]

    STAGE_MANUAL = 'manual'
    STAGE_WHATSAPP_CLICK = 'whatsapp_click'
    STAGE_D_MINUS_3 = 'd_minus_3'
    STAGE_D0 = 'd0'
    STAGE_D_PLUS_3 = 'd_plus_3'

    company = models.ForeignKey(
        'users.Company',
        on_delete=models.CASCADE,
        related_name='collection_interactions',
        verbose_name='Empresa / Carteira',
    )
    debtor = models.ForeignKey(
        'customers.Debtor',
        on_delete=models.CASCADE,
        related_name='collection_interactions',
        verbose_name='Cliente (Sacado)',
    )
    payment = models.ForeignKey(
        LoanPayment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='collection_interactions',
        verbose_name='Nota Promissória',
    )
    channel = models.CharField(
        'Canal de contato',
        max_length=20,
        choices=CHANNEL_CHOICES,
        default=CHANNEL_WHATSAPP,
    )
    outcome = models.CharField(
        'Resultado do contato',
        max_length=24,
        choices=OUTCOME_CHOICES,
        default=OUTCOME_REMINDER_SENT,
    )
    promised_date = models.DateField(
        'Data prometida para pagamento',
        null=True,
        blank=True,
    )
    promised_amount = models.DecimalField(
        'Valor prometido (R$)',
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    promise_resolved_at = models.DateTimeField(
        'Promessa encerrada em',
        null=True,
        blank=True,
    )
    promise_resolution = models.CharField(
        'Resolução da promessa',
        max_length=16,
        choices=RESOLUTION_CHOICES,
        blank=True,
        default='',
    )
    reminder_stage = models.CharField(
        'Etapa da régua',
        max_length=20,
        blank=True,
        default='',
    )
    notes = models.TextField(
        'Observações',
        blank=True,
        default='',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='collection_interactions',
        verbose_name='Registrado por',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = CollectionInteractionQuerySet.as_manager()

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Interação de Cobrança'
        verbose_name_plural = 'Interações de Cobrança'
        constraints = [
            models.CheckConstraint(
                condition=Q(promised_date__isnull=False) | ~Q(outcome='promised_to_pay'),
                name='ci_promised_date_required_for_ptp',
            ),
        ]
        indexes = [
            models.Index(fields=['company', '-created_at'], name='ci_company_created_idx'),
            models.Index(fields=['company', 'debtor', '-created_at'], name='ci_company_debtor_idx'),
            models.Index(
                fields=['company', 'payment', '-created_at'], name='ci_company_payment_idx'
            ),
            models.Index(
                fields=['company', 'outcome', 'promised_date'], name='ci_company_ptp_idx'
            ),
        ]

    @property
    def is_promise(self) -> bool:
        return self.outcome == self.OUTCOME_PROMISED and self.promised_date is not None

    def get_promise_state(self, reference_date=None) -> str:
        if not self.is_promise:
            return ''
        if self.promise_resolved_at is not None:
            return self.promise_resolution or self.RESOLUTION_FULFILLED
        if self.payment_id is not None:
            if self.payment.status == LoanPayment.STATUS_PAID:
                return self.RESOLUTION_FULFILLED
            if self.payment.status == LoanPayment.STATUS_CANCELLED or self.payment.loan.status in {
                Loan.STATUS_CANCELLED,
                Loan.STATUS_RENEGOTIATED,
                Loan.STATUS_REJECTED,
            }:
                return self.RESOLUTION_CANCELLED
        ref = reference_date or timezone.localdate()
        if self.promised_date < ref:
            return 'broken'
        if self.promised_date == ref:
            return 'due_today'
        return 'scheduled'

    @property
    def promise_state(self) -> str:
        return self.get_promise_state()

    @property
    def is_open_promise(self) -> bool:
        return self.promise_state in {'broken', 'due_today', 'scheduled'}

    @property
    def promise_days_overdue(self) -> int:
        if self.promise_state != 'broken' or not self.promised_date:
            return 0
        return max(0, (timezone.localdate() - self.promised_date).days)

    @property
    def promise_state_label(self) -> str:
        labels = {
            'broken': 'Promessa quebrada',
            'due_today': 'Promessa hoje',
            'scheduled': 'Promessa agendada',
            'fulfilled': 'Promessa cumprida',
            'superseded': 'Reagendada',
            'cancelled': 'Encerrada',
        }
        return labels.get(self.promise_state, '')

    def __str__(self):
        return (
            f'{self.debtor.name} — {self.get_channel_display()} '
            f'({self.get_outcome_display()})'
        )


class LoanGuarantor(models.Model):
    """Avalista / Fiador e descrição de garantias vinculados a um Borderô."""

    loan = models.OneToOneField(
        Loan,
        on_delete=models.CASCADE,
        related_name='guarantor',
        verbose_name='Borderô',
    )
    name = models.CharField(
        'Nome completo / Razão social do avalista',
        max_length=200,
        blank=True,
        default='',
    )
    document = models.CharField(
        'CPF / CNPJ do avalista',
        max_length=18,
        blank=True,
        default='',
        validators=[validate_cpf_cnpj],
    )
    whatsapp = models.CharField(
        'WhatsApp do avalista',
        max_length=50,
        blank=True,
        default='',
    )
    address = models.CharField(
        'Endereço do avalista',
        max_length=300,
        blank=True,
        default='',
    )
    collateral_description = models.TextField(
        'Descrição da garantia / bem dado em garantia',
        blank=True,
        default='',
        help_text=(
            'Ex.: Veículo, equipamento, cheque caução ou garantia fidejussória complementar.'
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Avalista / Garantia do Borderô'
        verbose_name_plural = 'Avalistas / Garantias dos Borderôs'

    def save(self, *args, **kwargs):
        self.name = (self.name or '').strip()
        self.document = normalize_digits(self.document)
        self.whatsapp = format_phone_br(self.whatsapp) if self.whatsapp else ''
        self.address = (self.address or '').strip()
        self.collateral_description = (self.collateral_description or '').strip()
        super().save(*args, **kwargs)

    @property
    def formatted_document(self) -> str:
        return format_cpf_cnpj(self.document)

    @property
    def masked_document(self) -> str:
        return mask_cpf_cnpj(self.document)

    @property
    def whatsapp_link(self) -> str:
        return build_whatsapp_url(self.whatsapp)

    @property
    def has_guarantor_person(self) -> bool:
        return bool(
            (self.name or '').strip()
            or (self.document or '').strip()
            or (self.whatsapp or '').strip()
            or (self.address or '').strip()
        )

    @property
    def has_collateral(self) -> bool:
        return bool((self.collateral_description or '').strip())

    @property
    def has_any_data(self) -> bool:
        return self.has_guarantor_person or self.has_collateral

    def __str__(self):
        label = self.name or 'Garantia sem avalista nominado'
        return f'{label} ({self.loan.display_code})'
