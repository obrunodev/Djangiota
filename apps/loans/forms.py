from datetime import timedelta
from decimal import Decimal

from django import forms
from django.utils import timezone

from apps.customers.validators import (
    format_cpf_cnpj,
    format_phone_br,
    normalize_digits,
    validate_cpf_cnpj,
)
from apps.users.forms import INPUT_CSS

from .models import CollectionInteraction, CollectionTemplate, Loan, LoanGuarantor, LoanPayment
from .services.calculator import BorderoCalculatorService
from .validators import validate_proof_file


def parse_brl_decimal_str(value):
    """Normaliza valores em formato BR (1.250,50) ou padrão (1250.50) para string decimal."""
    if value is None or isinstance(value, (int, float, Decimal)):
        return value
    raw = str(value).strip().replace('R$', '').replace(' ', '')
    if not raw:
        return raw
    if ',' in raw:
        raw = raw.replace('.', '').replace(',', '.')
    return raw


def format_brl_decimal(value) -> str:
    if value is None or value == '':
        return ''
    try:
        dec = Decimal(str(parse_brl_decimal_str(value))).quantize(Decimal('0.01'))
    except Exception:
        return str(value)
    return f'{dec:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')


class BRLDecimalField(forms.DecimalField):
    """DecimalField com máscara monetária brasileira (1.250,00) aceitando BR e ponto decimal."""

    def __init__(self, *args, placeholder='0,00', **kwargs):
        kwargs.setdefault(
            'widget',
            forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': placeholder,
                    'data-mask': 'currency',
                    'inputmode': 'decimal',
                    'autocomplete': 'off',
                }
            ),
        )
        super().__init__(*args, **kwargs)

    def to_python(self, value):
        return super().to_python(parse_brl_decimal_str(value))

    def prepare_value(self, value):
        if isinstance(value, str) and ',' in value:
            return value
        return format_brl_decimal(value)


