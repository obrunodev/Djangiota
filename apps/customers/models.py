from django.db import models
from django.db.models import Q

from .validators import build_whatsapp_url, format_cpf_cnpj, normalize_digits, validate_cpf_cnpj


class Debtor(models.Model):
    TRUST_LEVEL_LOW = 'low'
    TRUST_LEVEL_MEDIUM = 'medium'
    TRUST_LEVEL_HIGH = 'high'

    TRUST_LEVEL_CHOICES = [
        (TRUST_LEVEL_LOW, 'Baixo'),
        (TRUST_LEVEL_MEDIUM, 'Médio'),
        (TRUST_LEVEL_HIGH, 'Alto'),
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

    def save(self, *args, **kwargs):
        self.document = normalize_digits(self.document)
        super().save(*args, **kwargs)

    @property
    def formatted_document(self) -> str:
        return format_cpf_cnpj(self.document)

    @property
    def whatsapp_link(self) -> str:
        return build_whatsapp_url(self.whatsapp)

    def get_whatsapp_link(self, message: str = '') -> str:
        return build_whatsapp_url(self.whatsapp, message=message)

    def __str__(self):
        return self.name
