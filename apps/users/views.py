from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import (
    LoginView,
    LogoutView,
    PasswordChangeView,
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)
from django.core.exceptions import PermissionDenied
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import Resolver404, resolve, reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .cache import invalidate_company_caches
from .forms import (
    CompanyForm,
    CompanyInvitationForm,
    DjangiotaPasswordChangeForm,
    DjangiotaPasswordResetForm,
    DjangiotaSetPasswordForm,
    LoginForm,
    MemberRoleUpdateForm,
    ProfileForm,
    RegisterForm,
)
from .mixins import (
    ROLES_MANAGE,
    PrecountedPaginator,
    company_role_required,
    resolve_current_company,
)
from .models import AuditLog, CompanyInvitation, CompanyMembership
from .services.audit import AuditLogService


def _safe_next_url(request, candidate: str | None) -> str:
    if candidate and url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return ''


class DjangiotaLoginView(LoginView):
    template_name = 'users/login.html'
    authentication_form = LoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        display_name = form.get_user().get_short_name() or form.get_user().username
        messages.success(self.request, f'Bem-vindo de volta, {display_name}!')
        return super().form_valid(form)


def _mask_email(email: str) -> str:
    """Mascara endereço de e-mail para exibição pública LGPD (ex.: j***o@dominio.com)."""
    cleaned = (email or '').strip()
    if '@' not in cleaned:
        return ''
    local, domain = cleaned.split('@', 1)
    if len(local) <= 2:
        masked_local = f'{local[0]}***' if local else '***'
    else:
        masked_local = f'{local[0]}***{local[-1]}'
    return f'{masked_local}@{domain}'


class DjangiotaLogoutView(LogoutView):
    next_page = reverse_lazy('auth:login')

    def get_default_redirect_url(self):
        candidate = _safe_next_url(self.request, self.request.POST.get('next'))
        if candidate:
            return candidate
        return super().get_default_redirect_url()

    def post(self, request, *args, **kwargs):
        messages.info(request, 'Você encerrou sua sessão.')
        return super().post(request, *args, **kwargs)


def register_view(request):
    next_url = _safe_next_url(
        request, request.POST.get('next') or request.GET.get('next')
    )
    if request.user.is_authenticated:
        return redirect(next_url or 'loan-dashboard')

    form = RegisterForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        login(request, user)
        if next_url:
            messages.success(
                request,
                'Conta criada com sucesso! Continue para concluir seu acesso.',
            )
            return redirect(next_url)
        messages.success(
            request,
            'Conta criada com sucesso! Crie sua primeira empresa/carteira para começar.',
        )
        return redirect('users:company_list')

    return render(request, 'users/register.html', {'form': form, 'next': next_url})


@login_required
def profile_view(request):
    """Edição de dados básicos de perfil do usuário autenticado."""
    form = ProfileForm(request.POST or None, instance=request.user)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Dados do perfil atualizados com sucesso!')
        return redirect('auth:profile')

    memberships = list(
        request.user.company_memberships.select_related('company').order_by('company__name')
    )
    return render(
        request,
        'users/profile.html',
        {
            'form': form,
            'memberships': memberships,
        },
    )


class DjangiotaPasswordChangeView(LoginRequiredMixin, PasswordChangeView):
    template_name = 'users/password_change.html'
    form_class = DjangiotaPasswordChangeForm
    success_url = reverse_lazy('auth:profile')

    def form_valid(self, form):
        messages.success(self.request, 'Senha alterada com sucesso!')
        return super().form_valid(form)


class DjangiotaPasswordResetView(PasswordResetView):
    template_name = 'users/password_reset_form.html'
    email_template_name = 'users/password_reset_email.txt'
    subject_template_name = 'users/password_reset_subject.txt'
    form_class = DjangiotaPasswordResetForm
    success_url = reverse_lazy('auth:password_reset_done')


class DjangiotaPasswordResetDoneView(PasswordResetDoneView):
    template_name = 'users/password_reset_done.html'


class DjangiotaPasswordResetConfirmView(PasswordResetConfirmView):
    template_name = 'users/password_reset_confirm.html'
    form_class = DjangiotaSetPasswordForm
    success_url = reverse_lazy('auth:password_reset_complete')


