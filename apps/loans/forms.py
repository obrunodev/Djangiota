from datetime import timedelta
from decimal import Decimal

from django import forms
from django.utils import timezone

from apps.users.forms import INPUT_CSS

from .models import Loan, LoanPayment
from .services.calculator import BorderoCalculatorService


class BorderoForm(forms.ModelForm):
    """Formulário para Pedido de Empréstimo ou Emissão/Edição de Borderô."""

    skip_bonus = forms.BooleanField(
        label='Não aplicar bonificação de bom pagante nesta operação',
        required=False,
        widget=forms.CheckboxInput(
            attrs={
                'class': (
                    'h-4 w-4 rounded border-slate-300 text-amber-600 '
                    'focus:ring-amber-500/30'
                )
            }
        ),
    )

    class Meta:
        model = Loan
        fields = [
            'debtor',
            'amount_borrowed',
            'loan_date',
            'first_payment_date',
            'interest_type',
            'interest_rate',
            'installment_frequency',
            'num_installments',
            'late_fee_percent',
            'daily_interest_percent',
            'purpose',
            'notes',
        ]
        labels = {
            'debtor': 'Cliente (Sacado)',
            'amount_borrowed': 'Valor principal (R$)',
            'loan_date': 'Data da operação',
            'first_payment_date': '1º Vencimento',
            'interest_type': 'Modalidade de juros',
            'interest_rate': 'Taxa de juros base (%)',
            'installment_frequency': 'Periodicidade',
            'num_installments': 'Qtd. de Notas Promissórias',
            'late_fee_percent': 'Multa por atraso (%)',
            'daily_interest_percent': 'Mora diária (%)',
            'purpose': 'Finalidade',
            'notes': 'Observações',
        }
        widgets = {
            'debtor': forms.Select(attrs={'class': INPUT_CSS}),
            'amount_borrowed': forms.NumberInput(
                attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0.01', 'placeholder': '1000.00'}
            ),
            'loan_date': forms.DateInput(attrs={'type': 'date', 'class': INPUT_CSS}),
            'first_payment_date': forms.DateInput(attrs={'type': 'date', 'class': INPUT_CSS}),
            'interest_type': forms.Select(attrs={'class': INPUT_CSS}),
            'interest_rate': forms.NumberInput(
                attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0', 'placeholder': 'Ex.: 8.00'}
            ),
            'installment_frequency': forms.Select(attrs={'class': INPUT_CSS}),
            'num_installments': forms.NumberInput(
                attrs={'class': INPUT_CSS, 'min': '1', 'max': '120'}
            ),
            'late_fee_percent': forms.NumberInput(
                attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0'}
            ),
            'daily_interest_percent': forms.NumberInput(
                attrs={'class': INPUT_CSS, 'step': '0.001', 'min': '0'}
            ),
            'purpose': forms.TextInput(
                attrs={'class': INPUT_CSS, 'placeholder': 'Ex.: Capital de giro, emergência...'}
            ),
            'notes': forms.Textarea(attrs={'class': INPUT_CSS, 'rows': 3}),
        }

    LOCKED_WHEN_PAID_FIELDS = (
        'debtor',
        'amount_borrowed',
        'loan_date',
        'first_payment_date',
        'interest_type',
        'interest_rate',
        'installment_frequency',
        'num_installments',
    )

    def __init__(self, *args, **kwargs):
        self.company = kwargs.pop('company', None)
        self.allow_debtor_change = kwargs.pop('allow_debtor_change', True)
        super().__init__(*args, **kwargs)

        if self.company is not None:
            self.fields['debtor'].queryset = self.company.debtors.all()
        else:
            self.fields['debtor'].queryset = self.fields['debtor'].queryset.none()

        if not self.instance.pk:
            today = timezone.localdate()
            self.initial.setdefault('loan_date', today.isoformat())
            self.initial.setdefault('first_payment_date', (today + timedelta(days=30)).isoformat())
            self.initial.setdefault('interest_rate', Decimal('8.00'))
            self.initial.setdefault('num_installments', 3)

        if not self.allow_debtor_change:
            self.fields['debtor'].disabled = True

        self.is_structurally_locked = bool(
            self.instance.pk and self.instance.has_paid_installments
        )
        if self.is_structurally_locked:
            for field_name in self.LOCKED_WHEN_PAID_FIELDS:
                self.fields[field_name].disabled = True
            self.fields['skip_bonus'].disabled = True

    def clean_debtor(self):
        debtor = self.cleaned_data['debtor']
        if self.company is None or debtor.company_id != self.company.id:
            raise forms.ValidationError('Selecione um cliente pertencente à empresa ativa.')
        if not self.instance.pk and debtor.is_blocked:
            raise forms.ValidationError(
                f'O cliente "{debtor.name}" está bloqueado para novos créditos.'
            )
        return debtor

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned

        amount = cleaned.get('amount_borrowed')
        rate = cleaned.get('interest_rate')
        installments = cleaned.get('num_installments')
        loan_date = cleaned.get('loan_date')
        first_date = cleaned.get('first_payment_date')
        interest_type = cleaned.get('interest_type') or Loan.INTEREST_SIMPLE_MONTHLY
        frequency = cleaned.get('installment_frequency') or Loan.FREQ_MONTHLY

        if all(v is not None for v in (amount, rate, installments, loan_date, first_date)):
            try:
                calc = BorderoCalculatorService.calculate(
                    amount_borrowed=amount,
                    base_interest_rate=rate,
                    num_installments=installments,
                    loan_date=loan_date,
                    first_payment_date=first_date,
                    interest_type=interest_type,
                    installment_frequency=frequency,
                )
                cleaned['num_installments'] = calc.num_installments
                self.calculated_preview = calc
            except ValueError as exc:
                raise forms.ValidationError(str(exc))
        return cleaned


