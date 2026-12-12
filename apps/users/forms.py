from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordChangeForm,
    PasswordResetForm,
    SetPasswordForm,
    UserCreationForm,
)
from django.core.exceptions import ValidationError

from apps.loans.services.pix import normalize_and_validate_pix_key, sanitize_bacen_text

from .models import Company, CompanyInvitation, CompanyMembership

User = get_user_model()

INPUT_CSS = (
    'block w-full rounded-xl border border-slate-300 bg-white px-3.5 py-2.5 text-sm '
    'text-slate-900 placeholder:text-slate-500 shadow-xs transition '
    'focus:border-emerald-500 focus:outline-none focus:ring-2 focus:ring-emerald-500/20'
)


class LoginForm(AuthenticationForm):
    username = forms.CharField(
        label='Usuário',
        widget=forms.TextInput(
            attrs={
                'class': INPUT_CSS,
                'placeholder': 'Seu usuário',
                'autofocus': True,
                'autocomplete': 'username',
            }
        ),
    )
    password = forms.CharField(
        label='Senha',
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                'class': INPUT_CSS,
                'placeholder': '••••••••',
                'autocomplete': 'current-password',
            }
        ),
    )

    error_messages = {
        'invalid_login': 'Usuário ou senha inválidos. Verifique seus dados e tente novamente.',
        'inactive': 'Esta conta está inativa.',
    }


class RegisterForm(UserCreationForm):
    first_name = forms.CharField(
        label='Nome',
        max_length=150,
        required=True,
        widget=forms.TextInput(
            attrs={
                'class': INPUT_CSS,
                'placeholder': 'Como deseja ser chamado',
                'autofocus': True,
            }
        ),
    )
    email = forms.EmailField(
        label='E-mail',
        required=True,
        widget=forms.EmailInput(
            attrs={
                'class': INPUT_CSS,
                'placeholder': 'voce@empresa.com',
                'autocomplete': 'email',
            }
        ),
    )

    class Meta:
        model = User
        fields = ('first_name', 'username', 'email')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['username'].label = 'Usuário'
        self.fields['username'].widget.attrs.update(
            {'class': INPUT_CSS, 'placeholder': 'ex.: bruno', 'autocomplete': 'username'}
        )
        self.fields['password1'].label = 'Senha'
        self.fields['password1'].widget.attrs.update(
            {'class': INPUT_CSS, 'placeholder': 'Mínimo de 8 caracteres'}
        )
        self.fields['password2'].label = 'Confirmar senha'
        self.fields['password2'].widget.attrs.update(
            {'class': INPUT_CSS, 'placeholder': 'Repita a senha'}
        )


class PixValidationFormMixin:
    """Reutiliza a validação e normalização de campos PIX no app e no Django Admin."""

    def clean_pix_beneficiary_name(self):
        raw = (self.cleaned_data.get('pix_beneficiary_name') or '').strip()
        if not raw:
            return ''
        return sanitize_bacen_text(raw, max_len=25)

    def clean_pix_city(self):
        raw = (self.cleaned_data.get('pix_city') or '').strip()
        if not raw:
            return ''
        return sanitize_bacen_text(raw, max_len=15)

    def clean(self):
        cleaned = super().clean()
        key_type = (cleaned.get('pix_key_type') or '').strip()
        raw_key = (cleaned.get('pix_key') or '').strip()

        if not raw_key:
            cleaned['pix_key'] = ''
            cleaned['pix_key_type'] = ''
            return cleaned

        if not key_type:
            self.add_error('pix_key_type', 'Selecione o tipo da chave PIX informada.')
            return cleaned

        try:
            cleaned['pix_key'] = normalize_and_validate_pix_key(key_type, raw_key)
        except ValidationError as exc:
            self.add_error('pix_key', exc.message if hasattr(exc, 'message') else str(exc))

        return cleaned


class CompanyAdminForm(PixValidationFormMixin, forms.ModelForm):
    pix_beneficiary_name = forms.CharField(
        label='Nome do recebedor (PIX)',
        max_length=80,
        required=False,
    )
    pix_city = forms.CharField(
        label='Cidade do recebedor (PIX)',
        max_length=60,
        required=False,
    )

    class Meta:
        model = Company
        fields = '__all__'