class DjangiotaPasswordResetCompleteView(PasswordResetCompleteView):
    template_name = 'users/password_reset_complete.html'


def _require_company_owner(request, company_id):
    """Retorna a empresa se o usuário for membro (404 caso contrário) e exige papel owner (403)."""
    company = get_object_or_404(request.user.get_companies(), pk=company_id)
    membership = CompanyMembership.objects.filter(
        user=request.user,
        company=company,
    ).first()
    is_owner = request.user.is_superuser or (
        membership is not None and membership.normalized_role == CompanyMembership.ROLE_OWNER
    )
    if not is_owner:
        raise PermissionDenied('Apenas proprietários podem gerenciar a equipe desta carteira.')
    return company


@login_required
def company_list(request):
    memberships = list(
        request.user.company_memberships.select_related('company').order_by('company__name')
    )
    companies = [m.company for m in memberships]
    company_items = [
        {
            'company': m.company,
            'role': m.normalized_role,
            'role_label': m.role_label,
            'can_edit': (
                request.user.is_superuser or m.normalized_role == CompanyMembership.ROLE_OWNER
            ),
            'can_manage_team': (
                request.user.is_superuser or m.normalized_role == CompanyMembership.ROLE_OWNER
            ),
        }
        for m in memberships
    ]
    return render(
        request,
        'users/company_list.html',
        {
            'companies': companies,
            'company_items': company_items,
            'current_company': resolve_current_company(request),
            'form': CompanyForm(),
        },
    )


@login_required
def company_create(request):
    form = CompanyForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        company = form.save()
        CompanyMembership.objects.create(
            user=request.user,
            company=company,
            role=CompanyMembership.ROLE_OWNER,
        )
        request.session['current_company_id'] = company.id
        messages.success(request, f'Carteira "{company.name}" criada e ativada com sucesso!')
        return redirect('loan-dashboard')

    return render(
        request,
        'users/company_form.html',
        {
            'form': form,
            'is_edit': False,
            'current_company': resolve_current_company(request),
        },
    )


@login_required
def company_update(request, company_id):
    """Edita dados cadastrais e configuração de recebimento PIX da carteira (owner only)."""
    company = _require_company_owner(request, company_id)

    before_snapshot = {
        'name': company.name,
        'pix_key_type': company.pix_key_type,
        'has_pix_configured': company.has_pix_configured,
        'pix_beneficiary_name': company.pix_beneficiary_name,
        'pix_city': company.pix_city,
    }
    form = CompanyForm(request.POST or None, instance=company)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            updated = form.save()
            AuditLogService.log(
                company=updated,
                actor=request.user,
                action=AuditLog.ACTION_COMPANY_UPDATED,
                target_type='company',
                target_id=updated.pk,
                target_label=updated.name,
                before=before_snapshot,
                after={
                    'name': updated.name,
                    'pix_key_type': updated.pix_key_type,
                    'has_pix_configured': updated.has_pix_configured,
                    'pix_beneficiary_name': updated.pix_beneficiary_name,
                    'pix_city': updated.pix_city,
                },
                request=request,
            )
        invalidate_company_caches(updated.id)
        if updated.has_pix_configured:
            messages.success(
                request,
                f'Carteira "{updated.name}" atualizada! PIX ({updated.get_pix_key_type_display()}) '
                'ativo na Via Pública das promissórias em aberto.',
            )
        else:
            messages.success(request, f'Dados da carteira "{updated.name}" atualizados!')
        return redirect('users:company_list')

    return render(
        request,
        'users/company_form.html',
        {
            'form': form,
            'company': company,
            'is_edit': True,
            'current_company': resolve_current_company(request),
        },
    )


