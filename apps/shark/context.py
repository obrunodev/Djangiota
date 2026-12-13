from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

from django.urls import reverse
from django.utils import timezone

from apps.customers.models import Debtor
from apps.loans.models import Loan, LoanPayment

TWO_PLACES = Decimal('0.01')
CONCENTRATION_THRESHOLD = Decimal('25.0')
HIGH_VALUE_KYC_THRESHOLD = Decimal('1000.00')
LOW_SCORE_GUARANTOR_THRESHOLD = 500


def _fmt_brl(value: Decimal | float | int | None) -> str:
    amount = Decimal(str(value or '0')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    formatted = f'{amount:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    return f'R$ {formatted}'


def _fmt_brl_input(value: Decimal | float | int | None) -> str:
    amount = Decimal(str(value or '0')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    return f'{amount:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')


def _fmt_pct(value: Decimal | float | int | None) -> str:
    if value is None:
        return '0%'
    dec = Decimal(str(value))
    text = f'{dec:f}'
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return f"{text.replace('.', ',')}%"


def _plural(count: int, singular: str, plural: str) -> str:
    return singular if count == 1 else plural


def _strip_query_params(raw_path: str, strip: tuple[str, ...] = ('shark_guide',)) -> str:
    parts = urlsplit(raw_path or '')
    if not parts.query:
        return raw_path or ''
    filtered = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in strip]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered), parts.fragment))


