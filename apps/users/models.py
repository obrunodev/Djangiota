from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils.text import slugify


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
    user = models.ForeignKey('User', on_delete=models.CASCADE, related_name='company_memberships')
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='memberships')
    role = models.CharField(max_length=50, blank=True, default='member')
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'company')
        ordering = ['company__name']

    def __str__(self):
        return f'{self.user.username} @ {self.company.name}'