@login_required
def company_team(request, company_id):
    """Gestão de membros, papéis RBAC e convites temporários da carteira (owner only)."""
    company = _require_company_owner(request, company_id)
    memberships = list(
        company.memberships.select_related('user').order_by('joined_at', 'id')
    )
    owners_count = sum(
        1 for m in memberships if m.normalized_role == CompanyMembership.ROLE_OWNER
    )
    invitations = list(
        company.invitations.select_related('invited_by', 'accepted_by').order_by(
            '-created_at', '-id'
        )[:30]
    )
    now = timezone.now()
    pending_invitations = []
    past_invitations = []
    for inv in invitations:
        inv.accept_url = request.build_absolute_uri(
            reverse('users:company_invite_accept', args=(inv.token,))
        )
        if inv.accepted_at is None and inv.revoked_at is None and inv.expires_at > now:
            pending_invitations.append(inv)
        else:
            past_invitations.append(inv)

    last_invite_url = request.session.pop(f'last_created_invite_url_{company.pk}', None)

    return render(
        request,
        'users/company_team.html',
        {
            'company': company,
            'memberships': memberships,
            'owners_count': owners_count,
            'role_choices': CompanyMembership.ROLE_CHOICES,
            'pending_invitations': pending_invitations,
            'past_invitations': past_invitations,
            'invite_form': CompanyInvitationForm(),
            'last_invite_url': last_invite_url,
        },
    )