class BorderoForm(forms.ModelForm):
    """Formulário para Pedido de Empréstimo ou Emissão/Edição de Borderô."""

    amount_borrowed = BRLDecimalField(
        label='Valor principal (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        placeholder='1.000,00',
    )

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
    override_credit_limit = forms.BooleanField(
        label='Autorizar excepcionalmente mesmo acima do limite de crédito do cliente',
        required=False,
        widget=forms.CheckboxInput(
            attrs={
                'class': (
                    'h-4 w-4 rounded border-slate-300 text-rose-600 '
                    'focus:ring-rose-500/30'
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
            'loan_date': forms.DateInput(
                format='%Y-%m-%d', attrs={'type': 'date', 'class': INPUT_CSS}
            ),
            'first_payment_date': forms.DateInput(
                format='%Y-%m-%d', attrs={'type': 'date', 'class': INPUT_CSS}
            ),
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
            self.instance.pk
            and (
                self.instance.has_paid_installments
                or self.instance.is_renegotiation
                or self.instance.status
                in {
                    Loan.STATUS_PAID,
                    Loan.STATUS_CANCELLED,
                    Loan.STATUS_REJECTED,
                    Loan.STATUS_RENEGOTIATED,
                }
            )
        )
        if self.is_structurally_locked:
            for field_name in self.LOCKED_WHEN_PAID_FIELDS:
                self.fields[field_name].disabled = True
            self.fields['skip_bonus'].disabled = True
            self.fields['override_credit_limit'].disabled = True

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


class BorderoCancelForm(forms.Form):
    cancellation_reason = forms.CharField(
        label='Motivo do cancelamento',
        required=True,
        widget=forms.Textarea(
            attrs={
                'class': INPUT_CSS,
                'rows': 3,
                'placeholder': (
                    'Ex.: Desistência do cliente antes da liberação ou erro operacional.'
                ),
            }
        ),
    )


class PromissorySettleForm(forms.Form):
    """Formulário para dar baixa (total ou parcial) em uma Nota Promissória."""

    received_amount = BRLDecimalField(
        label='Valor recebido agora (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        placeholder='0,00',
    )
    paid_date = forms.DateField(
        label='Data do recebimento',
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': INPUT_CSS}),
    )
    late_fee_amount = BRLDecimalField(
        label='Multa / Mora (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        initial=Decimal('0.00'),
        placeholder='0,00',
    )
    discount_amount = BRLDecimalField(
        label='Desconto concedido (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        initial=Decimal('0.00'),
        placeholder='0,00',
    )
    payment_method = forms.ChoiceField(
        label='Forma de pagamento',
        choices=LoanPayment.PAYMENT_METHOD_CHOICES,
        initial=LoanPayment.METHOD_PIX,
        widget=forms.Select(attrs={'class': INPUT_CSS}),
    )
    proof_file = forms.FileField(
        label='Comprovante digital (opcional)',
        required=False,
        validators=[validate_proof_file],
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
    idempotency_token = forms.CharField(
        required=False,
        max_length=64,
        widget=forms.HiddenInput(),
    )

    def clean_late_fee_amount(self):
        return self.cleaned_data.get('late_fee_amount') or Decimal('0.00')

    def clean_discount_amount(self):
        return self.cleaned_data.get('discount_amount') or Decimal('0.00')


class PromissoryBatchSettleForm(forms.Form):
    """Formulário para quitação em lote de múltiplas Notas Promissórias em aberto."""

    paid_date = forms.DateField(
        label='Data do recebimento',
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': INPUT_CSS}),
    )
    payment_method = forms.ChoiceField(
        label='Forma de pagamento',
        choices=LoanPayment.PAYMENT_METHOD_CHOICES,
        initial=LoanPayment.METHOD_PIX,
        widget=forms.Select(attrs={'class': INPUT_CSS}),
    )
    apply_suggested_fees = forms.BooleanField(
        label='Incluir multa/mora sugerida nos títulos atrasados',
        required=False,
        initial=True,
    )
    notes = forms.CharField(
        label='Observações do lote',
        required=False,
        max_length=255,
    )


class BorderoRenegotiationForm(forms.Form):
    """Formulário formal de renegociação / refinanciamento de Borderô."""

    loan_date = forms.DateField(
        label='Data do acordo',
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': INPUT_CSS}),
    )
    charges_amount = BRLDecimalField(
        label='Encargos / Multa e mora incluídos (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        initial=Decimal('0.00'),
        placeholder='0,00',
    )
    discount_amount = BRLDecimalField(
        label='Desconto concedido no acordo (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        initial=Decimal('0.00'),
        placeholder='0,00',
    )
    entry_amount = BRLDecimalField(
        label='Entrada / Sinal pago no ato (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        initial=Decimal('0.00'),
        placeholder='0,00',
    )
    entry_payment_method = forms.ChoiceField(
        label='Forma de pagamento da entrada',
        choices=LoanPayment.PAYMENT_METHOD_CHOICES,
        initial=LoanPayment.METHOD_PIX,
        required=False,
        widget=forms.Select(attrs={'class': INPUT_CSS}),
    )
    interest_type = forms.ChoiceField(
        label='Modalidade de juros do novo contrato',
        choices=Loan.INTEREST_TYPE_CHOICES,
        initial=Loan.INTEREST_SIMPLE_MONTHLY,
        widget=forms.Select(attrs={'class': INPUT_CSS}),
    )
    interest_rate = forms.DecimalField(
        label='Taxa de juros do acordo (%)',
        max_digits=5,
        decimal_places=2,
        min_value=Decimal('0.00'),
        max_value=Decimal('99.99'),
        widget=forms.NumberInput(
            attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0', 'max': '99.99'}
        ),
    )
    installment_frequency = forms.ChoiceField(
        label='Periodicidade das novas parcelas',
        choices=Loan.FREQUENCY_CHOICES,
        initial=Loan.FREQ_MONTHLY,
        widget=forms.Select(attrs={'class': INPUT_CSS}),
    )
    num_installments = forms.IntegerField(
        label='Qtd. de novas promissórias',
        min_value=1,
        max_value=120,
        widget=forms.NumberInput(attrs={'class': INPUT_CSS, 'min': '1', 'max': '120'}),
    )
    first_payment_date = forms.DateField(
        label='1º Vencimento do novo acordo',
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': INPUT_CSS}),
    )
    late_fee_percent = forms.DecimalField(
        label='Multa por atraso (%)',
        max_digits=5,
        decimal_places=2,
        min_value=Decimal('0.00'),
        max_value=Decimal('99.99'),
        widget=forms.NumberInput(
            attrs={'class': INPUT_CSS, 'step': '0.01', 'min': '0', 'max': '99.99'}
        ),
    )
    daily_interest_percent = forms.DecimalField(
        label='Mora diária (%)',
        max_digits=5,
        decimal_places=3,
        min_value=Decimal('0.000'),
        max_value=Decimal('99.999'),
        widget=forms.NumberInput(
            attrs={'class': INPUT_CSS, 'step': '0.001', 'min': '0', 'max': '99.999'}
        ),
    )
    notes = forms.CharField(
        label='Termos / Observações do acordo',
        required=False,
        widget=forms.Textarea(
            attrs={
                'class': INPUT_CSS,
                'rows': 3,
                'placeholder': (
                    'Ex.: Acordo fechado via WhatsApp com entrada PIX e alongamento em 6x...'
                ),
            }
        ),
    )

    def clean_charges_amount(self):
        return self.cleaned_data.get('charges_amount') or Decimal('0.00')

    def clean_discount_amount(self):
        return self.cleaned_data.get('discount_amount') or Decimal('0.00')

    def clean_entry_amount(self):
        return self.cleaned_data.get('entry_amount') or Decimal('0.00')

    def clean_entry_payment_method(self):
        return self.cleaned_data.get('entry_payment_method') or LoanPayment.METHOD_PIX


class BorderoEarlyPayoffForm(forms.Form):
    """Formulário para simulação e liquidação antecipada integral de um Borderô."""

    payoff_date = forms.DateField(
        label='Data da quitação',
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': INPUT_CSS}),
    )
    payment_method = forms.ChoiceField(
        label='Forma de pagamento',
        choices=LoanPayment.PAYMENT_METHOD_CHOICES,
        initial=LoanPayment.METHOD_PIX,
        widget=forms.Select(attrs={'class': INPUT_CSS}),
    )
    include_overdue_fees = forms.BooleanField(
        label='Incluir multa/mora sugerida nas parcelas já vencidas',
        required=False,
        initial=True,
        widget=forms.CheckboxInput(
            attrs={
                'class': (
                    'h-4 w-4 rounded border-slate-300 text-emerald-600 '
                    'focus:ring-emerald-500/30'
                )
            }
        ),
    )
    notes = forms.CharField(
        label='Observações da quitação antecipada',
        required=False,
        widget=forms.Textarea(
            attrs={
                'class': INPUT_CSS,
                'rows': 2,
                'placeholder': 'Ex.: Quitação total via PIX com desconto dos juros futuros...',
            }
        ),
    )


class PaymentByDebtorSelect(forms.Select):
    """Select que anexa data-debtor-id nas opções de promissória sem queries extras."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs
        )
        instance = getattr(value, 'instance', None)
        if instance is not None and getattr(instance, 'loan', None) is not None:
            option['attrs']['data-debtor-id'] = str(instance.loan.debtor_id)
        return option


class CollectionInteractionForm(forms.Form):
    """Formulário rápido para registrar contato de cobrança ou Promessa de Pagamento (PTP)."""

    debtor = forms.ModelChoiceField(
        label='Cliente (Sacado)',
        queryset=None,
        widget=forms.Select(
            attrs={'class': INPUT_CSS, 'x-model': 'selectedDebtor', '@change': 'onDebtorChange()'}
        ),
    )
    payment = forms.ModelChoiceField(
        label='Nota Promissória (opcional)',
        queryset=LoanPayment.objects.none(),
        required=False,
        empty_label='Contato geral do cliente (sem parcela específica)',
        widget=PaymentByDebtorSelect(attrs={'class': INPUT_CSS, 'x-ref': 'paymentSelect'}),
    )
    channel = forms.ChoiceField(
        label='Canal de contato',
        choices=CollectionInteraction.CHANNEL_CHOICES,
        initial=CollectionInteraction.CHANNEL_WHATSAPP,
        widget=forms.Select(attrs={'class': INPUT_CSS}),
    )
    outcome = forms.ChoiceField(
        label='Resultado do contato',
        choices=CollectionInteraction.OUTCOME_CHOICES,
        initial=CollectionInteraction.OUTCOME_PROMISED,
        widget=forms.Select(attrs={'class': INPUT_CSS, 'x-model': 'outcome'}),
    )
    promised_date = forms.DateField(
        label='Data prometida',
        required=False,
        widget=forms.DateInput(
            format='%Y-%m-%d',
            attrs={
                'type': 'date',
                'class': INPUT_CSS,
                ':required': "outcome === 'promised_to_pay'",
            },
        ),
    )
    promised_amount = BRLDecimalField(
        label='Valor prometido (R$)',
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        required=False,
        placeholder='Opcional (ex.: 350,00)',
    )
    notes = forms.CharField(
        label='Resumo / Observações do contato',
        required=False,
        widget=forms.Textarea(
            attrs={
                'class': INPUT_CSS,
                'rows': 3,
                'placeholder': 'Ex.: Cliente confirmou PIX na sexta-feira após receber salário...',
            }
        ),
    )

    def __init__(self, *args, company=None, debtor=None, payment=None, loan=None, **kwargs):
        from apps.customers.models import Debtor

        # Limpa dados residuais de promessa quando o resultado não é promessa de pagamento
        if args and args[0] is not None:
            raw_data = args[0]
            if (raw_data.get('outcome') or '').strip() != CollectionInteraction.OUTCOME_PROMISED:
                sanitized = raw_data.copy()
                sanitized['promised_date'] = ''
                sanitized['promised_amount'] = ''
                args = (sanitized, *args[1:])
        elif 'data' in kwargs and kwargs['data'] is not None:
            raw_data = kwargs['data']
            if (raw_data.get('outcome') or '').strip() != CollectionInteraction.OUTCOME_PROMISED:
                sanitized = raw_data.copy()
                sanitized['promised_date'] = ''
                sanitized['promised_amount'] = ''
                kwargs['data'] = sanitized

        self.company = company
        self.fixed_debtor = debtor
        self.fixed_payment = payment
        self.fixed_loan = loan
        super().__init__(*args, **kwargs)

        if company is not None:
            self.fields['debtor'].queryset = company.debtors.order_by('name', 'id')
        else:
            self.fields['debtor'].queryset = Debtor.objects.none()

        if payment is not None:
            self.fields['debtor'].initial = payment.loan.debtor_id
            self.fields['payment'].queryset = LoanPayment.objects.filter(
                pk=payment.pk, loan__company=company
            ).select_related('loan')
            self.fields['payment'].initial = payment.pk
            if (
                not self.is_bound
                and not self.initial.get('promised_amount')
                and payment.is_open
                and payment.remaining_amount > Decimal('0.00')
            ):
                self.initial['promised_amount'] = payment.remaining_amount
        elif loan is not None and company is not None:
            self.fields['debtor'].initial = loan.debtor_id
            self.fields['payment'].queryset = (
                loan.payments.exclude(status=LoanPayment.STATUS_CANCELLED)
                .select_related('loan')
                .order_by('installment_number')
            )
            self.fields['payment'].help_text = (
                'Deixe em branco apenas para contato geral (visível na Ficha do Cliente).'
            )
        elif debtor is not None and company is not None:
            self.fields['debtor'].initial = debtor.pk
            self.fields['payment'].queryset = (
                LoanPayment.objects.filter(loan__company=company, loan__debtor=debtor)
                .exclude(status=LoanPayment.STATUS_CANCELLED)
                .select_related('loan')
                .order_by('due_date', 'id')
            )
        elif company is not None:
            self.fields['payment'].queryset = (
                LoanPayment.objects.filter(loan__company=company)
                .open_for_active_loans()
                .select_related('loan', 'loan__debtor')
                .order_by('loan__debtor__name', 'due_date', 'id')
            )

        if debtor is None and payment is None and loan is None:
            self.fields['payment'].label_from_instance = (
                lambda obj: (
                    f'{obj.loan.debtor.name} — {obj.display_code} '
                    f'(venc. {obj.due_date.strftime("%d/%m/%Y")} • '
                    f'saldo R$ {LoanPayment._fmt_brl(obj.remaining_amount)})'
                )
            )
        else:
            self.fields['payment'].label_from_instance = (
                lambda obj: (
                    f'{obj.display_code} ({obj.loan.display_code} • '
                    f'venc. {obj.due_date.strftime("%d/%m/%Y")} • '
                    f'saldo R$ {LoanPayment._fmt_brl(obj.remaining_amount)})'
                )
            )

    def clean(self):
        cleaned = super().clean()
        debtor = cleaned.get('debtor')
        payment = cleaned.get('payment')
        outcome = cleaned.get('outcome')
        promised_date = cleaned.get('promised_date')

        if debtor is not None and (self.company is None or debtor.company_id != self.company.pk):
            self.add_error('debtor', 'Selecione um cliente pertencente à carteira ativa.')

        if payment is not None:
            if self.company is None or payment.loan.company_id != self.company.pk:
                self.add_error('payment', 'Esta nota promissória não pertence à carteira ativa.')
            elif debtor is not None and payment.loan.debtor_id != debtor.pk:
                self.add_error(
                    'payment',
                    'A nota promissória selecionada não pertence ao cliente escolhido.',
                )

        if outcome == CollectionInteraction.OUTCOME_PROMISED:
            if not promised_date:
                self.add_error(
                    'promised_date',
                    'Informe a data combinada para a Promessa de Pagamento.',
                )
            if payment is not None and (
                not payment.is_open
                or payment.loan.status not in {Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE}
            ):
                self.add_error(
                    'payment',
                    'Não é possível registrar promessa de pagamento para uma nota '
                    'promissória já quitada ou cancelada.',
                )
        else:
            cleaned['promised_date'] = None
            cleaned['promised_amount'] = None

        return cleaned


class CollectionTemplateForm(forms.Form):
    """Formulário de edição de template de mensagem de cobrança por carteira."""

    category = forms.ChoiceField(
        choices=CollectionTemplate.CATEGORY_CHOICES,
        widget=forms.HiddenInput(),
    )
    title = forms.CharField(
        label='Título interno',
        max_length=120,
        widget=forms.TextInput(attrs={'class': INPUT_CSS}),
    )
    body = forms.CharField(
        label='Texto da mensagem',
        widget=forms.Textarea(
            attrs={
                'class': INPUT_CSS,
                'rows': 7,
                'placeholder': 'Olá {cliente}, lembrete referente à parcela {parcela}...',
            }
        ),
    )
    is_active = forms.BooleanField(
        label='Ativar modelo personalizado neste estágio (substitui o texto padrão)',
        required=False,
        widget=forms.CheckboxInput(
            attrs={
                'class': (
                    'h-4 w-4 rounded border-slate-300 text-emerald-600 '
                    'focus:ring-emerald-500/30'
                )
            }
        ),
    )

    def clean_title(self):
        val = (self.cleaned_data.get('title') or '').strip()
        if not val:
            raise forms.ValidationError('Informe um título para este template.')
        return val

    def clean_body(self):
        val = (self.cleaned_data.get('body') or '').strip()
        if not val:
            raise forms.ValidationError('O texto da mensagem não pode ficar vazio.')
        return val


class LoanGuarantorForm(forms.ModelForm):
    """Formulário opcional de Avalista / Fiador e Garantias vinculado ao Borderô."""

    class Meta:
        model = LoanGuarantor
        fields = ['name', 'document', 'whatsapp', 'address', 'collateral_description']
        labels = {
            'name': 'Nome completo do avalista',
            'document': 'CPF ou CNPJ do avalista',
            'whatsapp': 'WhatsApp do avalista',
            'address': 'Endereço do avalista',
            'collateral_description': 'Garantia / Bem dado em garantia',
        }
        widgets = {
            'name': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Ex.: Carlos Eduardo Souza',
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
            'address': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Rua, número, bairro, cidade - UF',
                }
            ),
            'collateral_description': forms.Textarea(
                attrs={
                    'class': INPUT_CSS,
                    'rows': 2,
                    'placeholder': (
                        'Ex.: Cheque caução nº 1234, veículo placa ABC-1D23, '
                        'equipamento comercial ou observação contratual...'
                    ),
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('prefix', 'guarantor')
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.required = False
        if self.instance and self.instance.pk and self.instance.document:
            self.initial['document'] = format_cpf_cnpj(self.instance.document)

    def clean_document(self):
        raw = self.cleaned_data.get('document', '')
        validate_cpf_cnpj(raw)
        return normalize_digits(raw)

    def clean_whatsapp(self):
        return format_phone_br(self.cleaned_data.get('whatsapp', ''))

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        name = (cleaned.get('name') or '').strip()
        document = (cleaned.get('document') or '').strip()
        whatsapp = (cleaned.get('whatsapp') or '').strip()
        address = (cleaned.get('address') or '').strip()
        if not name and any((document, whatsapp, address)):
            self.add_error(
                'name',
                'Informe o nome completo do avalista ao preencher CPF, WhatsApp ou endereço.',
            )
        return cleaned

    @property
    def has_initial_or_errors(self) -> bool:
        if self.errors:
            return True
        if self.instance and self.instance.pk and self.instance.has_any_data:
            return True
        if self.is_bound:
            for field_name in self.fields:
                if (self.data.get(self.add_prefix(field_name)) or '').strip():
                    return True
        return False

    def to_guarantor_data(self) -> dict:
        cd = self.cleaned_data
        return {
            'name': (cd.get('name') or '').strip(),
            'document': (cd.get('document') or '').strip(),
            'whatsapp': (cd.get('whatsapp') or '').strip(),
            'address': (cd.get('address') or '').strip(),
            'collateral_description': (cd.get('collateral_description') or '').strip(),
        }


# Aliases para retrocompatibilidade
LoanForm = BorderoForm
