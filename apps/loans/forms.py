from django import forms
from django.forms import inlineformset_factory

from apps.users.forms import INPUT_CSS

from .models import Loan, LoanPayment


class LoanForm(forms.ModelForm):
    """Form para criar/editar empréstimos"""

    class Meta:
        model = Loan
        fields = [
            'debtor',
            'amount_borrowed',
            'loan_date',
            'due_date',
            'interest_rate',
            'num_installments',
            'first_payment_date',
            'status',
            'notes',
        ]
        labels = {
            'debtor': 'Cliente (Sacado)',
            'amount_borrowed': 'Valor emprestado (R$)',
            'loan_date': 'Data do empréstimo',
            'due_date': 'Data de vencimento',
            'interest_rate': 'Taxa de juros (%)',
            'num_installments': 'Número de parcelas',
            'first_payment_date': 'Data do primeiro pagamento',
            'status': 'Status',
            'notes': 'Observações',
        }
        widgets = {
            'loan_date': forms.DateInput(attrs={'type': 'date', 'class': INPUT_CSS}),
            'due_date': forms.DateInput(attrs={'type': 'date', 'class': INPUT_CSS}),
            'first_payment_date': forms.DateInput(attrs={'type': 'date', 'class': INPUT_CSS}),
            'debtor': forms.Select(attrs={'class': INPUT_CSS}),
            'amount_borrowed': forms.NumberInput(attrs={'class': INPUT_CSS, 'step': '0.01'}),
            'interest_rate': forms.NumberInput(
                attrs={'class': INPUT_CSS, 'step': '0.01', 'placeholder': 'Ex: 5.00'}
            ),
            'num_installments': forms.NumberInput(attrs={'class': INPUT_CSS, 'min': '1'}),
            'status': forms.Select(attrs={'class': INPUT_CSS}),
            'notes': forms.Textarea(attrs={'class': INPUT_CSS, 'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        self.company = kwargs.pop('company', None)
        super().__init__(*args, **kwargs)

        if self.company is not None:
            self.fields['debtor'].queryset = self.company.debtors.all()
        else:
            self.fields['debtor'].queryset = self.fields['debtor'].queryset.none()

    def clean_debtor(self):
        debtor = self.cleaned_data['debtor']
        if self.company is None or debtor.company_id != self.company.id:
            raise forms.ValidationError('Selecione um cliente pertencente à empresa ativa.')
        return debtor


class LoanPaymentForm(forms.ModelForm):
    """Form para registrar pagamentos"""

    class Meta:
        model = LoanPayment
        fields = [
            'status',
            'paid_date',
            'paid_amount',
            'notes',
        ]
        labels = {
            'status': 'Status da parcela',
            'paid_date': 'Data de pagamento',
            'paid_amount': 'Valor pago (R$)',
            'notes': 'Observações',
        }
        widgets = {
            'paid_date': forms.DateInput(attrs={'type': 'date', 'class': INPUT_CSS}),
            'paid_amount': forms.NumberInput(attrs={'class': INPUT_CSS, 'step': '0.01'}),
            'status': forms.Select(attrs={'class': INPUT_CSS}),
            'notes': forms.Textarea(attrs={'class': INPUT_CSS, 'rows': 2}),
        }


LoanPaymentFormSet = inlineformset_factory(
    Loan,
    LoanPayment,
    form=LoanPaymentForm,
    extra=1,
    can_delete=True,
)
