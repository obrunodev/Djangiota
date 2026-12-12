import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


def generate_invite_token() -> str:
    return secrets.token_urlsafe(24)


def default_invite_expiry():
    return timezone.now() + timedelta(days=7)


class Company(models.Model):
    PIX_KEY_CPF = 'cpf'
    PIX_KEY_CNPJ = 'cnpj'
    PIX_KEY_EMAIL = 'email'
    PIX_KEY_PHONE = 'phone'
    PIX_KEY_EVP = 'evp'

    PIX_KEY_TYPE_CHOICES = [
        (PIX_KEY_CPF, 'CPF'),
        (PIX_KEY_CNPJ, 'CNPJ'),
        (PIX_KEY_EMAIL, 'E-mail'),
        (PIX_KEY_PHONE, 'Telefone (+55)'),
        (PIX_KEY_EVP, 'Chave Aleatória (EVP)'),
    ]

    name = models.CharField(max_length=200, unique=True)
    slug = models.SlugField(max_length=200, unique=True, blank=True)
    pix_key_type = models.CharField(
        'Tipo da chave PIX',
        max_length=10,
        choices=PIX_KEY_TYPE_CHOICES,
        blank=True,
        default='',
    )
    pix_key = models.CharField(
        'Chave PIX',
        max_length=77,
        blank=True,
        default='',
    )
    pix_beneficiary_name = models.CharField(
        'Nome do recebedor (PIX)',
        max_length=25,
        blank=True,
        default='',
        help_text='Até 25 caracteres sem acentos, exibido no app bancário.',
    )
    pix_city = models.CharField(
        'Cidade do recebedor (PIX)',
        max_length=15,
        blank=True,
        default='',
        help_text='Até 15 caracteres sem acentos (ex.: SAO PAULO).',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def has_pix_configured(self) -> bool:
        return bool((self.pix_key or '').strip())

    @property
    def effective_pix_beneficiary(self) -> str:
        from apps.loans.services.pix import sanitize_bacen_text

        return sanitize_bacen_text(
            self.pix_beneficiary_name or self.name,
            max_len=25,
            fallback='RECEBEDOR',
        )

    @property
    def effective_pix_city(self) -> str:
        from apps.loans.services.pix import sanitize_bacen_text

        return sanitize_bacen_text(
            self.pix_city or 'BRASIL',
            max_len=15,
            fallback='BRASIL',
        )

    @property
    def formatted_pix_key(self) -> str:
        from apps.loans.services.pix import format_pix_key_display

        return format_pix_key_display(self.pix_key_type, self.pix_key)

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.name) or 'carteira'
            slug = base_slug
            counter = 2
            while Company.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f'{base_slug}-{counter}'
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)


class User(AbstractUser):
    companies = models.ManyToManyField(
        Company,
        through='CompanyMembership',
        related_name='users',
        blank=True,
    )

    def is_member_of(self, company):
        return self.companies.filter(pk=company.pk).exists()

    def get_companies(self):
        return self.companies.all()


class CompanyMembership(models.Model):
    ROLE_OWNER = 'owner'
    ROLE_MANAGER = 'manager'
    ROLE_OPERATOR = 'operator'
    ROLE_VIEWER = 'viewer'

    ROLE_CHOICES = [
        (ROLE_OWNER, 'Proprietário'),
        (ROLE_MANAGER, 'Gerente'),
        (ROLE_OPERATOR, 'Operador'),
        (ROLE_VIEWER, 'Visualizador'),
    ]

    INVITABLE_ROLE_CHOICES = [
        (ROLE_MANAGER, 'Gerente — aprova pedidos, emite, renegocia e consulta auditoria'),
        (ROLE_OPERATOR, 'Operador — cadastra clientes, cria pedidos, dá baixa e cobra'),
        (ROLE_VIEWER, 'Visualizador — somente leitura (sócios / investidores)'),
    ]

    ROLE_LABELS = dict(ROLE_CHOICES)

    user = models.ForeignKey('User', on_delete=models.CASCADE, related_name='company_memberships')
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='memberships')
    role = models.CharField(
        'Papel na carteira',
        max_length=50,
        choices=ROLE_CHOICES,
        default=ROLE_OPERATOR,
    )
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'company')
        ordering = ['company__name']
        verbose_name = 'Membro da Carteira'
        verbose_name_plural = 'Membros das Carteiras'

    @classmethod
    def normalize_role(cls, raw_role: str | None) -> str:
        role = (raw_role or '').strip().lower()
        if role == cls.ROLE_OWNER:
            return cls.ROLE_OWNER
        if role in (cls.ROLE_MANAGER, 'admin'):
            return cls.ROLE_MANAGER
        if role in (cls.ROLE_OPERATOR, 'member', ''):
            return cls.ROLE_OPERATOR
        if role == cls.ROLE_VIEWER:
            return cls.ROLE_VIEWER
        return cls.ROLE_VIEWER

    @property
    def normalized_role(self) -> str:
        return self.normalize_role(self.role)

    @property
    def role_label(self) -> str:
        return self.ROLE_LABELS.get(self.normalized_role, 'Visualizador')

    @property
    def can_write(self) -> bool:
        return self.normalized_role in {
            self.ROLE_OWNER,
            self.ROLE_MANAGER,
            self.ROLE_OPERATOR,
        }

    @property
    def can_manage(self) -> bool:
        return self.normalized_role in {self.ROLE_OWNER, self.ROLE_MANAGER}

    @property
    def is_owner(self) -> bool:
        return self.normalized_role == self.ROLE_OWNER

    def __str__(self):
        return f'{self.user.username} @ {self.company.name} ({self.role_label})'