class CompanyForm(PixValidationFormMixin, forms.ModelForm):
    pix_beneficiary_name = forms.CharField(
        label='Nome do recebedor (opcional)',
        max_length=80,
        required=False,
        widget=forms.TextInput(
            attrs={
                'class': INPUT_CSS,
                'placeholder': 'Ex.: TUBARAO FOMENTO LTDA',
            }
        ),
    )
    pix_city = forms.CharField(
        label='Cidade do recebedor (opcional)',
        max_length=60,
        required=False,
        widget=forms.TextInput(
            attrs={
                'class': INPUT_CSS,
                'placeholder': 'Ex.: SAO PAULO',
            }
        ),
    )

    class Meta:
        model = Company
        fields = ['name', 'pix_key_type', 'pix_key', 'pix_beneficiary_name', 'pix_city']
        labels = {
            'name': 'Nome da empresa / carteira',
            'pix_key_type': 'Tipo da chave PIX',
            'pix_key': 'Chave PIX',
        }
        widgets = {
            'name': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Ex.: Tubarão Fomento Ltda',
                    'autofocus': True,
                }
            ),
            'pix_key_type': forms.Select(
                attrs={
                    'class': INPUT_CSS,
                }
            ),
            'pix_key': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'CPF, CNPJ, e-mail, telefone ou chave aleatória',
                    'autocomplete': 'off',
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['pix_key_type'].choices = [('', 'Não configurado (desativado)')] + list(
            Company.PIX_KEY_TYPE_CHOICES
        )
        for optional_field in ('pix_key_type', 'pix_key', 'pix_beneficiary_name', 'pix_city'):
            self.fields[optional_field].required = False

    def clean_name(self):
        name = self.cleaned_data['name'].strip()
        qs = Company.objects.filter(name__iexact=name)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('Já existe uma empresa cadastrada com este nome.')
        return name


class ProfileForm(forms.ModelForm):
    first_name = forms.CharField(
        label='Nome',
        max_length=150,
        required=True,
        widget=forms.TextInput(
            attrs={'class': INPUT_CSS, 'placeholder': 'Seu nome'}
        ),
    )
    last_name = forms.CharField(
        label='Sobrenome',
        max_length=150,
        required=False,
        widget=forms.TextInput(
            attrs={'class': INPUT_CSS, 'placeholder': 'Seu sobrenome (opcional)'}
        ),
    )
    email = forms.EmailField(
        label='E-mail',
        required=True,
        widget=forms.EmailInput(
            attrs={'class': INPUT_CSS, 'placeholder': 'voce@empresa.com', 'autocomplete': 'email'}
        ),
    )

    class Meta:
        model = User
        fields = ('first_name', 'last_name', 'email')

    def clean_first_name(self):
        return (self.cleaned_data.get('first_name') or '').strip()

    def clean_last_name(self):
        return (self.cleaned_data.get('last_name') or '').strip()

    def clean_email(self):
        return (self.cleaned_data.get('email') or '').strip().lower()


class DjangiotaPasswordChangeForm(PasswordChangeForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['old_password'].label = 'Senha atual'
        self.fields['old_password'].widget.attrs.update(
            {'class': INPUT_CSS, 'placeholder': 'Digite sua senha atual'}
        )
        self.fields['new_password1'].label = 'Nova senha'
        self.fields['new_password1'].widget.attrs.update(
            {'class': INPUT_CSS, 'placeholder': 'Mínimo de 8 caracteres'}
        )
        self.fields['new_password2'].label = 'Confirmar nova senha'
        self.fields['new_password2'].widget.attrs.update(
            {'class': INPUT_CSS, 'placeholder': 'Repita a nova senha'}
        )


class DjangiotaPasswordResetForm(PasswordResetForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['email'].label = 'E-mail cadastrado'
        self.fields['email'].widget.attrs.update(
            {
                'class': INPUT_CSS,
                'placeholder': 'voce@empresa.com',
                'autocomplete': 'email',
                'autofocus': True,
            }
        )


class DjangiotaSetPasswordForm(SetPasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['new_password1'].label = 'Nova senha'
        self.fields['new_password1'].widget.attrs.update(
            {'class': INPUT_CSS, 'placeholder': 'Mínimo de 8 caracteres', 'autofocus': True}
        )
        self.fields['new_password2'].label = 'Confirmar nova senha'
        self.fields['new_password2'].widget.attrs.update(
            {'class': INPUT_CSS, 'placeholder': 'Repita a nova senha'}
        )


class CompanyInvitationForm(forms.ModelForm):
    send_email = forms.BooleanField(
        label='Enviar link do convite também por e-mail',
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

    class Meta:
        model = CompanyInvitation
        fields = ['email', 'role']
        labels = {
            'email': 'E-mail do convidado (opcional)',
            'role': 'Papel / Permissão na carteira',
        }
        widgets = {
            'email': forms.EmailInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Deixe vazio para link aberto ou informe o e-mail',
                    'autocomplete': 'off',
                }
            ),
            'role': forms.Select(attrs={'class': INPUT_CSS}),
        }

    def clean_email(self):
        return (self.cleaned_data.get('email') or '').strip().lower()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('send_email') and not cleaned.get('email'):
            self.add_error(
                'email',
                'Informe o e-mail do convidado para enviar o convite por e-mail.',
            )
        return cleaned


class MemberRoleUpdateForm(forms.Form):
    role = forms.ChoiceField(
        label='Papel',
        choices=CompanyMembership.ROLE_CHOICES,
        widget=forms.Select(attrs={'class': INPUT_CSS}),
    )