@login_required
@require_POST
def company_invite_create(request, company_id):
    """Cria convite temporário (7 dias) para novo membro da carteira (owner only)."""
    company = _require_company_owner(request, company_id)
    form = CompanyInvitationForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            invitation = form.save(commit=False)
            invitation.company = company
            invitation.invited_by = request.user
            invitation.save()

            AuditLogService.log(
                company=company,
                actor=request.user,
                action=AuditLog.ACTION_MEMBER_INVITED,
                target_type='invitation',
                target_id=invitation.pk,
                target_label=f'{invitation.email or "Link aberto"} ({invitation.role_short_label})',
                after={
                    'email': invitation.email,
                    'role': invitation.role,
                    'expires_at': invitation.expires_at,
                },
                request=request,
            )

        invite_url = request.build_absolute_uri(
            reverse('users:company_invite_accept', args=(invitation.token,))
        )
        request.session[f'last_created_invite_url_{company.pk}'] = invite_url

        email_note = ''
        if form.cleaned_data.get('send_email') and invitation.email:
            try:
                sent = send_mail(
                    subject=f'Convite para a carteira "{company.name}" — Djangiota',
                    message=(
                        f'Olá!\n\n'
                        f'{request.user.get_full_name() or request.user.username} convidou você '
                        f'para acessar a carteira "{company.name}" como '
                        f'{invitation.role_short_label}.\n\n'
                        f'Aceite o convite acessando o link abaixo (válido por 7 dias):\n'
                        f'{invite_url}\n'
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[invitation.email],
                    fail_silently=False,
                )
                email_note = (
                    ' E-mail de convite enviado.'
                    if sent
                    else ' Não foi possível enviar o e-mail; copie o link abaixo.'
                )
            except Exception:
                email_note = ' Não foi possível enviar o e-mail; copie e envie o link abaixo.'

        messages.success(
            request,
            f'Convite gerado para papel "{invitation.role_short_label}" (válido por 7 dias).'
            f'{email_note}',
        )
    else:
        for field_errors in form.errors.values():
            for err in field_errors:
                messages.error(request, err)

    return redirect('users:company_team', company_id=company.pk)


@login_required
@require_POST
def company_invite_revoke(request, company_id, invite_id):
    """Revoga um convite pendente da carteira (owner only)."""
    company = _require_company_owner(request, company_id)
    with transaction.atomic():
        invitation = (
            CompanyInvitation.objects.select_for_update(of=('self',))
            .filter(pk=invite_id, company=company)
            .first()
        )
        if invitation is None:
            raise Http404('Convite não encontrado nesta carteira.')
        if not invitation.is_pending:
            messages.info(request, 'Este convite já foi utilizado, expirado ou revogado.')
            return redirect('users:company_team', company_id=company.pk)

        invitation.revoked_at = timezone.now()
        invitation.save(update_fields=['revoked_at'])
        AuditLogService.log(
            company=company,
            actor=request.user,
            action=AuditLog.ACTION_MEMBER_INVITE_REVOKED,
            target_type='invitation',
            target_id=invitation.pk,
            target_label=f'{invitation.email or "Link aberto"} ({invitation.role_short_label})',
            before={'status': 'pending'},
            after={'status': 'revoked'},
            request=request,
        )
    messages.info(request, 'Convite revogado com sucesso.')
    return redirect('users:company_team', company_id=company.pk)


@login_required
@require_POST
def company_member_role_update(request, company_id, membership_id):
    """Altera o papel RBAC de um membro da carteira preservando ao menos 1 Proprietário."""
    company = _require_company_owner(request, company_id)
    form = MemberRoleUpdateForm(request.POST)
    if not form.is_valid():
        messages.error(request, 'Papel selecionado inválido.')
        return redirect('users:company_team', company_id=company.pk)

    new_role = form.cleaned_data['role']
    demoted_self = False
    with transaction.atomic():
        all_members = list(
            CompanyMembership.objects.select_for_update(of=('self',))
            .select_related('user')
            .filter(company=company)
            .order_by('pk')
        )
        if not request.user.is_superuser:
            actor_membership = next(
                (m for m in all_members if m.user_id == request.user.id), None
            )
            if (
                actor_membership is None
                or actor_membership.normalized_role != CompanyMembership.ROLE_OWNER
            ):
                raise PermissionDenied(
                    'Apenas proprietários podem gerenciar a equipe desta carteira.'
                )

        target = next((m for m in all_members if m.pk == membership_id), None)
        if target is None:
            raise Http404('Membro não encontrado nesta carteira.')

        old_role = target.normalized_role
        if old_role == new_role:
            messages.info(request, f'{target.user.username} já possui o papel {target.role_label}.')
            return redirect('users:company_team', company_id=company.pk)

        owners_count = sum(
            1 for m in all_members if m.normalized_role == CompanyMembership.ROLE_OWNER
        )
        if old_role == CompanyMembership.ROLE_OWNER and new_role != CompanyMembership.ROLE_OWNER:
            if owners_count <= 1:
                messages.error(
                    request,
                    'A carteira precisa manter pelo menos um Proprietário ativo.',
                )
                return redirect('users:company_team', company_id=company.pk)

        demoted_self = (
            target.user_id == request.user.id
            and new_role != CompanyMembership.ROLE_OWNER
            and not request.user.is_superuser
        )
        target.role = new_role
        target.save(update_fields=['role'])
        AuditLogService.log(
            company=company,
            actor=request.user,
            action=AuditLog.ACTION_MEMBER_ROLE_CHANGED,
            target_type='membership',
            target_id=target.pk,
            target_label=target.user.username,
            before={'role': old_role},
            after={'role': new_role},
            request=request,
        )

    messages.success(
        request,
        f'Papel de "{target.user.username}" alterado para {target.role_label}.',
    )
    if demoted_self:
        return redirect('users:company_list')
    return redirect('users:company_team', company_id=company.pk)


@login_required
@require_POST
def company_member_remove(request, company_id, membership_id):
    """Remove um membro da carteira garantindo que ao menos 1 Proprietário permaneça."""
    company = _require_company_owner(request, company_id)
    with transaction.atomic():
        all_members = list(
            CompanyMembership.objects.select_for_update(of=('self',))
            .select_related('user')
            .filter(company=company)
            .order_by('pk')
        )
        if not request.user.is_superuser:
            actor_membership = next(
                (m for m in all_members if m.user_id == request.user.id), None
            )
            if (
                actor_membership is None
                or actor_membership.normalized_role != CompanyMembership.ROLE_OWNER
            ):
                raise PermissionDenied(
                    'Apenas proprietários podem gerenciar a equipe desta carteira.'
                )

        target = next((m for m in all_members if m.pk == membership_id), None)
        if target is None:
            raise Http404('Membro não encontrado nesta carteira.')

        owners_count = sum(
            1 for m in all_members if m.normalized_role == CompanyMembership.ROLE_OWNER
        )
        if target.normalized_role == CompanyMembership.ROLE_OWNER and owners_count <= 1:
            messages.error(
                request,
                'Não é possível remover o único Proprietário da carteira.',
            )
            return redirect('users:company_team', company_id=company.pk)

        removed_username = target.user.username
        removed_role = target.normalized_role
        target_pk = target.pk
        removed_self = target.user_id == request.user.id
        target.delete()

        AuditLogService.log(
            company=company,
            actor=request.user,
            action=AuditLog.ACTION_MEMBER_REMOVED,
            target_type='membership',
            target_id=target_pk,
            target_label=removed_username,
            before={'role': removed_role},
            request=request,
        )

    if removed_self:
        if request.session.get('current_company_id') == company.pk:
            request.session.pop('current_company_id', None)
        messages.info(request, f'Você saiu da carteira "{company.name}".')
        return redirect('users:company_list')

    messages.info(request, f'"{removed_username}" foi removido da equipe de "{company.name}".')
    return redirect('users:company_team', company_id=company.pk)


@never_cache
def company_invite_accept(request, token):
    """Aceite seguro de convite temporário para ingresso em carteira."""
    invitation = get_object_or_404(
        CompanyInvitation.objects.select_related('company', 'invited_by'),
        token=token,
    )

    if request.method == 'POST':
        if not request.user.is_authenticated:
            login_url = f"{reverse('auth:login')}?next={request.path}"
            return redirect(login_url)

        with transaction.atomic():
            locked_invite = (
                CompanyInvitation.objects.select_for_update(of=('self',))
                .select_related('company')
                .get(pk=invitation.pk)
            )
            if not locked_invite.is_pending:
                status_text = locked_invite.status_label.lower()
                messages.error(
                    request,
                    f'Este convite não está mais disponível ({status_text}).',
                )
                return redirect('users:company_invite_accept', token=token)

            if locked_invite.email:
                user_email = (request.user.email or '').strip().lower()
                if user_email != locked_invite.email.strip().lower():
                    messages.error(
                        request,
                        'Este convite foi destinado exclusivamente ao e-mail '
                        f'"{_mask_email(locked_invite.email)}". '
                        'Entre com a conta correspondente para aceitar.',
                    )
                    return redirect('users:company_invite_accept', token=token)

            existing = CompanyMembership.objects.filter(
                user=request.user,
                company=locked_invite.company,
            ).first()
            if existing is not None:
                request.session['current_company_id'] = locked_invite.company_id
                messages.info(
                    request,
                    f'Você já faz parte da carteira "{locked_invite.company.name}" '
                    f'({existing.role_label}).',
                )
                return redirect('loan-dashboard')

            try:
                membership = CompanyMembership.objects.create(
                    user=request.user,
                    company=locked_invite.company,
                    role=locked_invite.role,
                )
            except IntegrityError:
                request.session['current_company_id'] = locked_invite.company_id
                messages.info(
                    request,
                    f'Você já faz parte da carteira "{locked_invite.company.name}".',
                )
                return redirect('loan-dashboard')

            locked_invite.accepted_by = request.user
            locked_invite.accepted_at = timezone.now()
            locked_invite.save(update_fields=['accepted_by', 'accepted_at'])

            AuditLogService.log(
                company=locked_invite.company,
                actor=request.user,
                action=AuditLog.ACTION_MEMBER_JOINED,
                target_type='membership',
                target_id=membership.pk,
                target_label=f'{request.user.username} ({membership.role_label})',
                after={
                    'role': membership.role,
                    'invitation_id': locked_invite.pk,
                },
                request=request,
            )

        request.session['current_company_id'] = locked_invite.company_id
        messages.success(
            request,
            f'Convite aceito! Você agora tem acesso à carteira "{locked_invite.company.name}" '
            f'como {membership.role_label}.',
        )
        return redirect('loan-dashboard')

    already_member = (
        request.user.is_authenticated
        and CompanyMembership.objects.filter(
            user=request.user,
            company=invitation.company,
        ).exists()
    )
    email_mismatch = bool(
        request.user.is_authenticated
        and invitation.email
        and (request.user.email or '').strip().lower() != invitation.email.strip().lower()
    )
    display_email = (
        invitation.email
        if (request.user.is_authenticated and not email_mismatch)
        else _mask_email(invitation.email)
    )
    response = render(
        request,
        'users/company_invite_accept.html',
        {
            'invitation': invitation,
            'already_member': already_member,
            'email_mismatch': email_mismatch,
            'display_email': display_email,
        },
    )
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@company_role_required(*ROLES_MANAGE)
def audit_log_list(request):
    """Consulta filtrável da trilha imutável de auditoria da carteira ativa (owner/manager)."""
    company = resolve_current_company(request)
    qs = AuditLog.objects.filter(company=company).select_related('actor')

    action = (request.GET.get('action') or '').strip()
    valid_actions = {code for code, _ in AuditLog.ACTION_CHOICES}
    if action in valid_actions:
        qs = qs.filter(action=action)
    else:
        action = ''

    actor = (request.GET.get('actor') or '').strip()
    if actor:
        qs = qs.filter(actor_username__iexact=actor)

    raw_from = (request.GET.get('date_from') or '').strip()
    date_from = ''
    if raw_from:
        try:
            d_from = date.fromisoformat(raw_from)
        except ValueError:
            pass
        else:
            date_from = d_from.isoformat()
            start_dt = timezone.make_aware(datetime.combine(d_from, time.min))
            qs = qs.filter(created_at__gte=start_dt)

    raw_to = (request.GET.get('date_to') or '').strip()
    date_to = ''
    if raw_to:
        try:
            d_to = date.fromisoformat(raw_to)
        except ValueError:
            pass
        else:
            date_to = d_to.isoformat()
            end_dt = timezone.make_aware(
                datetime.combine(d_to + timedelta(days=1), time.min)
            )
            qs = qs.filter(created_at__lt=end_dt)

    search = (request.GET.get('search') or '').strip()
    if search:
        qs = qs.filter(
            Q(target_label__icontains=search)
            | Q(actor_username__icontains=search)
            | Q(target_id__icontains=search)
            | Q(ip_address__icontains=search)
        )

    page_obj = PrecountedPaginator(qs, 30).get_page(request.GET.get('page'))
    actor_options = list(
        AuditLog.objects.filter(company=company)
        .exclude(actor_username='')
        .values_list('actor_username', flat=True)
        .distinct()
        .order_by('actor_username')
    )

    return render(
        request,
        'users/audit_log_list.html',
        {
            'company': company,
            'logs': page_obj,
            'page_obj': page_obj,
            'is_paginated': page_obj.has_other_pages(),
            'action_choices': AuditLog.ACTION_CHOICES,
            'actor_options': actor_options,
            'selected_action': action,
            'selected_actor': actor,
            'date_from': date_from,
            'date_to': date_to,
            'search': search,
        },
    )


def _safe_post_switch_redirect(next_url: str) -> str:
    """Evita 404 ao trocar de empresa estando em tela de item específico (pk de outra carteira)."""
    path = urlsplit(next_url).path
    try:
        match = resolve(path)
    except Resolver404:
        return reverse('loan-dashboard')

    if not match.kwargs:
        return next_url

    if match.namespace == 'customers':
        return reverse('customers:client_list')
    if match.namespace == 'users':
        return reverse('users:company_list')
    if match.url_name and match.url_name.startswith('proposal-'):
        return reverse('proposal-list')
    if match.url_name and (
        match.url_name.startswith('promissory-') or match.url_name.startswith('receipt-')
    ):
        return reverse('promissory-list')
    if match.url_name and (
        match.url_name.startswith('loan-') or match.url_name.startswith('bordero-')
    ):
        return reverse('loan-list')

    return reverse('loan-dashboard')


@login_required
@require_POST
def switch_company(request, company_id):
    company = request.user.get_companies().filter(pk=company_id).first()
    if company:
        request.session['current_company_id'] = company.id
        messages.success(request, f'Carteira ativa alterada para "{company.name}".')
    else:
        messages.error(request, 'Você não tem permissão para acessar esta carteira.')

    next_url = request.POST.get('next')
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(_safe_post_switch_redirect(next_url))

    return redirect('users:company_list')