class CompanyInvitation(models.Model):
    """Convite temporário criptográfico (192 bits) para ingressar em uma carteira."""

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name='invitations',
        verbose_name='Empresa / Carteira',
    )
    email = models.EmailField(
        'E-mail do convidado (opcional)',
        blank=True,
        default='',
        help_text='Se preenchido, apenas uma conta com este e-mail poderá aceitar o convite.',
    )
    role = models.CharField(
        'Papel atribuído',
        max_length=20,
        choices=CompanyMembership.INVITABLE_ROLE_CHOICES,
        default=CompanyMembership.ROLE_OPERATOR,
    )
    token = models.CharField(
        'Token de convite',
        max_length=64,
        unique=True,
        default=generate_invite_token,
        editable=False,
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='sent_company_invitations',
        verbose_name='Convidado por',
    )
    expires_at = models.DateTimeField('Expira em', default=default_invite_expiry)
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='accepted_company_invitations',
        verbose_name='Aceito por',
    )
    accepted_at = models.DateTimeField('Aceito em', null=True, blank=True)
    revoked_at = models.DateTimeField('Revogado em', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Convite de Equipe'
        verbose_name_plural = 'Convites de Equipe'
        indexes = [
            models.Index(fields=['company', '-created_at'], name='invite_company_created_idx'),
        ]

    @property
    def role_short_label(self) -> str:
        return CompanyMembership.ROLE_LABELS.get(self.role, self.role)

    @property
    def is_accepted(self) -> bool:
        return self.accepted_at is not None

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    @property
    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    @property
    def is_pending(self) -> bool:
        return not self.is_accepted and not self.is_revoked and not self.is_expired

    @property
    def status_label(self) -> str:
        if self.is_accepted:
            return 'Aceito'
        if self.is_revoked:
            return 'Revogado'
        if self.is_expired:
            return 'Expirado'
        return 'Pendente'

    def __str__(self):
        target = self.email or 'Link aberto'
        return f'Convite {self.company.name} ({self.role_short_label}) — {target}'


class AuditLogQuerySet(models.QuerySet):
    """QuerySet imutável: bloqueia updates e deleções em lote via ORM."""

    def update(self, **kwargs):
        raise ValueError('Registros de AuditLog são imutáveis e não podem ser alterados.')

    def delete(self):
        raise ValueError('Registros de AuditLog são imutáveis e não podem ser removidos.')


class AuditLog(models.Model):
    """Trilha imutável de auditoria transversal para ações sensíveis por carteira."""

    objects = AuditLogQuerySet.as_manager()

    FIELD_LABELS_PT = {
        'amount_borrowed': 'Capital emprestado',
        'amount': 'Valor',
        'received_amount': 'Valor recebido',
        'interest_rate': 'Taxa base (%)',
        'effective_interest_rate': 'Taxa efetiva (%)',
        'final_amount': 'Total contratado',
        'num_installments': 'Parcelas',
        'code': 'Código',
        'status': 'Situação',
        'due_date': 'Vencimento',
        'paid_date': 'Data do pagamento',
        'payment_method': 'Forma de pagamento',
        'notes': 'Observações',
        'purpose': 'Finalidade',
        'reason': 'Motivo',
        'cancellation_reason': 'Motivo do cancelamento',
        'rejection_reason': 'Motivo da recusa',
        'is_blocked': 'Cliente bloqueado',
        'trust_score': 'Score',
        'delta': 'Ajuste (pts)',
        'role': 'Papel',
        'email': 'E-mail',
        'expires_at': 'Expira em',
        'invitation_id': 'Convite #',
        'name': 'Nome',
        'pix_key_type': 'Tipo da chave PIX',
        'has_pix_configured': 'PIX ativo',
        'pix_beneficiary_name': 'Recebedor PIX',
        'pix_city': 'Cidade PIX',
        'is_enabled': 'Bonificação ativa',
        'discount_mode': 'Modo de desconto',
        'min_interest_rate_floor': 'Piso mínimo de juros (%)',
        'require_zero_overdue': 'Exigir zero atraso',
        'portal_token_rotated': 'Link do portal renovado',
        'promissory_token_rotated': 'Link da promissória renovado',
        'paid_amount': 'Total recebido',
        'settled_count': 'Parcelas quitadas',
        'total_received': 'Total recebido',
        'child_code': 'Novo acordo',
        'entry_amount': 'Entrada',
        'discount_amount': 'Desconto',
        'payoff_amount': 'Valor de quitação',
        'late_fee_percent': 'Multa (%)',
        'daily_interest_percent': 'Mora diária (%)',
        'installment_frequency': 'Periodicidade',
        'interest_type': 'Tipo de juros',
        'transaction_code': 'Recibo',
        'reversed_amount': 'Valor estornado',
    }

    VALUE_LABELS_PT = {
        'owner': 'Proprietário',
        'manager': 'Gerente',
        'operator': 'Operador',
        'viewer': 'Visualizador',
        'pending': 'Pendente',
        'revoked': 'Revogado',
        'pending_approval': 'Aguardando aprovação',
        'active': 'Ativo',
        'overdue': 'Em atraso',
        'paid': 'Quitado',
        'partially_paid': 'Parcialmente pago',
        'cancelled': 'Cancelado',
        'rejected': 'Recusado',
        'renegotiated': 'Renegociado',
        'pix': 'PIX',
        'cash': 'Dinheiro',
        'transfer': 'Transferência',
        'card': 'Cartão',
        'other': 'Outro',
        'percentage_points': 'Pontos percentuais',
        'relative_percent': 'Percentual relativo',
        'simple': 'Juros simples',
        'compound': 'Juros compostos',
        'price': 'Tabela Price',
        'daily': 'Diário',
        'weekly': 'Semanal',
        'biweekly': 'Quinzenal',
        'monthly': 'Mensal',
        'cpf': 'CPF',
        'cnpj': 'CNPJ',
        'email': 'E-mail',
        'phone': 'Telefone',
        'evp': 'Chave aleatória',
    }

    ACTION_PROPOSAL_CREATED = 'proposal_created'
    ACTION_PROPOSAL_APPROVED = 'proposal_approved'
    ACTION_PROPOSAL_REJECTED = 'proposal_rejected'
    ACTION_BORDERO_EMITTED = 'bordero_emitted'
    ACTION_BORDERO_UPDATED = 'bordero_updated'
    ACTION_BORDERO_CANCELLED = 'bordero_cancelled'
    ACTION_BORDERO_RENEGOTIATED = 'bordero_renegotiated'
    ACTION_BORDERO_EARLY_PAYOFF = 'bordero_early_payoff'
    ACTION_BORDERO_DELETED = 'bordero_deleted'
    ACTION_BORDERO_TOKEN_ROTATED = 'bordero_token_rotated'
    ACTION_PROMISSORY_SETTLED = 'promissory_settled'
    ACTION_PROMISSORY_BATCH_SETTLED = 'promissory_batch_settled'
    ACTION_PROMISSORY_REVERSED = 'promissory_reversed'
    ACTION_TRANSACTION_REVERSED = 'transaction_reversed'
    ACTION_PROMISSORY_TOKEN_ROTATED = 'promissory_token_rotated'
    ACTION_DEBTOR_SCORE_ADJUSTED = 'debtor_score_adjusted'
    ACTION_DEBTOR_BLOCK_TOGGLED = 'debtor_block_toggled'
    ACTION_BONUS_POLICY_UPDATED = 'bonus_policy_updated'
    ACTION_COMPANY_UPDATED = 'company_updated'
    ACTION_MEMBER_INVITED = 'member_invited'
    ACTION_MEMBER_JOINED = 'member_joined'
    ACTION_MEMBER_INVITE_REVOKED = 'member_invite_revoked'
    ACTION_MEMBER_ROLE_CHANGED = 'member_role_changed'
    ACTION_MEMBER_REMOVED = 'member_removed'

    ACTION_CHOICES = [
        (ACTION_PROPOSAL_CREATED, 'Pedido criado'),
        (ACTION_PROPOSAL_APPROVED, 'Pedido aprovado'),
        (ACTION_PROPOSAL_REJECTED, 'Pedido recusado'),
        (ACTION_BORDERO_EMITTED, 'Borderô emitido'),
        (ACTION_BORDERO_UPDATED, 'Borderô editado'),
        (ACTION_BORDERO_CANCELLED, 'Borderô cancelado'),
        (ACTION_BORDERO_RENEGOTIATED, 'Borderô renegociado'),
        (ACTION_BORDERO_EARLY_PAYOFF, 'Quitação antecipada'),
        (ACTION_BORDERO_DELETED, 'Borderô excluído'),
        (ACTION_BORDERO_TOKEN_ROTATED, 'Link do portal renovado'),
        (ACTION_PROMISSORY_SETTLED, 'Baixa de promissória'),
        (ACTION_PROMISSORY_BATCH_SETTLED, 'Baixa em lote'),
        (ACTION_PROMISSORY_REVERSED, 'Estorno de promissória'),
        (ACTION_TRANSACTION_REVERSED, 'Estorno de lançamento'),
        (ACTION_PROMISSORY_TOKEN_ROTATED, 'Link da promissória renovado'),
        (ACTION_DEBTOR_SCORE_ADJUSTED, 'Ajuste manual de score'),
        (ACTION_DEBTOR_BLOCK_TOGGLED, 'Bloqueio/Desbloqueio de cliente'),
        (ACTION_BONUS_POLICY_UPDATED, 'Política de bonificação alterada'),
        (ACTION_COMPANY_UPDATED, 'Configurações/PIX da carteira alterados'),
        (ACTION_MEMBER_INVITED, 'Convite de equipe gerado'),
        (ACTION_MEMBER_JOINED, 'Membro ingressou na equipe'),
        (ACTION_MEMBER_INVITE_REVOKED, 'Convite de equipe revogado'),
        (ACTION_MEMBER_ROLE_CHANGED, 'Papel de membro alterado'),
        (ACTION_MEMBER_REMOVED, 'Membro removido da equipe'),
    ]

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name='audit_logs',
        verbose_name='Empresa / Carteira',
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='audit_logs',
        verbose_name='Usuário',
    )
    actor_username = models.CharField('Login do usuário', max_length=150, blank=True, default='')
    action = models.CharField('Ação', max_length=64, choices=ACTION_CHOICES)
    target_type = models.CharField('Tipo de objeto', max_length=48, blank=True, default='')
    target_id = models.CharField('ID do objeto', max_length=64, blank=True, default='')
    target_label = models.CharField('Objeto', max_length=200, blank=True, default='')
    before_data = models.JSONField('Estado anterior', default=dict, blank=True)
    after_data = models.JSONField('Estado posterior', default=dict, blank=True)
    ip_address = models.GenericIPAddressField('Endereço IP', null=True, blank=True)
    created_at = models.DateTimeField('Registrado em', auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Registro de Auditoria'
        verbose_name_plural = 'Registros de Auditoria'
        indexes = [
            models.Index(fields=['company', '-created_at'], name='audit_company_created_idx'),
            models.Index(
                fields=['company', 'action', '-created_at'],
                name='audit_comp_act_created_idx',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError('Registros de AuditLog são imutáveis e não podem ser alterados.')
        if self.actor_id and not self.actor_username:
            self.actor_username = getattr(self.actor, 'username', '') or ''
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('Registros de AuditLog são imutáveis e não podem ser removidos.')

    @property
    def has_actor(self) -> bool:
        return bool(self.actor_username or self.actor_id)

    @property
    def actor_display(self) -> str:
        if self.actor_username:
            return self.actor_username
        if self.actor_id:
            return self.actor.username
        return 'Sistema'

    @classmethod
    def _format_audit_value(cls, value) -> str:
        if isinstance(value, bool):
            return 'Sim' if value else 'Não'
        if value is None or value == '':
            return '—'
        if isinstance(value, str):
            mapped = cls.VALUE_LABELS_PT.get(value)
            if mapped is not None:
                return mapped
            if len(value) >= 10 and value[4:5] == '-' and value[7:8] == '-':
                try:
                    from datetime import date, datetime

                    if 'T' in value:
                        dt = datetime.fromisoformat(value)
                        if timezone.is_aware(dt):
                            dt = timezone.localtime(dt)
                        return dt.strftime('%d/%m/%Y %H:%M')
                    return date.fromisoformat(value[:10]).strftime('%d/%m/%Y')
                except ValueError:
                    pass
            return value
        if isinstance(value, list):
            return ', '.join(cls._format_audit_value(item) for item in value)
        return str(value)

    @classmethod
    def _format_audit_dict(cls, payload: dict | None) -> list[tuple[str, str]]:
        if not payload or not isinstance(payload, dict):
            return []
        result = []
        for raw_key, raw_val in payload.items():
            label = cls.FIELD_LABELS_PT.get(raw_key, raw_key.replace('_', ' ').capitalize())
            result.append((label, cls._format_audit_value(raw_val)))
        return result

    @property
    def formatted_before_items(self) -> list[tuple[str, str]]:
        return self._format_audit_dict(self.before_data)

    @property
    def formatted_after_items(self) -> list[tuple[str, str]]:
        return self._format_audit_dict(self.after_data)

    def __str__(self):
        return f'[{self.company.name}] {self.get_action_display()} — {self.target_label}'


