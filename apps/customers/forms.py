from django import forms

from apps.users.forms import INPUT_CSS

from .models import Debtor


class DebtorForm(forms.ModelForm):
    class Meta:
        model = Debtor
        fields = ['name', 'whatsapp', 'trust_level']
        labels = {
            'name': 'Nome completo',
            'whatsapp': 'WhatsApp',
            'trust_level': 'Nível de confiança inicial',
        }
        widgets = {
            'name': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Ex.: João da Silva',
                    'autofocus': True,
                }
            ),
            'whatsapp': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': '+55 11 99999-9999',
                }
            ),
            'trust_level': forms.Select(attrs={'class': INPUT_CSS}),
        }
