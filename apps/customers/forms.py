from decimal import Decimal

from django import forms
from django.forms import inlineformset_factory

from apps.loans.forms import BRLDecimalField
from apps.loans.validators import validate_kyc_document_file
from apps.users.forms import INPUT_CSS

from .models import BonusTierRule, CompanyBonusPolicy, Debtor, DebtorDocument
from .validators import format_cpf_cnpj, format_phone_br, normalize_digits, validate_cpf_cnpj

CHECKBOX_CSS = (
    'h-4 w-4 rounded border-slate-300 text-emerald-600 focus:ring-emerald-500/30'
)


class DebtorForm(forms.ModelForm):
    credit_limit = BRLDecimalField(
        label='Limite de crédito (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        placeholder='Sem limite individual',
        help_text=(
            'Teto máximo de exposição em aberto. Em branco usa o limite sugerido da faixa '
            'de score (se configurado) ou deixa sem limite.'
        ),
    )

    class Meta:
        model = Debtor
        fields = [
            'name',
            'document',
            'whatsapp',
            'email',
            'address',
            'trust_score',
            'credit_limit',
            'notes',
            'is_blocked',
        ]
        labels = {
            'name': 'Nome completo / Razão social',
            'document': 'CPF ou CNPJ',
            'whatsapp': 'WhatsApp',
            'email': 'E-mail',
            'address': 'Endereço completo',
            'trust_score': 'Score inicial de confiança (0 a 1000)',
            'credit_limit': 'Limite de crédito (R$)',
            'notes': 'Observações internas',
            'is_blocked': 'Bloquear cliente para novos empréstimos',
        }
        widgets = {
            'name': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Ex.: João da Silva',
                    'autofocus': True,
                }
            ),
            'document': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': '000.000.000-00 ou 00.000.000/0000-00',
                    'data-mask': 'cpf-cnpj',
                    'maxlength': '18',
                    'inputmode': 'numeric',
                    'autocomplete': 'off',
                }
            ),
            'whatsapp': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': '(11) 99999-9999',
                    'data-mask': 'phone',
                    'maxlength': '19',
                    'inputmode': 'tel',
                    'autocomplete': 'tel',
                }
            ),
            'email': forms.EmailInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'cliente@email.com',
                }
            ),
            'address': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Rua, número, bairro, cidade - UF',
                }
            ),
            'trust_score': forms.NumberInput(
                attrs={
                    'class': INPUT_CSS,
                    'min': '0',
                    'max': '1000',
                    'step': '10',
                }
            ),
            'notes': forms.Textarea(
                attrs={
                    'class': INPUT_CSS,
                    'rows': 3,
                    'placeholder': 'Referências, profissão, limite informal, observações...',
                }
            ),
            'is_blocked': forms.CheckboxInput(
                attrs={
                    'class': (
                        'h-4 w-4 rounded border-slate-300 text-rose-600 '
                        'focus:ring-rose-500/30'
                    )
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        self.company = kwargs.pop('company', None)
        self.can_manage = kwargs.pop('can_manage', True)
        super().__init__(*args, **kwargs)
        if not self.can_manage:
            self.fields.pop('is_blocked', None)
        if self.instance and self.instance.pk:
            if self.instance.document:
                self.initial['document'] = format_cpf_cnpj(self.instance.document)
            # Após criado, score só muda por histórico ou ajuste manual auditado
            self.fields['trust_score'].disabled = True
            self.fields['trust_score'].help_text = (
                'Alterado automaticamente pelo histórico de pagamentos ou via '
                'ajuste manual auditado na Ficha do Cliente.'
            )

    def clean_whatsapp(self):
        raw = self.cleaned_data.get('whatsapp', '')
        return format_phone_br(raw)

    def clean_document(self):
        raw = self.cleaned_data.get('document', '')
        validate_cpf_cnpj(raw)
        digits = normalize_digits(raw)
        if digits and self.company is not None:
            qs = Debtor.objects.filter(company=self.company, document=digits)
            if self.instance and self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise forms.ValidationError(
                    'Já existe um cliente cadastrado com este CPF/CNPJ nesta carteira.'
                )
        return digits


class QuickDebtorForm(forms.ModelForm):
    """Cadastro rápido inline de cliente a partir do formulário de Pedido/Borderô."""

    class Meta:
        model = Debtor
        fields = ['name', 'document', 'whatsapp', 'email']
        labels = {
            'name': 'Nome completo / Razão social',
            'document': 'CPF ou CNPJ (opcional)',
            'whatsapp': 'WhatsApp (opcional)',
            'email': 'E-mail (opcional)',
        }
        widgets = {
            'name': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Ex.: João da Silva',
                    'autocomplete': 'off',
                }
            ),
            'document': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': '000.000.000-00 ou 00.000.000/0000-00',
                    'data-mask': 'cpf-cnpj',
                    'maxlength': '18',
                    'inputmode': 'numeric',
                    'autocomplete': 'off',
                }
            ),
            'whatsapp': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': '(11) 99999-9999',
                    'data-mask': 'phone',
                    'maxlength': '19',
                    'inputmode': 'tel',
                    'autocomplete': 'tel',
                }
            ),
            'email': forms.EmailInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'cliente@email.com',
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        self.company = kwargs.pop('company', None)
        super().__init__(*args, **kwargs)

    def clean_whatsapp(self):
        return format_phone_br(self.cleaned_data.get('whatsapp', ''))

    def clean_document(self):
        raw = self.cleaned_data.get('document', '')
        validate_cpf_cnpj(raw)
        digits = normalize_digits(raw)
        if digits and self.company is not None:
            if Debtor.objects.filter(company=self.company, document=digits).exists():
                raise forms.ValidationError(
                    'Já existe um cliente cadastrado com este CPF/CNPJ nesta carteira.'
                )
        return digits


