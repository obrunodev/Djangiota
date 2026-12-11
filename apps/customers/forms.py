from django import forms

from apps.users.forms import INPUT_CSS

from .models import Debtor
from .validators import format_cpf_cnpj, normalize_digits, validate_cpf_cnpj


class DebtorForm(forms.ModelForm):
    class Meta:
        model = Debtor
        fields = [
            'name',
            'document',
            'whatsapp',
            'email',
            'address',
            'trust_level',
            'notes',
            'is_blocked',
        ]
        labels = {
            'name': 'Nome completo / Razão social',
            'document': 'CPF ou CNPJ',
            'whatsapp': 'WhatsApp',
            'email': 'E-mail',
            'address': 'Endereço completo',
            'trust_level': 'Nível de confiança inicial',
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
                }
            ),
            'whatsapp': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': '+55 11 99999-9999',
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
            'trust_level': forms.Select(attrs={'class': INPUT_CSS}),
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
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and self.instance.document:
            self.initial['document'] = format_cpf_cnpj(self.instance.document)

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
