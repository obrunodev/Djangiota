import os
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Q
from django.db.models.signals import post_delete
from django.dispatch import receiver

from apps.loans.validators import debtor_kyc_upload_to, validate_kyc_document_file

from .validators import (
    build_whatsapp_url,
    format_cpf_cnpj,
    mask_cpf_cnpj,
    normalize_digits,
    validate_cpf_cnpj,
)


class Debtor(models.Model):
    # Campo legado mantido sincronizado para retrocompatibilidade
    TRUST_LEVEL_LOW = 'low'
    TRUST_LEVEL_MEDIUM = 'medium'
    TRUST_LEVEL_HIGH = 'high'

    TRUST_LEVEL_CHOICES = [
        (TRUST_LEVEL_LOW, 'Baixo'),
        (TRUST_LEVEL_MEDIUM, 'Médio'),
        (TRUST_LEVEL_HIGH, 'Alto'),
    ]

    # Faixas oficiais derivadas do trust_score (0-1000)
    TIER_HIGH_RISK = 'high_risk'
    TIER_ATTENTION = 'attention'
    TIER_RELIABLE = 'reliable'
    TIER_GOOD_PAYER = 'good_payer'
    TIER_VIP = 'vip'

    TRUST_TIER_CHOICES = [
        (TIER_HIGH_RISK, 'Risco Alto'),
        (TIER_ATTENTION, 'Atenção'),
        (TIER_RELIABLE, 'Confiável'),
        (TIER_GOOD_PAYER, 'Bom Pagador'),
        (TIER_VIP, 'VIP / Tubarão Ouro'),
    ]

    TIER_THRESHOLDS = [
        (850, TIER_VIP, 'VIP / Tubarão Ouro'),
        (700, TIER_GOOD_PAYER, 'Bom Pagador'),
        (500, TIER_RELIABLE, 'Confiável'),
        (300, TIER_ATTENTION, 'Atenção'),
        (0, TIER_HIGH_RISK, 'Risco Alto'),
    ]

    company = models.ForeignKey(
        'users.Company',
        on_delete=models.CASCADE,
        related_name='debtors',
    )
    name = models.CharField('Nome completo / Razão social', max_length=200)
    document = models.CharField(
        'CPF / CNPJ',
        max_length=18,
        blank=True,
        default='',
        validators=[validate_cpf_cnpj],
        help_text='CPF ou CNPJ do cliente (sacado).',
    )
    whatsapp = models.CharField('WhatsApp', max_length=50, blank=True)
    email = models.EmailField('E-mail', blank=True, default='')
    address = models.CharField('Endereço completo', max_length=300, blank=True, default='')
    notes = models.TextField('Observações internas', blank=True, default='')

    # Rating de confiança dinâmico (0 a 1000)
    trust_score = models.PositiveIntegerField(
        'Score de confiança',
        default=500,
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
        help_text='Pontuação dinâmica de 0 a 1000 baseada no histórico de pagamentos.',
    )
    trust_tier = models.CharField(
        'Faixa de confiança',
        max_length=20,
        choices=TRUST_TIER_CHOICES,
        default=TIER_RELIABLE,
    )
    trust_level = models.CharField(
        'Nível de confiança',
        max_length=10,
        choices=TRUST_LEVEL_CHOICES,
        default=TRUST_LEVEL_MEDIUM,
    )

    is_blocked = models.BooleanField(
        'Bloqueado para novos créditos',
        default=False,
        help_text='Impede a criação de novos pedidos e borderôs para este cliente.',
    )
    credit_limit = models.DecimalField(
        'Limite de crédito (R$)',
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text=(
            'Teto de exposição em aberto para este cliente. '
            'Deixe em branco para usar o limite sugerido da faixa ou sem limite.'
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Cliente (Sacado)'
        verbose_name_plural = 'Clientes (Sacados)'
        constraints = [
            models.UniqueConstraint(
                fields=['company', 'document'],
                condition=~Q(document=''),
                name='unique_debtor_document_per_company',
            )
        ]
        indexes = [
            models.Index(fields=['company', '-trust_score'], name='debtor_comp_score_idx'),
            models.Index(fields=['company', 'trust_tier'], name='debtor_comp_tier_idx'),
        ]

    @classmethod
    def tier_for_score(cls, score: int) -> str:
        clamped = max(0, min(1000, int(score)))
        for min_score, tier_code, _ in cls.TIER_THRESHOLDS:
            if clamped >= min_score:
                return tier_code
        return cls.TIER_HIGH_RISK

    @classmethod
    def legacy_level_for_score(cls, score: int) -> str:
        if score >= 700:
            return cls.TRUST_LEVEL_HIGH
        if score >= 400:
            return cls.TRUST_LEVEL_MEDIUM
        return cls.TRUST_LEVEL_LOW

    @classmethod
    def default_score_for_legacy_level(cls, level: str) -> int:
        mapping = {
            cls.TRUST_LEVEL_LOW: 300,
            cls.TRUST_LEVEL_MEDIUM: 500,
            cls.TRUST_LEVEL_HIGH: 750,
        }
        return mapping.get(level, 500)

    def save(self, *args, **kwargs):
        self.document = normalize_digits(self.document)
        self.trust_score = max(0, min(1000, int(self.trust_score)))
        self.trust_tier = self.tier_for_score(self.trust_score)
        self.trust_level = self.legacy_level_for_score(self.trust_score)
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
    def trust_score_percent(self) -> int:
        return round(self.trust_score / 10)

    @property
    def trust_tier_variant(self) -> str:
        variants = {
            self.TIER_HIGH_RISK: 'rose',
            self.TIER_ATTENTION: 'amber',
            self.TIER_RELIABLE: 'sky',
            self.TIER_GOOD_PAYER: 'emerald',
            self.TIER_VIP: 'gold',
        }
        return variants.get(self.trust_tier, 'slate')

    @property
    def next_tier_info(self) -> dict | None:
        ascending = sorted(self.TIER_THRESHOLDS, key=lambda item: item[0])
        for min_score, _, label in ascending:
            if min_score > self.trust_score:
                return {
                    'label': label,
                    'target_score': min_score,
                    'points_needed': min_score - self.trust_score,
                }
        return None

    def get_whatsapp_link(self, message: str = '') -> str:
        return build_whatsapp_url(self.whatsapp, message=message)

    def __str__(self):
        return self.name


class TrustScoreEvent(models.Model):
    """Extrato auditável de cada variação no score de confiança de um cliente."""

    EVENT_EARLY_PAYMENT = 'early_payment'
    EVENT_ON_TIME_PAYMENT = 'on_time_payment'
    EVENT_LATE_PAYMENT = 'late_payment'
    EVENT_OVERDUE_PENALTY = 'overdue_penalty'
    EVENT_BORDERO_CLEAN = 'bordero_completed_clean'
    EVENT_RENEGOTIATION = 'renegotiation'
    EVENT_MANUAL = 'manual_adjustment'
    EVENT_REVERSAL = 'payment_reversal'
    EVENT_INITIAL = 'initial_score'

    EVENT_TYPE_CHOICES = [
        (EVENT_EARLY_PAYMENT, 'Pagamento antecipado'),
        (EVENT_ON_TIME_PAYMENT, 'Pagamento em dia'),
        (EVENT_LATE_PAYMENT, 'Pagamento em atraso'),
        (EVENT_OVERDUE_PENALTY, 'Penalidade por título vencido'),
        (EVENT_BORDERO_CLEAN, 'Quitação de borderô sem atrasos'),
        (EVENT_RENEGOTIATION, 'Renegociação / Acordo formalizado'),
        (EVENT_MANUAL, 'Ajuste manual pelo credor'),
        (EVENT_REVERSAL, 'Estorno de pagamento'),
        (EVENT_INITIAL, 'Pontuação inicial'),
    ]

    debtor = models.ForeignKey(
        Debtor,
        on_delete=models.CASCADE,
        related_name='trust_events',
        verbose_name='Cliente (Sacado)',
    )
    company = models.ForeignKey(
        'users.Company',
        on_delete=models.CASCADE,
        related_name='trust_events',
        verbose_name='Empresa / Carteira',
    )
    event_type = models.CharField('Tipo de evento', max_length=32, choices=EVENT_TYPE_CHOICES)
    points_delta = models.IntegerField('Variação de pontos')
    score_before = models.PositiveIntegerField('Score anterior')
    score_after = models.PositiveIntegerField('Score resultante')
    reason = models.CharField('Motivo', max_length=255)
    loan = models.ForeignKey(
        'loans.Loan',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='trust_events',
        verbose_name='Borderô',
    )
    payment = models.ForeignKey(
        'loans.LoanPayment',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='trust_events',
        verbose_name='Nota Promissória',
    )
    idempotency_key = models.CharField(max_length=120, blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='trust_score_events',
        verbose_name='Registrado por',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Evento de Confiança'
        verbose_name_plural = 'Histórico de Confiança'
        constraints = [
            models.UniqueConstraint(
                fields=['idempotency_key'],
                condition=~Q(idempotency_key=''),
                name='unique_trust_event_idempotency_key',
            )
        ]
        indexes = [
            models.Index(fields=['company', '-created_at'], name='tse_company_created_idx'),
            models.Index(fields=['debtor', '-created_at'], name='tse_debtor_created_idx'),
            models.Index(fields=['payment', 'event_type'], name='tse_payment_type_idx'),
        ]

    def __str__(self):
        sign = '+' if self.points_delta >= 0 else ''
        return f'{self.debtor.name}: {sign}{self.points_delta} pts ({self.score_after})'


class CompanyBonusPolicy(models.Model):
    """Política configurável por empresa de bonificação de juros para bons pagantes."""

    MODE_PERCENTAGE_POINTS = 'percentage_points'
    MODE_RELATIVE_PERCENT = 'relative_percent'

    DISCOUNT_MODE_CHOICES = [
        (
            MODE_PERCENTAGE_POINTS,
            'Pontos percentuais fixos (ex.: taxa de 10% com -1,5 p.p. vira 8,5%)',
        ),
        (
            MODE_RELATIVE_PERCENT,
            'Percentual sobre a taxa base (ex.: 20% de desconto em 10% vira 8,0%)',
        ),
    ]

    company = models.OneToOneField(
        'users.Company',
        on_delete=models.CASCADE,
        related_name='bonus_policy',
        verbose_name='Empresa / Carteira',
    )
    is_enabled = models.BooleanField(
        'Habilitar bonificação para bons pagantes',
        default=False,
        help_text='Quando ativo, aplica desconto automático nos juros conforme o score do cliente.',
    )
    discount_mode = models.CharField(
        'Modo de cálculo do desconto',
        max_length=24,
        choices=DISCOUNT_MODE_CHOICES,
        default=MODE_PERCENTAGE_POINTS,
    )
    min_interest_rate_floor = models.DecimalField(
        'Taxa mínima de piso (%)',
        max_digits=5,
        decimal_places=2,
        default=Decimal('1.00'),
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='A taxa efetiva nunca ficará abaixo deste piso ao aplicar bonificações.',
    )
    require_zero_overdue = models.BooleanField(
        'Exigir zero promissórias em atraso',
        default=True,
        help_text='Suspende a bonificação enquanto o cliente tiver qualquer título vencido.',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Política de Bonificação'
        verbose_name_plural = 'Políticas de Bonificação'

    @classmethod
    def get_or_create_for_company(cls, company):
        policy, created = cls.objects.get_or_create(company=company)
        if created and not policy.tier_rules.exists():
            BonusTierRule.objects.bulk_create(
                [
                    BonusTierRule(
                        policy=policy,
                        label='Bom Pagador',
                        min_score=700,
                        discount_value=Decimal('1.00'),
                        is_active=True,
                    ),
                    BonusTierRule(
                        policy=policy,
                        label='VIP / Tubarão Ouro',
                        min_score=850,
                        discount_value=Decimal('2.00'),
                        is_active=True,
                    ),
                ]
            )
        return policy

    def __str__(self):
        state = 'Ativa' if self.is_enabled else 'Desativada'
        return f'Bonificação — {self.company.name} ({state})'


class BonusTierRule(models.Model):
    """Faixa de score elegível a desconto nos juros dentro da política da empresa."""

    policy = models.ForeignKey(
        CompanyBonusPolicy,
        on_delete=models.CASCADE,
        related_name='tier_rules',
        verbose_name='Política',
    )
    label = models.CharField('Nome da faixa', max_length=80)
    min_score = models.PositiveIntegerField(
        'Score mínimo (0-1000)',
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
    )
    discount_value = models.DecimalField(
        'Desconto',
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
        help_text='Pontos percentuais (p.p.) ou percentual relativo conforme o modo da política.',
    )
    suggested_credit_limit = models.DecimalField(
        'Limite de crédito sugerido (R$)',
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='Limite sugerido para clientes nesta faixa sem limite individual definido.',
    )
    is_active = models.BooleanField('Ativa', default=True)

    class Meta:
        ordering = ['-min_score', 'id']
        verbose_name = 'Regra de Faixa de Bonificação'
        verbose_name_plural = 'Regras de Faixas de Bonificação'

    def __str__(self):
        return f'{self.label} (score >= {self.min_score}): -{self.discount_value}'


class DebtorDocument(models.Model):
    """Documento KYC privado do sacado (RG/CNH, residência, selfie, contrato assinado)."""

    TYPE_ID = 'id_document'
    TYPE_PROOF_ADDRESS = 'proof_of_address'
    TYPE_SELFIE = 'selfie'
    TYPE_SIGNED_CONTRACT = 'signed_contract'
    TYPE_INCOME_PROOF = 'income_proof'
    TYPE_OTHER = 'other'

    DOC_TYPE_CHOICES = [
        (TYPE_ID, 'RG / CNH / Documento com foto'),
        (TYPE_PROOF_ADDRESS, 'Comprovante de residência'),
        (TYPE_SELFIE, 'Selfie com documento'),
        (TYPE_SIGNED_CONTRACT, 'Contrato / Promissória assinada'),
        (TYPE_INCOME_PROOF, 'Comprovante de renda'),
        (TYPE_OTHER, 'Outro documento'),
    ]

    company = models.ForeignKey(
        'users.Company',
        on_delete=models.CASCADE,
        related_name='debtor_documents',
        verbose_name='Empresa / Carteira',
    )
    debtor = models.ForeignKey(
        Debtor,
        on_delete=models.CASCADE,
        related_name='documents',
        verbose_name='Cliente (Sacado)',
    )
    doc_type = models.CharField(
        'Tipo de documento',
        max_length=24,
        choices=DOC_TYPE_CHOICES,
        default=TYPE_ID,
    )
    title = models.CharField(
        'Identificação / Descrição',
        max_length=120,
        help_text='Ex.: CNH frente e verso, Conta de luz 04/2026...',
    )
    file = models.FileField(
        'Arquivo',
        upload_to=debtor_kyc_upload_to,
        validators=[validate_kyc_document_file],
        help_text='Imagem (JPG, PNG, WEBP) ou PDF de até 5 MB.',
    )
    original_filename = models.CharField('Nome original', max_length=255, blank=True, default='')
    file_size = models.PositiveIntegerField('Tamanho (bytes)', default=0)
    notes = models.CharField('Observações', max_length=255, blank=True, default='')
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='uploaded_kyc_documents',
        verbose_name='Enviado por',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Documento KYC do Cliente'
        verbose_name_plural = 'Documentos KYC dos Clientes'
        indexes = [
            models.Index(
                fields=['company', 'debtor', '-created_at'],
                name='kyc_comp_debtor_created_idx',
            ),
        ]

    @property
    def file_extension(self) -> str:
        if not self.file or not self.file.name:
            return ''
        return os.path.splitext(self.file.name)[1].lower()

    @property
    def is_pdf(self) -> bool:
        return self.file_extension == '.pdf'

    @property
    def file_size_display(self) -> str:
        size = int(self.file_size or 0)
        if size <= 0:
            return ''
        if size < 1024:
            return f'{size} B'
        if size < 1024 * 1024:
            return f'{size / 1024:.0f} KB'
        return f'{size / (1024 * 1024):.1f} MB'

    def clean(self):
        super().clean()
        if self.debtor_id and self.company_id and self.debtor.company_id != self.company_id:
            raise ValidationError(
                'O cliente selecionado não pertence à mesma empresa do documento KYC.'
            )

    def __str__(self):
        return f'{self.debtor.name} — {self.title or self.get_doc_type_display()}'


@receiver(post_delete, sender=DebtorDocument)
def cleanup_debtor_document_file_on_delete(sender, instance: DebtorDocument, **kwargs):
    """Remove o arquivo KYC físico pós-commit em exclusões diretas, Admin ou cascata."""
    file_field = getattr(instance, 'file', None)
    if not file_field or not file_field.name:
        return
    storage = file_field.storage
    file_name = file_field.name

    def _delete_file(st=storage, name=file_name):
        try:
            st.delete(name)
        except OSError:
            pass

    transaction.on_commit(_delete_file)