class ManualTrustAdjustmentForm(forms.Form):
    delta = forms.IntegerField(
        label='Variação de pontos (-200 a +200)',
        min_value=-200,
        max_value=200,
        widget=forms.NumberInput(
            attrs={
                'class': INPUT_CSS,
                'placeholder': 'Ex.: +50 ou -30',
            }
        ),
    )
    reason = forms.CharField(
        label='Justificativa obrigatória',
        max_length=255,
        widget=forms.TextInput(
            attrs={
                'class': INPUT_CSS,
                'placeholder': 'Ex.: Referência comercial comprovada / acordo cumprido',
            }
        ),
    )

    def clean_delta(self):
        val = self.cleaned_data['delta']
        if val == 0:
            raise forms.ValidationError('Informe um valor positivo ou negativo diferente de zero.')
        return val


class CompanyBonusPolicyForm(forms.ModelForm):
    class Meta:
        model = CompanyBonusPolicy
        fields = [
            'is_enabled',
            'discount_mode',
            'min_interest_rate_floor',
            'require_zero_overdue',
        ]
        widgets = {
            'is_enabled': forms.CheckboxInput(attrs={'class': CHECKBOX_CSS}),
            'discount_mode': forms.Select(attrs={'class': INPUT_CSS}),
            'min_interest_rate_floor': forms.NumberInput(
                attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0'}
            ),
            'require_zero_overdue': forms.CheckboxInput(attrs={'class': CHECKBOX_CSS}),
        }


class BonusTierRuleForm(forms.ModelForm):
    suggested_credit_limit = BRLDecimalField(
        label='Limite sugerido (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        placeholder='Opcional',
    )

    class Meta:
        model = BonusTierRule
        fields = ['label', 'min_score', 'discount_value', 'suggested_credit_limit', 'is_active']
        help_texts = {
            'discount_value': '',
        }
        widgets = {
            'label': forms.TextInput(
                attrs={'class': INPUT_CSS, 'placeholder': 'Ex.: Bom Pagador'}
            ),
            'min_score': forms.NumberInput(
                attrs={'class': INPUT_CSS, 'min': '0', 'max': '1000'}
            ),
            'discount_value': forms.NumberInput(
                attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0.01'}
            ),
            'is_active': forms.CheckboxInput(attrs={'class': CHECKBOX_CSS}),
        }

    def has_changed(self):
        if not self.instance.pk:
            prefix = f'{self.prefix}-' if self.prefix else ''
            main_fields = ('label', 'min_score', 'discount_value', 'suggested_credit_limit')
            if all(not (self.data.get(f'{prefix}{f}') or '').strip() for f in main_fields):
                return False
        return super().has_changed()


BonusTierRuleFormSet = inlineformset_factory(
    CompanyBonusPolicy,
    BonusTierRule,
    form=BonusTierRuleForm,
    extra=1,
    can_delete=True,
)


class DebtorDocumentForm(forms.ModelForm):
    """Upload privado de documento KYC na Ficha do Cliente."""

    file = forms.FileField(
        label='Arquivo (JPG, PNG, WEBP ou PDF — máx. 5 MB)',
        required=True,
        validators=[validate_kyc_document_file],
        widget=forms.ClearableFileInput(
            attrs={
                'accept': '.jpg,.jpeg,.png,.webp,.pdf',
                'class': (
                    'block w-full min-w-0 max-w-full overflow-hidden min-h-[44px] rounded-xl '
                    'border border-slate-300 bg-white px-3 py-2 text-xs text-slate-700 '
                    'file:mr-3 file:rounded-lg file:border-0 file:bg-slate-100 '
                    'file:px-3 file:py-1.5 file:text-xs file:font-semibold file:text-slate-800 '
                    'hover:file:bg-slate-200 focus:border-emerald-500 focus:outline-none '
                    'focus:ring-2 focus:ring-emerald-500/20'
                ),
            }
        ),
    )

    class Meta:
        model = DebtorDocument
        fields = ['doc_type', 'title', 'file', 'notes']
        labels = {
            'doc_type': 'Tipo de documento',
            'title': 'Identificação (opcional)',
            'notes': 'Observações (opcional)',
        }
        widgets = {
            'doc_type': forms.Select(attrs={'class': INPUT_CSS}),
            'title': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Ex.: CNH frente e verso, Conta de luz 04/2026',
                }
            ),
            'notes': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Ex.: Validado presencialmente na liberação',
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['title'].required = False

    def clean_title(self):
        return (self.cleaned_data.get('title') or '').strip()

    def clean_notes(self):
        return (self.cleaned_data.get('notes') or '').strip()

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('title') and cleaned.get('doc_type'):
            cleaned['title'] = dict(DebtorDocument.DOC_TYPE_CHOICES).get(
                cleaned['doc_type'], 'Documento KYC'
            )
        return cleaned