class SharkPageContextBuilder:
    """Constrói contexto determinístico por tela usando apenas dados já carregados (0 SQL extra)."""

    @classmethod
    def for_dashboard(
        cls,
        *,
        company,
        stats: dict,
        chart_months: list[dict],
        chart_default_index: int = 3,
        can_write: bool = False,
        can_manage: bool = False,
    ) -> dict:
        overdue_count = int(stats.get('overdue_count') or 0)
        overdue_total = Decimal(str(stats.get('overdue_total') or '0'))
        default_rate = stats.get('default_rate') or Decimal('0.0')
        pending_count = int(stats.get('pending_proposals_count') or 0)
        pending_vol = Decimal(str(stats.get('pending_volume') or '0'))
        capital_on_street = Decimal(str(stats.get('capital_on_street') or '0'))
        reneg_vol = Decimal(str(stats.get('renegotiated_volume') or '0'))
        active_reneg = int(stats.get('active_renegotiated_loans') or 0)

        current_month = (
            chart_months[chart_default_index]
            if chart_months and 0 <= chart_default_index < len(chart_months)
            else None
        )
        realization_pct = current_month.get('realization_pct', 0) if current_month else 0

        insights: list[dict] = []
        mood = 'calm'
        ribbon_tag = 'Pulso Executivo'
        ribbon_tone = 'emerald'
        ribbon_text = ''
        ribbon_cta_label = ''
        ribbon_cta_url = ''
        ribbon_action = None
        sonar_default = None

        if overdue_count > 0:
            mood = 'angry'
            default_rate_str = _fmt_pct(default_rate)
            ov_word = _plural(overdue_count, 'título vencido', 'títulos vencidos')
            np_word = _plural(overdue_count, 'promissória em atraso', 'promissórias em atraso')
            sonar_default = {
                'target': 'dash-overdue-kpi',
                'tone': 'rose',
                'label': f'{overdue_count} {ov_word} ({default_rate_str})',
            }
            insights.append(
                {
                    'tone': 'rose',
                    'badge': 'Inadimplência Ativa',
                    'title': f'{overdue_count} {np_word} somando {_fmt_brl(overdue_total)}',
                    'body': (
                        f'Taxa atual de {default_rate_str} sobre o capital em aberto. '
                        'Priorize a régua de cobrança para evitar rolagem de atraso.'
                    ),
                    'cta_label': 'Abrir cobrança' if can_write else 'Ver atrasadas',
                    'cta_url': (
                        f"{reverse('collection-center')}?tab=overdue"
                        if can_write
                        else f"{reverse('promissory-list')}?tab=overdue"
                    ),
                    'sonar_target': 'dash-overdue-kpi',
                    'sonar_tone': 'rose',
                    'sonar_label': f'Inadimplência: {default_rate_str}',
                }
            )
            ribbon_tag = 'Pulso do Dia'
            ribbon_tone = 'rose'
            ribbon_text = (
                f'{overdue_count} {_plural(overdue_count, "título", "títulos")} em atraso '
                f'({_fmt_brl(overdue_total)} • {default_rate_str} inadimp.) e realização '
                f'do mês em {realization_pct}%.'
            )
            if can_write:
                ribbon_cta_label = 'Atacar cobrança'
                ribbon_cta_url = f"{reverse('collection-center')}?tab=overdue"
            else:
                ribbon_action = {
                    'type': 'sonar',
                    'target': 'dash-overdue-kpi',
                    'tone': 'rose',
                    'label': 'Ver atraso',
                    'sonar_label': f'{overdue_count} {ov_word}',
                }

        if pending_count > 0:
            if mood == 'calm':
                mood = 'alert'
            if sonar_default is None:
                sonar_default = {
                    'target': 'dash-proposals-section',
                    'tone': 'amber',
                    'label': f'{pending_count} pedido(s) aguardando decisão',
                }
            insights.append(
                {
                    'tone': 'amber',
                    'badge': 'Fila de Pedidos',
                    'title': f'{pending_count} pedido(s) somando {_fmt_brl(pending_vol)}',
                    'body': (
                        'Revise limite, score e condições antes de emitir os borderôs.'
                        if can_manage
                        else 'Pedidos aguardando análise de um Gerente ou Proprietário.'
                    ),
                    'cta_label': 'Ver pedidos',
                    'cta_url': reverse('proposal-list'),
                    'sonar_target': 'dash-proposals-section',
                    'sonar_tone': 'amber',
                    'sonar_label': 'Pedidos pendentes',
                }
            )
            if not ribbon_text:
                ribbon_tag = 'Pedidos Pendentes'
                ribbon_tone = 'amber'
                ribbon_text = (
                    f'{pending_count} pedido(s) em análise somando {_fmt_brl(pending_vol)}.'
                )
                ribbon_cta_label = 'Ver fila'
                ribbon_cta_url = reverse('proposal-list')

        if capital_on_street > Decimal('0.00') and active_reneg > 0:
            reneg_ratio = (reneg_vol / capital_on_street) * Decimal('100')
            if reneg_ratio >= Decimal('20.0'):
                if mood == 'calm':
                    mood = 'alert'
                ratio_str = f'{reneg_ratio:.1f}'.replace('.', ',')
                insights.append(
                    {
                        'tone': 'indigo',
                        'badge': 'Peso de Acordos',
                        'title': f'Renegociações equivalem a {ratio_str}% da carteira ativa',
                        'body': (
                            f'{active_reneg} acordo(s) ativo(s) ({_fmt_brl(reneg_vol)}). '
                            'Acompanhe de perto o cumprimento das primeiras parcelas.'
                        ),
                        'cta_label': 'Ver acordos',
                        'cta_url': f"{reverse('loan-list')}?origin=renegotiation",
                        'sonar_target': 'dash-renegotiations-card',
                        'sonar_tone': 'amber',
                        'sonar_label': 'Volume renegociado',
                    }
                )

        if current_month and current_month.get('expected', 0) > 0:
            insights.append(
                {
                    'tone': 'emerald' if realization_pct >= 80 else 'sky',
                    'badge': 'Fluxo do Mês',
                    'title': f'{realization_pct}% do previsto já realizado no mês',
                    'body': (
                        f"Previsto: {current_month.get('expected_brl', 'R$ 0,00')} • "
                        f"Recebido: {current_month.get('received_brl', 'R$ 0,00')}."
                    ),
                    'sonar_target': 'dash-cashflow-chart',
                    'sonar_tone': 'emerald',
                    'sonar_label': f'{realization_pct}% realizado',
                }
            )

        if not insights:
            insights.append(
                {
                    'tone': 'emerald',
                    'badge': 'Águas Calmas',
                    'title': f'Carteira {company.name} em dia',
                    'body': 'Sem atrasos nem pedidos pendentes no momento.',
                }
            )

        if not can_write and overdue_count == 0 and pending_count == 0:
            dock_headline = (
                f'Carteira em dia • {realization_pct}% realizado no mês (modo visualização).'
            )
        elif overdue_count > 0:
            dock_headline = (
                f'{overdue_count} atraso(s) ({_fmt_brl(overdue_total)}) • '
                f'{realization_pct}% realizado no mês.'
            )
        elif pending_count > 0:
            dock_headline = (
                f'{pending_count} pedido(s) aguardando decisão ({_fmt_brl(pending_vol)}).'
            )
        else:
            dock_headline = f'Águas calmas em {company.name} • {realization_pct}% no mês.'

        return {
            'chip': 'Dashboard',
            'subtitle': f'Dashboard • {company.name}',
            'mood': mood,
            'dock_headline': dock_headline,
            'ribbon_tag': ribbon_tag,
            'ribbon_tone': ribbon_tone,
            'ribbon_text': ribbon_text,
            'ribbon_cta_label': ribbon_cta_label,
            'ribbon_cta_url': ribbon_cta_url,
            'ribbon_action': ribbon_action,
            'sonar_default': sonar_default,
            'insights': insights,
        }

    @classmethod
    def for_client_detail(
        cls,
        *,
        debtor: Debtor,
        summary: dict,
        credit_eval,
        bonus_sample,
        trust_events: list,
        collection_interactions: list,
        kyc_documents: list,
        can_write: bool = False,
        can_manage: bool = False,
    ) -> dict:
        insights: list[dict] = []
        mood = 'calm'
        sonar_default = None
        ribbon_tag = 'Parecer do Sacado'
        ribbon_tone = 'sky'
        ribbon_text = ''
        ribbon_action = None
        ribbon_cta_label = ''
        ribbon_cta_url = ''

        open_balance = Decimal(str(summary.get('open_balance') or '0'))
        overdue_count = int(summary.get('overdue_count') or 0)
        formal_loans_count = int(summary.get('formal_loans_count') or 0)

        # 1) Bloqueio
        if debtor.is_blocked:
            mood = 'angry'
            sonar_default = {
                'target': 'client-blocked-banner',
                'tone': 'rose',
                'label': 'Cliente bloqueado',
            }
            insights.append(
                {
                    'tone': 'rose',
                    'badge': 'Bloqueio Ativo',
                    'title': 'Cliente bloqueado para novos créditos',
                    'body': (
                        'Novos pedidos e borderôs estão impedidos até desbloqueio gerencial.'
                    ),
                    'sonar_target': 'client-blocked-banner',
                    'sonar_tone': 'rose',
                    'sonar_label': 'Cliente bloqueado',
                }
            )
            ribbon_tag = 'Bloqueado'
            ribbon_tone = 'rose'
            ribbon_text = f'{debtor.name} está bloqueado para novos pedidos e borderôs.'

        # 2) Atrasos ativos do cliente
        if overdue_count > 0:
            mood = 'angry'
            insights.append(
                {
                    'tone': 'rose',
                    'badge': 'Em Atraso',
                    'title': f'{overdue_count} promissória(s) vencida(s) em aberto',
                    'body': (
                        f'Saldo aberto atual de {_fmt_brl(open_balance)}. '
                        'Regularize antes de conceder novas operações.'
                    ),
                    'cta_label': 'Ver cobranças',
                    'cta_url': f"{reverse('collection-center')}?search={quote_plus(debtor.name)}",
                }
            )
            if not ribbon_text:
                ribbon_tag = 'Atenção ao Sacado'
                ribbon_tone = 'rose'
                ribbon_text = (
                    f'{debtor.name} possui {overdue_count} promissória(s) vencida(s) '
                    f'(saldo aberto: {_fmt_brl(open_balance)}).'
                )

        # 3) Limite de crédito & Exposição
        if credit_eval is not None and credit_eval.effective_limit is not None:
            if credit_eval.is_exceeded or credit_eval.is_warning:
                if mood == 'calm':
                    mood = 'angry' if credit_eval.is_exceeded else 'alert'
                if sonar_default is None:
                    sonar_default = {
                        'target': 'client-limit-card',
                        'tone': 'rose' if credit_eval.is_exceeded else 'amber',
                        'label': f'{credit_eval.utilization_percent}% do limite em uso',
                    }
                insights.append(
                    {
                        'tone': 'rose' if credit_eval.is_exceeded else 'amber',
                        'badge': 'Limite de Crédito',
                        'title': (
                            f'{credit_eval.utilization_percent}% do limite comprometido '
                            f'({_fmt_brl(credit_eval.current_exposure)} / '
                            f'{_fmt_brl(credit_eval.effective_limit)})'
                        ),
                        'body': (
                            f'Disponível hoje: {_fmt_brl(credit_eval.available_credit)} '
                            f'({credit_eval.limit_source_label}).'
                        ),
                        'sonar_target': 'client-limit-card',
                        'sonar_tone': 'rose' if credit_eval.is_exceeded else 'amber',
                        'sonar_label': f'{credit_eval.utilization_percent}% do limite',
                    }
                )
                if not ribbon_text:
                    ribbon_tag = (
                        'Limite Excedido' if credit_eval.is_exceeded else 'Limite Quase Cheio'
                    )
                    ribbon_tone = 'rose' if credit_eval.is_exceeded else 'amber'
                    ribbon_text = (
                        f'{debtor.name} já usa {credit_eval.utilization_percent}% do limite '
                        f'(disponível: {_fmt_brl(credit_eval.available_credit)}).'
                    )
                    ribbon_action = {
                        'type': 'sonar',
                        'target': 'client-limit-card',
                        'tone': ribbon_tone,
                        'label': 'Ver limite',
                        'sonar_label': f'{credit_eval.utilization_percent}% do limite',
                    }

        # 4) Auditoria KYC
        if len(kyc_documents) == 0 and (
            open_balance >= Decimal('500.00') or formal_loans_count > 0
        ):
            if mood == 'calm':
                mood = 'alert'
            if sonar_default is None:
                sonar_default = {
                    'target': 'client-kyc-card',
                    'tone': 'amber',
                    'label': 'Sem documentos KYC anexados',
                }
            insights.append(
                {
                    'tone': 'amber',
                    'badge': 'Auditoria KYC',
                    'title': 'Nenhum documento KYC anexado na ficha',
                    'body': (
                        'Anexe RG/CNH e comprovante de residência para proteger a carteira '
                        'em caso de cobrança ou renegociação.'
                        if can_write
                        else 'Ainda não há RG/CNH ou comprovante anexado na ficha deste cliente.'
                    ),
                    'sonar_target': 'client-kyc-card',
                    'sonar_tone': 'amber',
                    'sonar_label': (
                        'Anexe RG/CNH e residência aqui'
                        if can_write
                        else 'Documentos KYC pendentes'
                    ),
                }
            )
            if not ribbon_text:
                ribbon_tag = 'KYC Pendente'
                ribbon_tone = 'amber'
                ribbon_text = (
                    f'{debtor.name} ainda não possui documentos KYC anexados '
                    f'(saldo aberto: {_fmt_brl(open_balance)}).'
                )
                ribbon_action = {
                    'type': 'sonar',
                    'target': 'client-kyc-card',
                    'tone': 'amber',
                    'label': 'Apontar KYC',
                    'sonar_label': (
                        'Anexe os documentos KYC aqui' if can_write else 'Seção de KYC da ficha'
                    ),
                }

        # 5) Histórico de Promessas (PTP) em memória
        broken_ptps = sum(1 for ci in collection_interactions if ci.promise_state == 'broken')
        fulfilled_ptps = sum(1 for ci in collection_interactions if ci.promise_state == 'fulfilled')
        if broken_ptps > 0:
            if mood == 'calm':
                mood = 'alert'
            insights.append(
                {
                    'tone': 'rose',
                    'badge': 'Histórico de Promessas',
                    'title': f'{broken_ptps} promessa(s) de pagamento quebrada(s)',
                    'body': (
                        f'Cumpriu {fulfilled_ptps} promessa(s) no histórico recente. '
                        'Em acordos futuros, exija entrada ou confirmação no ato.'
                    ),
                }
            )

        # 6) Tendência de queda de score ou proximidade de faixa (next_tier_info)
        recent_negatives = sum(1 for ev in trust_events[:6] if ev.points_delta < 0)
        next_tier = debtor.next_tier_info
        if recent_negatives >= 2:
            if mood == 'calm':
                mood = 'alert'
            insights.append(
                {
                    'tone': 'amber',
                    'badge': 'Tendência de Score',
                    'title': f'Score em queda ({recent_negatives} eventos negativos recentes)',
                    'body': (
                        f'Score atual: {debtor.trust_score} pts '
                        f'({debtor.get_trust_tier_display()}). '
                        'Acompanhe antes de aprovar aumento de exposição.'
                    ),
                    'sonar_target': 'client-score-card',
                    'sonar_tone': 'amber',
                    'sonar_label': 'Queda recente no score',
                }
            )
        elif next_tier and next_tier['points_needed'] <= 50 and overdue_count == 0:
            if mood == 'calm':
                mood = 'celebrating'
            if sonar_default is None:
                sonar_default = {
                    'target': 'client-score-card',
                    'tone': 'emerald',
                    'label': f"Faltam {next_tier['points_needed']} pts para {next_tier['label']}",
                }
            insights.append(
                {
                    'tone': 'emerald',
                    'badge': 'Quase Subindo',
                    'title': (
                        f"Faltam só {next_tier['points_needed']} pts para "
                        f"{next_tier['label']}"
                    ),
                    'body': (
                        f'Score atual: {debtor.trust_score} pts. Usar essa meta como incentivo '
                        'ajuda a manter as parcelas em dia.'
                    ),
                    'sonar_target': 'client-score-card',
                    'sonar_tone': 'emerald',
                    'sonar_label': f"Faltam {next_tier['points_needed']} pts",
                }
            )

        # 7) Bonificação elegível ou sem WhatsApp
        if bonus_sample is not None and bonus_sample.eligible and not debtor.is_blocked:
            if mood == 'calm':
                mood = 'celebrating'
            insights.append(
                {
                    'tone': 'emerald',
                    'badge': 'Bonificação Ativa',
                    'title': (
                        f'Elegível a -{_fmt_pct(bonus_sample.discount_rate)} '
                        f'({bonus_sample.rule_label})'
                    ),
                    'body': bonus_sample.reason,
                    'cta_label': (
                        'Novo borderô' if can_manage else ('Novo pedido' if can_write else '')
                    ),
                    'cta_url': (
                        f"{reverse('loan-create')}?debtor={debtor.pk}"
                        if can_manage
                        else (
                            f"{reverse('proposal-create')}?debtor={debtor.pk}"
                            if can_write
                            else ''
                        )
                    ),
                }
            )
        if not debtor.whatsapp:
            insights.append(
                {
                    'tone': 'amber',
                    'badge': 'Higiene Cadastral',
                    'title': 'WhatsApp não cadastrado',
                    'body': (
                        'Cadastre o WhatsApp para liberar cobrança 1-clique e envio de recibos.'
                    ),
                    'cta_label': 'Completar ficha' if can_write else '',
                    'cta_url': (
                        reverse('customers:client_update', args=(debtor.pk,)) if can_write else ''
                    ),
                }
            )

        if not insights:
            insights.append(
                {
                    'tone': 'emerald',
                    'badge': 'Ficha Saudável',
                    'title': (
                        f'{debtor.name} ({debtor.trust_score} pts — '
                        f'{debtor.get_trust_tier_display()})'
                    ),
                    'body': 'Sem atrasos, sem bloqueios e prontuário em dia.',
                }
            )

        dock_headline = (
            ribbon_text
            or f'{debtor.name} • {debtor.trust_score} pts ({debtor.get_trust_tier_display()})'
        )
        return {
            'chip': 'Sacado',
            'subtitle': f'Ficha • {debtor.name}',
            'mood': mood,
            'dock_headline': dock_headline,
            'ribbon_tag': ribbon_tag,
            'ribbon_tone': ribbon_tone,
            'ribbon_text': ribbon_text,
            'ribbon_cta_label': ribbon_cta_label,
            'ribbon_cta_url': ribbon_cta_url,
            'ribbon_action': ribbon_action,
            'sonar_default': sonar_default,
            'insights': insights,
        }

    @classmethod
    def for_loan_detail(
        cls,
        *,
        loan: Loan,
        payments: list[LoanPayment],
        remaining_amount: Decimal,
        paid_installments: int,
        pending_installments: int,
        can_be_renegotiated: bool,
        can_early_payoff: bool,
        collection_interactions: list,
        recent_receipt_tx,
        can_write: bool = False,
        can_manage: bool = False,
        today: date | None = None,
    ) -> dict:
        ref = today or timezone.localdate()
        insights: list[dict] = []
        mood = 'calm'
        sonar_default = None
        ribbon_tag = 'Diagnóstico do Borderô'
        ribbon_tone = 'sky'
        ribbon_text = ''
        ribbon_action = None

        overdue_payments = [p for p in payments if p.is_overdue]
        overdue_count = len(overdue_payments)
        max_days_overdue = max((p.days_overdue(ref) for p in overdue_payments), default=0)
        total_suggested_fee = sum(
            (p.pending_suggested_fee(ref) for p in overdue_payments), Decimal('0.00')
        ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        # 1) Recibo recém-emitido (pós-ação)
        if recent_receipt_tx is not None:
            mood = 'celebrating'
            sonar_default = {
                'target': 'brd-recent-receipt',
                'tone': 'emerald',
                'label': 'Recibo pronto para envio',
            }
            wa_extra = {}
            if can_write and loan.debtor.whatsapp:
                wa_extra = {
                    'secondary_cta_label': 'Enviar Recibo WA',
                    'secondary_cta_url': reverse('receipt-whatsapp', args=(recent_receipt_tx.pk,)),
                    'secondary_cta_external': True,
                }
            insights.append(
                {
                    'tone': 'emerald',
                    'badge': 'Próximo Passo',
                    'title': f'Recibo {recent_receipt_tx.display_code} emitido com sucesso!',
                    'body': 'Envie o comprovante digital no WhatsApp para reforçar confiança.',
                    'sonar_target': 'brd-recent-receipt',
                    'sonar_tone': 'emerald',
                    'sonar_label': 'Envie o recibo por aqui',
                    **wa_extra,
                }
            )

        # 2) Atraso acumulado -> recomenda Renegociação
        if overdue_count > 0:
            mood = 'angry'
            fee_hint = (
                f' (+ {_fmt_brl(total_suggested_fee)} de mora sugerida)'
                if total_suggested_fee > Decimal('0.00')
                else ''
            )
            ov_parcel_label = _plural(overdue_count, 'parcela vencida', 'parcelas vencidas')
            days_phrase = (
                f'há {max_days_overdue}d'
                if overdue_count == 1
                else f'há até {max_days_overdue}d'
            )
            if (overdue_count >= 2 or max_days_overdue >= 15) and can_be_renegotiated:
                if sonar_default is None:
                    if can_manage:
                        sonar_default = {
                            'target': 'brd-reneg-btn',
                            'tone': 'amber',
                            'label': 'Avalie renegociar com entrada',
                        }
                    else:
                        sonar_default = {
                            'target': 'brd-payments-section',
                            'tone': 'rose',
                            'label': f'{overdue_count} {ov_parcel_label}',
                        }
                insights.append(
                    {
                        'tone': 'rose',
                        'badge': 'Ação Recomendada',
                        'title': (
                            f'Atraso acumulado ({overdue_count} '
                            f'{_plural(overdue_count, "parcela", "parcelas")}, '
                            f'{days_phrase})'
                        ),
                        'body': (
                            f'Saldo aberto: {_fmt_brl(remaining_amount)}{fee_hint}. '
                            'Formalizar uma renegociação com entrada evita perda maior.'
                        ),
                        'cta_label': 'Renegociar / Acordo' if can_manage else '',
                        'cta_url': (
                            reverse('bordero-renegotiate', args=(loan.pk,)) if can_manage else ''
                        ),
                        'sonar_target': 'brd-reneg-btn' if can_manage else '',
                        'sonar_tone': 'amber',
                        'sonar_label': 'Clique para simular acordo',
                    }
                )
                ribbon_tag = 'Atraso Acumulado'
                ribbon_tone = 'rose'
                ribbon_text = (
                    f'{overdue_count} {ov_parcel_label} {days_phrase} — '
                    f'{_fmt_brl(remaining_amount)}{fee_hint}.'
                )
                if can_manage:
                    ribbon_action = {
                        'type': 'sonar',
                        'target': 'brd-reneg-btn',
                        'tone': 'amber',
                        'label': 'Apontar Renegociar',
                        'sonar_label': 'Simule renegociação aqui',
                    }
            else:
                first_ov = overdue_payments[0]
                if sonar_default is None:
                    sonar_default = {
                        'target': 'brd-payments-section',
                        'tone': 'rose',
                        'label': f'{first_ov.display_code} vencida',
                    }
                wa_extra = {}
                if can_write and loan.debtor.whatsapp:
                    wa_extra = {
                        'secondary_cta_label': 'Cobrar WA',
                        'secondary_cta_url': reverse('promissory-whatsapp', args=(first_ov.pk,)),
                        'secondary_cta_external': True,
                    }
                insights.append(
                    {
                        'tone': 'rose',
                        'badge': 'Título Vencido',
                        'title': (
                            f'{first_ov.display_code} vencida há {max_days_overdue} '
                            f'{_plural(max_days_overdue, "dia", "dias")}'
                        ),
                        'body': f'Valor restante: {_fmt_brl(first_ov.remaining_amount)}{fee_hint}.',
                        **wa_extra,
                    }
                )
                ribbon_tag = 'Título em Atraso'
                ribbon_tone = 'rose'
                ribbon_text = (
                    f'{first_ov.display_code} está {max_days_overdue}d em atraso — '
                    f'{_fmt_brl(first_ov.remaining_amount)}.'
                )

        # 3) Avalista cadastrado em contrato com atraso
        guarantor = loan.guarantor_info
        if guarantor is not None and overdue_count > 0:
            g_label = guarantor.name or 'Garantia registrada'
            insights.append(
                {
                    'tone': 'amber',
                    'badge': 'Garantia Ativa',
                    'title': f'Contrato possui avalista/garantia: {g_label}',
                    'body': (
                        'Se não houver retorno do sacado, você pode acionar os dados '
                        'do avalista cadastrados na lateral.'
                    ),
                    'sonar_target': 'brd-guarantor-card',
                    'sonar_tone': 'amber',
                    'sonar_label': 'Dados do avalista aqui',
                }
            )
            if sonar_default is None:
                sonar_default = {
                    'target': 'brd-guarantor-card',
                    'tone': 'amber',
                    'label': f'Avalista: {g_label}',
                }

        # 4) Portal do Sacado (dica operacional para perfis com escrita quando sem interações)
        if (
            can_write
            and loan.can_access_public_portal
            and pending_installments > 0
            and len(collection_interactions) == 0
        ):
            insights.append(
                {
                    'tone': 'sky',
                    'badge': 'Portal do Sacado',
                    'title': 'Envie o carnê digital completo ao cliente',
                    'body': (
                        'Pelo Portal do Sacado, o cliente acompanha parcelas, baixa recibos '
                        'e copia o PIX Copia e Cola sozinho.'
                    ),
                    'sonar_target': 'brd-portal-card',
                    'sonar_tone': 'emerald',
                    'sonar_label': 'Compartilhe o carnê digital aqui',
                }
            )
            if sonar_default is None:
                sonar_default = {
                    'target': 'brd-portal-card',
                    'tone': 'emerald',
                    'label': 'Carnê digital do cliente',
                }

        # 5) Histórico limpo -> Quitação Antecipada
        if overdue_count == 0 and paid_installments > 0 and can_early_payoff and can_manage:
            if mood == 'calm':
                mood = 'celebrating'
            insights.append(
                {
                    'tone': 'emerald',
                    'badge': 'Bom Histórico',
                    'title': (
                        f'{paid_installments} de {loan.num_installments} parcela(s) quitada(s) '
                        'em dia'
                    ),
                    'body': (
                        'Se o cliente desejar adiantar o saldo restante, use Quitação Antecipada '
                        'com abatimento proporcional de juros.'
                    ),
                    'sonar_target': 'brd-early-payoff-btn',
                    'sonar_tone': 'emerald',
                    'sonar_label': 'Simular quitação antecipada',
                }
            )

        if not insights:
            insights.append(
                {
                    'tone': 'emerald' if loan.status == Loan.STATUS_PAID else 'slate',
                    'badge': loan.get_status_display(),
                    'title': f'Borderô {loan.display_code} — {loan.debtor.name}',
                    'body': (
                        f'{paid_installments}/{loan.num_installments} parcela(s) quitada(s) • '
                        f'Saldo em aberto: {_fmt_brl(remaining_amount)}.'
                    ),
                }
            )

        return {
            'chip': loan.display_code,
            'subtitle': f'{loan.display_code} • {loan.debtor.name}',
            'mood': mood,
            'dock_headline': (
                ribbon_text
                or f'{loan.display_code}: {paid_installments}/{loan.num_installments} pagas • '
                f'restam {_fmt_brl(remaining_amount)}.'
            ),
            'ribbon_tag': ribbon_tag,
            'ribbon_tone': ribbon_tone,
            'ribbon_text': ribbon_text,
            'ribbon_action': ribbon_action,
            'sonar_default': sonar_default,
            'insights': insights,
        }

    @classmethod
    def for_simulation_live(
        cls,
        *,
        selected_debtor: Debtor | None,
        simulation,
        credit_eval,
        bonus_eval,
        has_kyc: bool = True,
        has_overdue: bool = False,
        portfolio_capital: Decimal = Decimal('0.00'),
        has_guarantor_data: bool = False,
        is_proposal_review: bool = False,
        error_message: str | None = None,
    ) -> dict | None:
        if selected_debtor is None:
            return {
                'chip': 'Análise' if is_proposal_review else 'Simulador',
                'subtitle': 'Copiloto de Crédito ao Vivo',
                'mood': 'calm',
                'dock_headline': 'Selecione um cliente e informe o valor para parecer ao vivo.',
                'ribbon_tag': '',
                'ribbon_text': '',
                'insights': [
                    {
                        'tone': 'sky',
                        'badge': 'Simulador ao Vivo',
                        'title': 'Selecione o sacado para análise automática',
                        'body': (
                            'Assim que escolher o cliente, verifico limite, concentração, '
                            'KYC, bonificação e necessidade de garantia em tempo real.'
                        ),
                    }
                ],
            }

        insights: list[dict] = []
        mood = 'calm'
        ribbon_tag = 'Análise ao Vivo'
        ribbon_tone = 'emerald'
        ribbon_text = ''
        ribbon_action = None
        sonar_default = None

        proposed = (
            simulation.principal
            if simulation is not None
            else (credit_eval.proposed_amount if credit_eval is not None else Decimal('0.00'))
        )

        # 1) Bloqueio
        if selected_debtor.is_blocked:
            mood = 'angry'
            ribbon_tag = 'Cliente Bloqueado'
            ribbon_tone = 'rose'
            ribbon_text = (
                f'{selected_debtor.name} está bloqueado no cadastro. '
                'A emissão será impedida até desbloqueio gerencial.'
            )
            insights.append(
                {
                    'tone': 'rose',
                    'badge': 'Bloqueio',
                    'title': f'{selected_debtor.name} está bloqueado',
                    'body': 'Verifique a ficha do sacado antes de liberar crédito.',
                    'cta_label': 'Ver ficha',
                    'cta_url': reverse('customers:client_detail', args=(selected_debtor.pk,)),
                }
            )
        else:
            # 2) Limite de crédito excedido (com ajuste 1-clique!)
            if credit_eval is not None and credit_eval.is_exceeded:
                mood = 'angry'
                avail = credit_eval.available_credit or Decimal('0.00')
                fit_action = None
                if avail > Decimal('0.00'):
                    fit_action = {
                        'type': 'set_input',
                        'selector': 'input[name="amount_borrowed"]',
                        'value': _fmt_brl_input(avail),
                        'label': f'Ajustar p/ {_fmt_brl(avail)}',
                        'sonar_target': 'id_amount_borrowed',
                    }
                insights.append(
                    {
                        'tone': 'rose',
                        'badge': 'Limite Excedido',
                        'title': (
                            f'Excedente de {_fmt_brl(credit_eval.exceeded_amount)} sobre o teto '
                            f'({_fmt_brl(credit_eval.effective_limit)})'
                        ),
                        'body': (
                            f'Exposição projetada: {_fmt_brl(credit_eval.projected_exposure)}. '
                            f'Disponível hoje: {_fmt_brl(avail)}.'
                        ),
                        'action': fit_action,
                    }
                )
                ribbon_tag = 'Limite Excedido'
                ribbon_tone = 'rose'
                ribbon_text = (
                    f'Valor ultrapassa o limite de {selected_debtor.name} em '
                    f'{_fmt_brl(credit_eval.exceeded_amount)} (disponível: {_fmt_brl(avail)}).'
                )
                ribbon_action = fit_action

            # 3) Atraso em aberto
            if has_overdue:
                mood = 'angry'
                insights.append(
                    {
                        'tone': 'rose',
                        'badge': 'Inadimplência Ativa',
                        'title': 'Cliente possui promissória(s) em atraso',
                        'body': (
                            'Considere regularizar ou renegociar os títulos vencidos '
                            'antes de originar capital novo.'
                        ),
                        'cta_label': 'Ver ficha',
                        'cta_url': reverse('customers:client_detail', args=(selected_debtor.pk,)),
                    }
                )
                if not ribbon_text:
                    ribbon_tag = 'Alerta de Risco'
                    ribbon_tone = 'rose'
                    ribbon_text = (
                        f'Atenção: {selected_debtor.name} já possui título(s) vencido(s) '
                        'em aberto na carteira.'
                    )

            # 4) Concentração projetada > 25% da carteira
            if (
                credit_eval is not None
                and portfolio_capital > Decimal('0.00')
                and proposed > Decimal('0.00')
            ):
                projected_total_portfolio = portfolio_capital + proposed
                share_pct = (
                    (credit_eval.projected_exposure / projected_total_portfolio) * Decimal('100')
                ).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
                if share_pct > CONCENTRATION_THRESHOLD:
                    if mood == 'calm':
                        mood = 'alert'
                    share_str = f'{share_pct:.1f}'.replace('.', ',')
                    insights.append(
                        {
                            'tone': 'amber',
                            'badge': 'Concentração',
                            'title': f'Sacado passará a concentrar {share_str}% da carteira',
                            'body': (
                                f'Acima da referência de 25% em um único cliente '
                                f'({_fmt_brl(credit_eval.projected_exposure)} projetado).'
                            ),
                        }
                    )
                    if not ribbon_text:
                        ribbon_tag = 'Risco de Concentração'
                        ribbon_tone = 'amber'
                        ribbon_text = (
                            f'Com este valor, {selected_debtor.name} concentrará '
                            f'{share_str}% do capital na rua.'
                        )

            # 5) Valor alto sem KYC
            if not has_kyc and proposed >= HIGH_VALUE_KYC_THRESHOLD:
                if mood == 'calm':
                    mood = 'alert'
                insights.append(
                    {
                        'tone': 'amber',
                        'badge': 'Sem KYC',
                        'title': 'Valor >= R$ 1.000 sem documentos KYC na ficha',
                        'body': (
                            'Este cliente ainda não possui RG/CNH ou comprovante anexado. '
                            'Solicite documentação ou garantia complementar.'
                        ),
                    }
                )

            # 6) Score baixo sem avalista -> Sonar auto-expande o fieldset de Avalista!
            if (
                selected_debtor.trust_score < LOW_SCORE_GUARANTOR_THRESHOLD
                and not has_guarantor_data
            ):
                if mood == 'calm':
                    mood = 'alert'
                sonar_default = {
                    'target': 'sim-guarantor-box',
                    'tone': 'amber',
                    'label': 'Score baixo — adicione avalista ou garantia aqui',
                }
                insights.append(
                    {
                        'tone': 'amber',
                        'badge': 'Garantia Recomendada',
                        'title': (
                            f'Score {selected_debtor.trust_score} pts '
                            f'({selected_debtor.get_trust_tier_display()}) sem avalista'
                        ),
                        'body': (
                            'Para reduzir risco de perda, recomendo preencher Avalista / Garantia.'
                        ),
                        'sonar_target': 'sim-guarantor-box',
                        'sonar_tone': 'amber',
                        'sonar_label': 'Adicione avalista ou garantia aqui',
                    }
                )
                if not ribbon_text:
                    ribbon_tag = 'Garantia Recomendada'
                    ribbon_tone = 'amber'
                    ribbon_text = (
                        f'Score de {selected_debtor.trust_score} pts — vale adicionar '
                        'um avalista ou garantia antes de confirmar.'
                    )
                    ribbon_action = {
                        'type': 'sonar',
                        'target': 'sim-guarantor-box',
                        'tone': 'amber',
                        'label': 'Apontar Avalista',
                        'sonar_label': 'Preencha o avalista aqui',
                    }

            # 7) Bônus VIP / Bom Pagador aplicado (apenas quando a simulação é válida!)
            if (
                not error_message
                and simulation is not None
                and bonus_eval is not None
                and bonus_eval.eligible
                and not (credit_eval and credit_eval.is_exceeded)
                and not has_overdue
            ):
                disc_str = _fmt_pct(bonus_eval.discount_rate)
                eff_str = _fmt_pct(bonus_eval.effective_rate)
                base_str = _fmt_pct(bonus_eval.base_rate)
                if mood == 'calm':
                    mood = 'celebrating'
                insights.append(
                    {
                        'tone': 'emerald',
                        'badge': f'Bônus {bonus_eval.rule_label}',
                        'title': f'Desconto de -{disc_str} aplicado automaticamente!',
                        'body': (
                            f'Taxa efetiva: {eff_str} '
                            f'(base {base_str}). Ótimo perfil de pagamento.'
                        ),
                    }
                )
                if not ribbon_text:
                    ribbon_tag = 'Operação Ouro'
                    ribbon_tone = 'emerald'
                    ribbon_text = (
                        f'{selected_debtor.name} ({selected_debtor.trust_score} pts) recebeu '
                        f'bônus {bonus_eval.rule_label} (-{disc_str}).'
                    )

            # 8) Erro de validação/parâmetros incompletos na simulação
            if error_message or simulation is None:
                if mood == 'calm':
                    mood = 'alert'
                insights.append(
                    {
                        'tone': 'amber',
                        'badge': 'Ajuste de Parâmetros',
                        'title': 'Revise os campos para concluir a simulação',
                        'body': (
                            error_message
                            or 'Preencha valor principal, taxa e datas válidas para simular.'
                        ),
                    }
                )
            elif not insights:
                inst_hint = (
                    f' Parcela estimada: {_fmt_brl(simulation.installment_amount)}.'
                    if simulation is not None
                    else ''
                )
                insights.append(
                    {
                        'tone': 'emerald',
                        'badge': 'Parâmetros OK',
                        'title': f'Operação dentro do perfil de {selected_debtor.name}',
                        'body': (
                            f'Score {selected_debtor.trust_score} pts '
                            f'({selected_debtor.get_trust_tier_display()}).{inst_hint}'
                        ),
                    }
                )

        chip = 'Análise' if is_proposal_review else 'Simulador'
        default_headline = (
            f'{selected_debtor.name} — ajuste os parâmetros para concluir a simulação.'
            if (error_message or simulation is None) and not selected_debtor.is_blocked
            else f'{selected_debtor.name} ({selected_debtor.trust_score} pts) — simulação OK.'
        )
        return {
            'chip': chip,
            'subtitle': f'{chip} ao vivo • {selected_debtor.name}',
            'mood': mood,
            'dock_headline': ribbon_text or default_headline,
            'ribbon_tag': ribbon_tag,
            'ribbon_tone': ribbon_tone,
            'ribbon_text': ribbon_text,
            'ribbon_action': ribbon_action,
            'sonar_default': sonar_default,
            'insights': insights,
        }

    @classmethod
    def for_promissory_list(
        cls,
        *,
        tab: str,
        counts: dict,
        promissories,
        recent_receipt_tx=None,
        can_write: bool = False,
    ) -> dict:
        items = list(promissories)
        partial_count = sum(
            1 for p in items if p.status == LoanPayment.STATUS_PARTIALLY_PAID
        )
        overdue_total_count = int(counts.get('overdue') or 0)
        due_today_count = int(counts.get('due_today') or 0)

        insights: list[dict] = []
        mood = 'calm'
        ribbon_tag = 'Promissórias'
        ribbon_tone = 'sky'
        ribbon_text = ''
        ribbon_cta_label = ''
        ribbon_cta_url = ''

        sonar_default = None
        if recent_receipt_tx is not None:
            mood = 'celebrating'
            sonar_default = {
                'target': 'brd-recent-receipt',
                'tone': 'emerald',
                'label': 'Recibo pronto para envio',
            }
            wa_extra = {}
            if can_write and recent_receipt_tx.payment.loan.debtor.whatsapp:
                wa_extra = {
                    'secondary_cta_label': 'Enviar Recibo WA',
                    'secondary_cta_url': reverse(
                        'receipt-whatsapp', args=(recent_receipt_tx.pk,)
                    ),
                    'secondary_cta_external': True,
                }
            insights.append(
                {
                    'tone': 'emerald',
                    'badge': 'Recibo Pronto',
                    'title': f'Recibo {recent_receipt_tx.display_code} emitido!',
                    'body': 'Aproveite para enviar o comprovante digital no WhatsApp do cliente.',
                    'sonar_target': 'brd-recent-receipt',
                    'sonar_tone': 'emerald',
                    'sonar_label': 'Envie o recibo por aqui',
                    **wa_extra,
                }
            )

        if partial_count > 0:
            if mood == 'calm':
                mood = 'alert'
            insights.append(
                {
                    'tone': 'amber',
                    'badge': 'Pagamentos Parciais',
                    'title': f'{partial_count} título(s) nesta página com saldo residual parcial',
                    'body': 'Confira o saldo restante e combine a quitação final ou renegociação.',
                }
            )

        if tab != 'overdue' and overdue_total_count > 0:
            mood = 'angry'
            insights.append(
                {
                    'tone': 'rose',
                    'badge': 'Atrasadas na Carteira',
                    'title': f'{overdue_total_count} promissória(s) vencida(s) em outra aba',
                    'body': (
                        'Alterne para a aba Atrasadas para cobrar ou dar baixa em lote.'
                        if can_write
                        else 'Alterne para a aba Atrasadas para acompanhar os títulos vencidos.'
                    ),
                    'cta_label': 'Abrir aba Atrasadas',
                    'cta_url': f"{reverse('promissory-list')}?tab=overdue",
                }
            )
            ribbon_tag = 'Atrasadas'
            ribbon_tone = 'rose'
            ribbon_text = (
                f'Há {overdue_total_count} promissória(s) vencida(s) aguardando ação.'
            )
            ribbon_cta_label = 'Ver atrasadas'
            ribbon_cta_url = f"{reverse('promissory-list')}?tab=overdue"
        elif tab == 'overdue' and overdue_total_count > 0:
            mood = 'angry'
            insights.append(
                {
                    'tone': 'rose',
                    'badge': 'Dica de Ação',
                    'title': f'Você está vendo {overdue_total_count} título(s) vencido(s)',
                    'body': (
                        'Selecione vários títulos para usar a Baixa em Lote ou abra '
                        'a Central de Cobrança para registrar promessas de pagamento.'
                        if can_write
                        else 'Acompanhe os títulos vencidos ou consulte a Central de Cobrança.'
                    ),
                    'cta_label': 'Ir para Cobrança',
                    'cta_url': f"{reverse('collection-center')}?tab=overdue",
                }
            )
        elif tab != 'due_today' and due_today_count > 0:
            if mood == 'calm':
                mood = 'alert'
            insights.append(
                {
                    'tone': 'amber',
                    'badge': 'Vencendo Hoje',
                    'title': f'{due_today_count} promissória(s) vence(m) hoje',
                    'body': 'Acompanhe o PIX na aba Vencendo hoje.',
                    'cta_label': 'Ver hoje',
                    'cta_url': f"{reverse('promissory-list')}?tab=due_today",
                }
            )

        if can_write and tab != 'paid' and items:
            insights.append(
                {
                    'tone': 'sky',
                    'badge': 'Produtividade',
                    'title': 'Baixa em Lote disponível nesta aba',
                    'body': (
                        'Marque os checkboxes das parcelas quitadas hoje para baixar tudo '
                        'de uma vez com encargos calculados automaticamente.'
                    ),
                }
            )

        return {
            'chip': 'Promissórias',
            'subtitle': 'Central de Notas Promissórias',
            'mood': mood,
            'dock_headline': (
                ribbon_text
                or (
                    f'{overdue_total_count} vencida(s) na fila — use cobrança ou baixa em lote.'
                    if tab == 'overdue' and overdue_total_count > 0 and can_write
                    else (
                        f'{overdue_total_count} promissória(s) vencida(s) na aba atual.'
                        if tab == 'overdue' and overdue_total_count > 0
                        else f'{len(items)} promissória(s) nesta página.'
                    )
                )
            ),
            'ribbon_tag': ribbon_tag,
            'ribbon_tone': ribbon_tone,
            'ribbon_text': ribbon_text,
            'ribbon_cta_label': ribbon_cta_label,
            'ribbon_cta_url': ribbon_cta_url,
            'sonar_default': sonar_default,
            'insights': insights,
        }

    @classmethod
    def for_reports_center(cls, *, aging, dre) -> dict:
        insights: list[dict] = []
        mood = 'calm'
        sonar_default = None
        ribbon_tag = 'Resumo Gerencial'
        ribbon_tone = 'sky'
        ribbon_text = ''
        ribbon_action = None

        worst_bucket = max(
            aging.buckets,
            key=lambda b: (b.total_amount, b.count),
            default=None,
        )
        roi_hint = (
            f' (ROI de {_fmt_pct(dre.roi_percent)})'
            if dre.roi_percent is not None
            else ''
        )

        if worst_bucket is not None and worst_bucket.count > 0:
            is_severe = worst_bucket.code in {'31_60', '60_plus'}
            mood = 'angry' if is_severe else 'alert'
            target_id = f'aging-bucket-{worst_bucket.code}'
            sonar_default = {
                'target': target_id,
                'tone': 'rose' if is_severe else 'amber',
                'label': f'Maior gargalo: {worst_bucket.label}',
            }
            insights.append(
                {
                    'tone': 'rose' if is_severe else 'amber',
                    'badge': 'Maior Gargalo do Aging',
                    'title': (
                        f'Faixa {worst_bucket.label} concentra '
                        f'{_fmt_brl(worst_bucket.total_amount)} ({worst_bucket.count} título(s))'
                    ),
                    'body': (
                        f'Representa {_fmt_pct(worst_bucket.share_of_overdue_pct)} da '
                        f'inadimplência total ({_fmt_pct(aging.default_rate_pct)} da carteira). '
                        'Clique na faixa para agir.'
                    ),
                    'sonar_target': target_id,
                    'sonar_tone': 'rose' if is_severe else 'amber',
                    'sonar_label': f'Clique para inspecionar {worst_bucket.label}',
                }
            )
            ribbon_tag = 'Leitura do Relatório'
            ribbon_tone = 'rose' if is_severe else 'amber'
            ribbon_text = (
                f'Receita líquida no período: {_fmt_brl(dre.net_revenue)}{roi_hint}. '
                f'Maior foco de atraso: {worst_bucket.label} '
                f'({_fmt_brl(worst_bucket.total_amount)}).'
            )
            ribbon_action = {
                'type': 'sonar',
                'target': target_id,
                'tone': ribbon_tone,
                'label': f'Apontar {worst_bucket.label}',
                'sonar_label': f'Maior concentração: {worst_bucket.label}',
            }
        else:
            mood = 'celebrating' if dre.net_revenue > Decimal('0.00') else 'calm'
            ribbon_tag = 'Carteira Saudável'
            ribbon_tone = 'emerald'
            ribbon_text = (
                f'Zero inadimplência no Aging! Receita líquida realizada no período: '
                f'{_fmt_brl(dre.net_revenue)}{roi_hint}.'
            )

        insights.append(
            {
                'tone': 'emerald' if dre.net_revenue > Decimal('0.00') else 'slate',
                'badge': 'DRE Realizado',
                'title': f'Receita líquida de {_fmt_brl(dre.net_revenue)}{roi_hint}',
                'body': (
                    f'Total recebido em caixa: {_fmt_brl(dre.total_received)} '
                    f'({dre.transactions_count} lançamento(s) no período).'
                ),
                'sonar_target': 'reports-dre-section',
                'sonar_tone': 'emerald',
                'sonar_label': 'Detalhamento do DRE',
            }
        )

        return {
            'chip': 'Relatórios',
            'subtitle': 'Aging de Inadimplência & DRE',
            'mood': mood,
            'dock_headline': ribbon_text,
            'ribbon_tag': ribbon_tag,
            'ribbon_tone': ribbon_tone,
            'ribbon_text': ribbon_text,
            'ribbon_action': ribbon_action,
            'sonar_default': sonar_default,
            'insights': insights,
        }

    @classmethod
    def for_due_calendar(cls, *, cal) -> dict:
        insights: list[dict] = []
        mood = 'calm'
        ribbon_tag = 'Calendário'
        ribbon_tone = 'sky'
        ribbon_text = ''
        ribbon_action = None
        sonar_default = None

        peak_day = max(
            (d for d in cal.active_days if d.expected_count > 0),
            key=lambda d: (d.expected_total, d.expected_count),
            default=None,
        )
        if cal.month_overdue_count > 0:
            mood = 'angry'
        elif peak_day is not None and cal.month_open_total > Decimal('0.00'):
            mood = 'alert'

        if peak_day is not None:
            peak_str = peak_day.day_date.strftime('%d/%m')
            peak_iso = peak_day.day_date.isoformat()
            sonar_default = {
                'target': f'cal-day-{peak_iso}',
                'tone': 'amber',
                'label': f'Pico do mês: {peak_str} ({_fmt_brl(peak_day.expected_total)})',
            }
            insights.append(
                {
                    'tone': 'amber' if peak_day.open_total > Decimal('0.00') else 'emerald',
                    'badge': 'Dia de Pico',
                    'title': (
                        f'Dia {peak_str} concentra {_fmt_brl(peak_day.expected_total)} '
                        f'({peak_day.expected_count} promissória(s))'
                    ),
                    'body': (
                        'Vale enviar lembrete preventivo 2 dias antes para garantir '
                        'previsibilidade de caixa.'
                    ),
                    'sonar_target': f'cal-day-{peak_iso}',
                    'sonar_tone': 'amber',
                    'sonar_label': f'Dia de pico: {peak_str}',
                }
            )
            ribbon_tag = f'Pico em {peak_str}'
            ribbon_tone = 'amber' if cal.month_overdue_count == 0 else 'rose'
            ribbon_text = (
                f'Em {cal.month_label}, dia {peak_str} concentra '
                f'{_fmt_brl(peak_day.expected_total)} ({peak_day.expected_count} título(s)). '
                f'Ainda em aberto no mês: {_fmt_brl(cal.month_open_total)}.'
            )
            ribbon_action = {
                'type': 'sonar',
                'target': f'cal-day-{peak_iso}',
                'tone': 'amber',
                'label': f'Apontar {peak_str}',
                'sonar_label': f'Dia de pico: {peak_str}',
            }
        else:
            insights.append(
                {
                    'tone': 'slate',
                    'badge': cal.month_label,
                    'title': 'Sem vencimentos previstos neste mês',
                    'body': 'Navegue para outros meses ou emita novos borderôs.',
                }
            )

        return {
            'chip': 'Calendário',
            'subtitle': f'Previsibilidade • {cal.month_label}',
            'mood': mood,
            'dock_headline': (
                ribbon_text
                or f'{cal.month_label}: {_fmt_brl(cal.month_expected_total)} previsto.'
            ),
            'ribbon_tag': ribbon_tag,
            'ribbon_tone': ribbon_tone,
            'ribbon_text': ribbon_text,
            'ribbon_action': ribbon_action,
            'sonar_default': sonar_default,
            'insights': insights,
        }

    @classmethod
    def for_collection_center(
        cls,
        *,
        queue,
        tab: str,
        can_write: bool = False,
        today: date | None = None,
        current_full_path: str = '',
    ) -> tuple[dict, list[dict]]:
        ref = today or timezone.localdate()
        clean_path = _strip_query_params(current_full_path or reverse('collection-center'))
        encoded_next = quote_plus(clean_path)

        guided_targets: list[dict] = []
        if can_write and tab not in {'history', 'scheduled'}:
            seen_payment_ids: set[int] = set()

            def _add_ptp(ptp) -> None:
                if len(guided_targets) >= 15:
                    return
                debtor = ptp.debtor
                payment = ptp.payment
                is_open_payment = bool(payment and payment.is_open)
                if is_open_payment:
                    seen_payment_ids.add(payment.pk)
                is_broken = ptp.get_promise_state(ref) == 'broken'
                days_late = max(1, (ref - ptp.promised_date).days) if ptp.promised_date else 0
                if is_broken:
                    reason = (
                        f'Prometeu para {ptp.promised_date.strftime("%d/%m/%Y")} '
                        f'({days_late}d atrás)'
                    )
                else:
                    reason = (
                        f'Promessa combinada para hoje '
                        f'({ptp.promised_date.strftime("%d/%m/%Y")})'
                    )

                wa_url = ''
                if is_open_payment and debtor.whatsapp:
                    wa_url = reverse('promissory-whatsapp', args=(payment.pk,))
                elif debtor.whatsapp_link:
                    wa_url = debtor.whatsapp_link

                amount_val = (
                    payment.remaining_amount
                    if is_open_payment
                    else (ptp.promised_amount or Decimal('0.00'))
                )
                contact_qs = f'debtor={debtor.pk}'
                if payment:
                    contact_qs += f'&payment={payment.pk}'
                contact_qs += f'&reschedule=1&next={encoded_next}'

                guided_targets.append(
                    {
                        'id': f'ptp-{ptp.pk}',
                        'priority_label': 'Promessa Quebrada' if is_broken else 'Promessa Hoje',
                        'tone': 'rose' if is_broken else 'amber',
                        'debtor_name': debtor.name,
                        'debtor_url': reverse('customers:client_detail', args=(debtor.pk,)),
                        'debtor_edit_url': reverse('customers:client_update', args=(debtor.pk,)),
                        'code': payment.display_code if payment else 'Promessa geral',
                        'loan_url': (
                            reverse('loan-detail', args=(payment.loan_id,)) if payment else ''
                        ),
                        'amount_brl': _fmt_brl(amount_val) if amount_val > Decimal('0.00') else '',
                        'reason': reason,
                        'notes': (ptp.notes or '')[:140],
                        'whatsapp_url': wa_url,
                        'has_whatsapp': bool(wa_url),
                        'contact_modal_url': (
                            f"{reverse('collection-interaction-create')}?modal=1&{contact_qs}"
                        ),
                        'contact_fallback_url': (
                            f"{reverse('collection-interaction-create')}?{contact_qs}"
                        ),
                        'settle_modal_url': (
                            f"{reverse('promissory-settle', args=(payment.pk,))}"
                            f'?modal=1&next={encoded_next}'
                            if is_open_payment
                            else ''
                        ),
                        'settle_fallback_url': (
                            reverse('promissory-settle', args=(payment.pk,))
                            if is_open_payment
                            else ''
                        ),
                    }
                )

            def _add_payment(payment, *, priority_label: str, tone: str, reason: str) -> None:
                if len(guided_targets) >= 15 or payment.pk in seen_payment_ids:
                    return
                seen_payment_ids.add(payment.pk)
                debtor = payment.loan.debtor
                wa_url = (
                    reverse('promissory-whatsapp', args=(payment.pk,))
                    if debtor.whatsapp
                    else ''
                )
                contact_qs = f'debtor={debtor.pk}&payment={payment.pk}&next={encoded_next}'
                guided_targets.append(
                    {
                        'id': f'np-{payment.pk}',
                        'priority_label': priority_label,
                        'tone': tone,
                        'debtor_name': debtor.name,
                        'debtor_url': reverse('customers:client_detail', args=(debtor.pk,)),
                        'debtor_edit_url': reverse('customers:client_update', args=(debtor.pk,)),
                        'code': payment.display_code,
                        'loan_url': reverse('loan-detail', args=(payment.loan_id,)),
                        'amount_brl': _fmt_brl(payment.remaining_amount),
                        'reason': reason,
                        'notes': '',
                        'whatsapp_url': wa_url,
                        'has_whatsapp': bool(wa_url),
                        'contact_modal_url': (
                            f"{reverse('collection-interaction-create')}?modal=1&{contact_qs}"
                        ),
                        'contact_fallback_url': (
                            f"{reverse('collection-interaction-create')}?{contact_qs}"
                        ),
                        'settle_modal_url': (
                            f"{reverse('promissory-settle', args=(payment.pk,))}"
                            f'?modal=1&next={encoded_next}'
                        ),
                        'settle_fallback_url': reverse('promissory-settle', args=(payment.pk,)),
                    }
                )

            if tab in {'all', 'promises'}:
                for ptp in queue.promises_due_or_broken:
                    _add_ptp(ptp)
            if tab in {'all', 'overdue'}:
                for p in queue.overdue_no_contact:
                    days = p.days_overdue(ref)
                    _add_payment(
                        p,
                        priority_label='Atraso sem Contato',
                        tone='rose',
                        reason=f'Vencida há {days}d sem contato nos últimos 3 dias',
                    )
            if tab in {'all', 'due_today'}:
                for p in queue.due_today:
                    _add_payment(
                        p,
                        priority_label='Vence Hoje',
                        tone='amber',
                        reason='Vence hoje — envie lembrete com PIX Copia e Cola',
                    )
            if tab in {'all', 'preventive'}:
                for p in queue.preventive_d2:
                    _add_payment(
                        p,
                        priority_label='Preventivo',
                        tone='sky',
                        reason=f'Vence em {p.due_date.strftime("%d/%m/%Y")} — lembrete preventivo',
                    )

        total_actionable = int(queue.total_actionable_count or 0)
        total_amount = Decimal(str(queue.total_actionable_amount or '0'))
        broken_cnt = int(queue.broken_promises_count or 0)
        overdue_nc_cnt = int(queue.overdue_no_contact_count or 0)
        ptp_today_cnt = int(queue.promises_due_today_count or 0)
        due_today_cnt = int(queue.due_today_count or 0)

        if broken_cnt > 0 or overdue_nc_cnt > 0:
            mood = 'angry'
        elif ptp_today_cnt > 0 or due_today_cnt > 0:
            mood = 'alert'
        else:
            mood = 'calm'

        insights: list[dict] = []
        sonar_default = None
        if guided_targets:
            first = guided_targets[0]
            sonar_default = {
                'target': 'collection-guided-card',
                'tone': first['tone'],
                'label': f'Alvo #1: {first["debtor_name"]}',
            }
            insights.append(
                {
                    'tone': first['tone'],
                    'badge': 'Modo Guia Ativo',
                    'title': (
                        f'Alvo #1: {first["debtor_name"]} ({first["priority_label"]})'
                    ),
                    'body': (
                        f'{first["code"]}'
                        f'{" • " + first["amount_brl"] if first["amount_brl"] else ""}. '
                        f'{first["reason"]}. Use o card Modo Guia no topo para avançar '
                        '1 alvo por vez.'
                    ),
                    'sonar_target': 'collection-guided-card',
                    'sonar_tone': first['tone'],
                    'sonar_label': 'Resolva o Alvo #1 por aqui',
                }
            )
        elif total_actionable > 0:
            sonar_default = {
                'target': 'collection-kpis',
                'tone': 'rose' if mood == 'angry' else 'amber',
                'label': (
                    f'{total_actionable} '
                    f'{_plural(total_actionable, "pendência", "pendências")} na fila'
                ),
            }
            insights.append(
                {
                    'tone': 'rose' if mood == 'angry' else 'amber',
                    'badge': 'Resumo da Fila',
                    'title': (
                        f'{total_actionable} '
                        f'{_plural(total_actionable, "pendência", "pendências")} somando '
                        f'{_fmt_brl(total_amount)}'
                    ),
                    'body': (
                        f'{broken_cnt} '
                        f'{_plural(broken_cnt, "promessa quebrada", "promessas quebradas")} • '
                        f'{overdue_nc_cnt} sem contato >3d • {due_today_cnt} vencendo hoje.'
                    ),
                    'sonar_target': 'collection-kpis',
                    'sonar_tone': 'rose' if mood == 'angry' else 'amber',
                    'sonar_label': 'Prioridades da fila de hoje',
                }
            )
        else:
            insights.append(
                {
                    'tone': 'emerald',
                    'badge': 'Fila Zerada',
                    'title': 'Nenhuma cobrança pendente para hoje!',
                    'body': (
                        'Todas as promessas, atrasos sem contato e vencimentos do dia '
                        'estão sob controle.'
                    ),
                }
            )

        pend_word = _plural(total_actionable, 'pendência', 'pendências')
        dock_headline = (
            f'{total_actionable} {pend_word} hoje ({_fmt_brl(total_amount)}) — '
            f'{"use o Modo Guia." if guided_targets else "acompanhe pelos filtros."}'
            if total_actionable > 0
            else 'Fila de cobrança do dia zerada!'
        )

        page_ctx = {
            'chip': 'Cobrança',
            'subtitle': 'Central de Cobrança do Dia',
            'mood': mood,
            'dock_headline': dock_headline,
            'ribbon_tag': '',
            'ribbon_tone': 'slate',
            'ribbon_text': '',
            'sonar_default': sonar_default,
            'insights': insights,
        }
        return page_ctx, guided_targets