class ProposalRejectForm(forms.Form):
    rejection_reason = forms.CharField(
        label='Motivo da recusa',
        required=True,
        widget=forms.Textarea(
            attrs={
                'class': INPUT_CSS,
                'rows': 3,
                'placeholder': 'Ex.: Cliente com pendências em aberto ou valor acima do limite.',
            }
        ),
    )


class PromissorySettleForm(forms.Form):
    """Formulário para dar baixa (total ou parcial) em uma Nota Promissória."""

    received_amount = forms.DecimalField(
        label='Valor recebido agora (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        widget=forms.NumberInput(attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0.01'}),
    )
    paid_date = forms.DateField(
        label='Data do recebimento',
        widget=forms.DateInput(attrs={'type': 'date', 'class': INPUT_CSS}),
    )
    late_fee_amount = forms.DecimalField(
        label='Multa / Mora (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        initial=Decimal('0.00'),
        widget=forms.NumberInput(attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0'}),
    )
    discount_amount = forms.DecimalField(
        label='Desconto concedido (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        initial=Decimal('0.00'),
        widget=forms.NumberInput(attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0'}),
    )
    payment_method = forms.ChoiceField(
        label='Forma de pagamento',
        choices=LoanPayment.PAYMENT_METHOD_CHOICES,
        initial=LoanPayment.METHOD_PIX,
        widget=forms.Select(attrs={'class': INPUT_CSS}),
    )
    notes = forms.CharField(
        label='Observações do recebimento',
        required=False,
        widget=forms.Textarea(
            attrs={
                'class': INPUT_CSS,
                'rows': 2,
                'placeholder': 'Ex.: Comprovante PIX recebido às 14h...',
            }
        ),
    )

    def clean_late_fee_amount(self):
        return self.cleaned_data.get('late_fee_amount') or Decimal('0.00')

    def clean_discount_amount(self):
        return self.cleaned_data.get('discount_amount') or Decimal('0.00')


# Aliases para retrocompatibilidade
LoanForm = BorderoForm
