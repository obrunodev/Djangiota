from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm

from .models import Company

User = get_user_model()

INPUT_CSS = (
    'block w-full rounded-xl border border-slate-300 bg-white px-3.5 py-2.5 text-sm '
    'text-slate-900 placeholder:text-slate-400 shadow-xs transition '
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


class CompanyForm(forms.ModelForm):
    class Meta:
        model = Company
        fields = ['name']
        labels = {
            'name': 'Nome da empresa / carteira',
        }
        widgets = {
            'name': forms.TextInput(
                attrs={
                    'class': INPUT_CSS,
                    'placeholder': 'Ex.: Tubarão Fomento Ltda',
                    'autofocus': True,
                }
            ),
        }

    def clean_name(self):
        name = self.cleaned_data['name'].strip()
        if Company.objects.filter(name__iexact=name).exists():
            raise forms.ValidationError('Já existe uma empresa cadastrada com este nome.')
        return name
