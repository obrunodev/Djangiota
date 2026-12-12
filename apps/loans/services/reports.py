import calendar
import csv
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import (
    Case,
    Count,
    DecimalField,
    ExpressionWrapper,
    F,
    FloatField,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Greatest, Least
from django.http import StreamingHttpResponse
from django.utils import timezone

from ..models import Loan, LoanPayment, LoanPaymentQuerySet, PaymentTransaction
from .calculator import add_months

TWO_PLACES = Decimal('0.01')
ONE_PLACE = Decimal('0.1')
MONEY_FIELD = DecimalField(max_digits=14, decimal_places=2)

AGING_BUCKET_SPECS: tuple[tuple[str, str, str], ...] = (
    ('1_7', '1 a 7 dias', 'Atraso recente'),
    ('8_30', '8 a 30 dias', 'Atraso moderado'),
    ('31_60', '31 a 60 dias', 'Atraso severo'),
    ('60_plus', 'Acima de 60 dias', 'Inadimplência crítica'),
)
VALID_AGING_BUCKETS = {code for code, _, _ in AGING_BUCKET_SPECS}

MONTH_NAMES_PT = (
    '',
    'Janeiro',
    'Fevereiro',
    'Março',
    'Abril',
    'Maio',
    'Junho',
    'Julho',
    'Agosto',
    'Setembro',
    'Outubro',
    'Novembro',
    'Dezembro',
)
WEEKDAY_HEADERS_PT = ('Dom', 'Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb')


class _CsvEchoBuffer:
    """Buffer leve de streaming para escrever linhas CSV diretamente na resposta HTTP."""

    def write(self, value: str) -> str:
        return value


def sanitize_csv_cell(value) -> str:
    """Protege células exportadas contra CSV/Excel Formula Injection (=, +, -, @, tab, cr)."""
    if value is None:
        return ''
    if isinstance(value, Decimal):
        quantized = value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        return f'{quantized:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    if isinstance(value, bool):
        return 'Sim' if value else 'Não'
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace('\r\n', ' ').replace('\n', ' ').replace('\r', ' ')
    formula_triggers = ('=', '+', '-', '@')
    if text and (
        text[0] in (*formula_triggers, '\t', '\r')
        or text.lstrip()[:1] in formula_triggers
    ):
        return f"'{text}"
    return text


def stream_csv_response(filename: str, headers: list[str], rows_iterable) -> StreamingHttpResponse:
    """Retorna StreamingHttpResponse CSV UTF-8 com BOM e delimitador ';' (padrão Excel PT-BR)."""

    def _row_generator():
        writer = csv.writer(_CsvEchoBuffer(), delimiter=';', quoting=csv.QUOTE_MINIMAL)
        # BOM UTF-8 para acentuação correta ao abrir diretamente no Excel PT-BR
        yield '\ufeff' + writer.writerow([sanitize_csv_cell(h) for h in headers])
        for row in rows_iterable:
            yield writer.writerow([sanitize_csv_cell(cell) for cell in row])

    safe_filename = ''.join(
        ch if (ch.isalnum() or ch in ('-', '_', '.')) else '-' for ch in filename
    )
    response = StreamingHttpResponse(
        _row_generator(),
        content_type='text/csv; charset=utf-8',
    )
    response['Content-Disposition'] = f'attachment; filename="{safe_filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store, max-age=0'
    return response


def aging_bucket_q(bucket: str, reference_date: date) -> Q | None:
    """Retorna Q-filter SQL para uma faixa específica de Aging de Inadimplência."""
    d1 = reference_date - timedelta(days=1)
    d7 = reference_date - timedelta(days=7)
    d8 = reference_date - timedelta(days=8)
    d30 = reference_date - timedelta(days=30)
    d31 = reference_date - timedelta(days=31)
    d60 = reference_date - timedelta(days=60)

    if bucket == '1_7':
        return Q(due_date__gte=d7, due_date__lte=d1)
    if bucket == '8_30':
        return Q(due_date__gte=d30, due_date__lte=d8)
    if bucket == '31_60':
        return Q(due_date__gte=d60, due_date__lte=d31)
    if bucket == '60_plus':
        return Q(due_date__lt=d60)
    return None


@dataclass(frozen=True)
class AgingBucketSummary:
    code: str
    label: str
    description: str
    count: int
    total_amount: Decimal
    share_of_overdue_pct: Decimal
    share_of_portfolio_pct: Decimal


@dataclass(frozen=True)
class AgingReport:
    reference_date: date
    buckets: tuple[AgingBucketSummary, ...]
    total_overdue_count: int
    total_overdue_amount: Decimal
    total_open_portfolio: Decimal
    default_rate_pct: Decimal


@dataclass(frozen=True)
class ProfitableClientRow:
    debtor_id: int
    debtor_name: str
    trust_score: int
    trust_tier: str
    tx_count: int
    total_received: Decimal
    realized_interest: Decimal
    late_fees: Decimal
    discounts: Decimal
    net_revenue: Decimal


@dataclass(frozen=True)
class DreReport:
    start_date: date
    end_date: date
    new_principal_loaned: Decimal
    new_loans_count: int
    renegotiated_principal: Decimal
    renegotiated_loans_count: int
    ticket_medio: Decimal
    avg_interest_rate: Decimal
    total_received: Decimal
    transactions_count: int
    realized_principal: Decimal
    realized_interest: Decimal
    late_fees_received: Decimal
    discounts_granted: Decimal
    gross_revenue: Decimal
    net_revenue: Decimal
    roi_percent: Decimal | None
    roi_base_label: str
    top_clients: tuple[ProfitableClientRow, ...]


@dataclass(frozen=True)
class CalendarDayCell:
    day_date: date
    in_month: bool
    is_today: bool
    expected_count: int
    expected_total: Decimal
    open_total: Decimal
    overdue_count: int
    received_count: int
    received_total: Decimal

    @property
    def has_activity(self) -> bool:
        return self.expected_count > 0 or self.received_count > 0


@dataclass(frozen=True)
class CalendarMonthView:
    year: int
    month: int
    month_param: str
    month_label: str
    prev_month_param: str
    next_month_param: str
    today: date
    weeks: tuple[tuple[CalendarDayCell, ...], ...]
    active_days: tuple[CalendarDayCell, ...]
    month_expected_total: Decimal
    month_open_total: Decimal
    month_received_total: Decimal
    month_expected_count: int
    month_overdue_count: int


def _late_fee_cash_tx_expression():
    """Parcela de multa/mora efetivamente recebida em caixa neste lançamento (limitada a amount)."""
    return Least(
        Greatest(F('late_fee_part'), Value(Decimal('0.00')), output_field=MONEY_FIELD),
        F('amount'),
        output_field=MONEY_FIELD,
    )


def _realized_interest_tx_expression():
    """Expressão SQL que separa os juros brutos sobre a parcela nominal liquidada no lançamento."""
    # Base nominal liquidada (restaura discount_part para evitar dupla dedução no DRE líquido)
    fee_cash = _late_fee_cash_tx_expression()
    settled_nominal = Cast(
        Greatest(
            F('amount') - fee_cash + F('discount_part'),
            Value(Decimal('0.00')),
            output_field=MONEY_FIELD,
        ),
        output_field=FloatField(),
    )
    # Cast explícito para FloatField impede truncamento de divisão inteira no SQLite;
    # fallback legado só dispara quando principal_part == 0 e interest_part == 0.
    interest_ratio = Case(
        When(
            payment__interest_part__gt=Decimal('0.00'),
            payment__amount__gt=Decimal('0.00'),
            then=Least(
                ExpressionWrapper(
                    Cast(F('payment__interest_part'), output_field=FloatField())
                    / Cast(F('payment__amount'), output_field=FloatField()),
                    output_field=FloatField(),
                ),
                Value(1.0, output_field=FloatField()),
                output_field=FloatField(),
            ),
        ),
        When(
            payment__principal_part=Decimal('0.00'),
            payment__interest_part=Decimal('0.00'),
            payment__loan__total_interest__gt=Decimal('0.00'),
            payment__loan__final_amount__gt=Decimal('0.00'),
            then=Least(
                ExpressionWrapper(
                    Cast(F('payment__loan__total_interest'), output_field=FloatField())
                    / Cast(F('payment__loan__final_amount'), output_field=FloatField()),
                    output_field=FloatField(),
                ),
                Value(1.0, output_field=FloatField()),
                output_field=FloatField(),
            ),
        ),
        default=Value(0.0),
        output_field=FloatField(),
    )
    return ExpressionWrapper(settled_nominal * interest_ratio, output_field=FloatField())


class PortfolioReportService:
    """Motor SQL de Relatórios Gerenciais (Aging, DRE / Rentabilidade) e Calendário."""

    @classmethod
    def build_aging_report(cls, company, *, reference_date: date | None = None) -> AgingReport:
        ref = reference_date or timezone.localdate()
        rem_expr = LoanPaymentQuerySet.remaining_amount_expression()

        active_loan_q = Q(loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE])
        open_q = active_loan_q & Q(
            status__in=[
                LoanPayment.STATUS_PENDING,
                LoanPayment.STATUS_OVERDUE,
                LoanPayment.STATUS_PARTIALLY_PAID,
            ]
        )
        overdue_dated_q = open_q & Q(due_date__lt=ref)

        q_1_7 = overdue_dated_q & aging_bucket_q('1_7', ref)
        q_8_30 = overdue_dated_q & aging_bucket_q('8_30', ref)
        q_31_60 = overdue_dated_q & aging_bucket_q('31_60', ref)
        q_60_plus = overdue_dated_q & aging_bucket_q('60_plus', ref)

        # 1 única query SQL agregando toda a carteira aberta e todas as faixas de Aging
        stats = LoanPayment.objects.filter(loan__company=company).aggregate(
            total_open=Coalesce(Sum(rem_expr, filter=open_q), Value(Decimal('0.00'))),
            c_1_7=Count('id', filter=q_1_7),
            v_1_7=Coalesce(Sum(rem_expr, filter=q_1_7), Value(Decimal('0.00'))),
            c_8_30=Count('id', filter=q_8_30),
            v_8_30=Coalesce(Sum(rem_expr, filter=q_8_30), Value(Decimal('0.00'))),
            c_31_60=Count('id', filter=q_31_60),
            v_31_60=Coalesce(Sum(rem_expr, filter=q_31_60), Value(Decimal('0.00'))),
            c_60_plus=Count('id', filter=q_60_plus),
            v_60_plus=Coalesce(Sum(rem_expr, filter=q_60_plus), Value(Decimal('0.00'))),
        )

        def _q2(raw_val) -> Decimal:
            return Decimal(str(raw_val)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        total_open = _q2(stats['total_open'])
        raw_buckets = [
            ('1_7', stats['c_1_7'] or 0, _q2(stats['v_1_7'])),
            ('8_30', stats['c_8_30'] or 0, _q2(stats['v_8_30'])),
            ('31_60', stats['c_31_60'] or 0, _q2(stats['v_31_60'])),
            ('60_plus', stats['c_60_plus'] or 0, _q2(stats['v_60_plus'])),
        ]
        total_overdue_count = sum(c for _, c, _ in raw_buckets)
        total_overdue_amount = sum((v for _, _, v in raw_buckets), Decimal('0.00')).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )

        spec_map = {code: (label, desc) for code, label, desc in AGING_BUCKET_SPECS}
        buckets: list[AgingBucketSummary] = []
        for code, count, amount in raw_buckets:
            label, desc = spec_map[code]
            share_overdue = (
                (amount / total_overdue_amount * Decimal('100')).quantize(
                    ONE_PLACE, rounding=ROUND_HALF_UP
                )
                if total_overdue_amount > Decimal('0.00')
                else Decimal('0.0')
            )
            share_portfolio = (
                (amount / total_open * Decimal('100')).quantize(ONE_PLACE, rounding=ROUND_HALF_UP)
                if total_open > Decimal('0.00')
                else Decimal('0.0')
            )
            buckets.append(
                AgingBucketSummary(
                    code=code,
                    label=label,
                    description=desc,
                    count=count,
                    total_amount=amount,
                    share_of_overdue_pct=share_overdue,
                    share_of_portfolio_pct=share_portfolio,
                )
            )

        default_rate = (
            (total_overdue_amount / total_open * Decimal('100')).quantize(
                ONE_PLACE, rounding=ROUND_HALF_UP
            )
            if total_open > Decimal('0.00')
            else Decimal('0.0')
        )

        return AgingReport(
            reference_date=ref,
            buckets=tuple(buckets),
            total_overdue_count=total_overdue_count,
            total_overdue_amount=total_overdue_amount,
            total_open_portfolio=total_open,
            default_rate_pct=default_rate,
        )

    @classmethod
    def build_dre_report(
        cls,
        company,
        *,
        start_date: date,
        end_date: date,
        open_portfolio_fallback: Decimal | None = None,
    ) -> DreReport:
        if end_date < start_date:
            start_date, end_date = end_date, start_date

        # 1) Originação no período (separando Originação Nova × Renegociada em 1 query SQL)
        formalized_statuses = [
            Loan.STATUS_ACTIVE,
            Loan.STATUS_OVERDUE,
            Loan.STATUS_PAID,
            Loan.STATUS_RENEGOTIATED,
        ]
        weighted_rate_expr = ExpressionWrapper(
            F('amount_borrowed') * F('effective_interest_rate'),
            output_field=DecimalField(max_digits=18, decimal_places=4),
        )
        new_q = Q(origin_type=Loan.ORIGIN_NEW)
        reneg_q = Q(origin_type=Loan.ORIGIN_RENEGOTIATION)

        loan_agg = Loan.objects.filter(
            company=company,
            status__in=formalized_statuses,
            loan_date__gte=start_date,
            loan_date__lte=end_date,
        ).aggregate(
            new_principal=Coalesce(Sum('amount_borrowed', filter=new_q), Value(Decimal('0.00'))),
            new_count=Count('id', filter=new_q),
            reneg_principal=Coalesce(
                Sum('amount_borrowed', filter=reneg_q), Value(Decimal('0.00'))
            ),
            reneg_count=Count('id', filter=reneg_q),
            weighted_rate_num=Coalesce(
                Sum(weighted_rate_expr, filter=new_q),
                Value(Decimal('0.0000')),
                output_field=DecimalField(max_digits=18, decimal_places=4),
            ),
        )
        new_principal = Decimal(str(loan_agg['new_principal'])).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        new_count = loan_agg['new_count'] or 0
        reneg_principal = Decimal(str(loan_agg['reneg_principal'])).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        reneg_count = loan_agg['reneg_count'] or 0
        ticket_medio = (
            (new_principal / Decimal(new_count)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            if new_count > 0
            else Decimal('0.00')
        )
        avg_rate = (
            (Decimal(str(loan_agg['weighted_rate_num'])) / new_principal).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
            if new_principal > Decimal('0.00')
            else Decimal('0.00')
        )

        # 2) Recebimentos reais por PaymentTransaction.paid_at no período (1 query SQL)
        late_fee_cash_expr = _late_fee_cash_tx_expression()
        realized_interest_expr = _realized_interest_tx_expression()
        tx_qs = PaymentTransaction.objects.filter(
            company=company,
            reversed_at__isnull=True,
            paid_at__gte=start_date,
            paid_at__lte=end_date,
        )
        tx_agg = tx_qs.aggregate(
            total_received=Coalesce(Sum('amount'), Value(Decimal('0.00'))),
            tx_count=Count('id'),
            late_fees=Coalesce(
                Sum(late_fee_cash_expr),
                Value(Decimal('0.00'), output_field=MONEY_FIELD),
            ),
            discounts=Coalesce(
                Sum('discount_part'),
                Value(Decimal('0.00')),
            ),
            realized_interest=Coalesce(
                Sum(realized_interest_expr),
                Value(0.0, output_field=FloatField()),
            ),
        )

        total_received = Decimal(str(tx_agg['total_received'])).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        tx_count = tx_agg['tx_count'] or 0
        late_fees = Decimal(str(tx_agg['late_fees'])).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        discounts = max(
            Decimal('0.00'),
            Decimal(str(tx_agg['discounts'])).quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        )
        raw_interest = Decimal(f"{float(tx_agg['realized_interest'] or 0.0):.6f}").quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        nominal_cap = max(Decimal('0.00'), total_received - late_fees + discounts)
        realized_interest = min(nominal_cap, max(Decimal('0.00'), raw_interest)).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        gross_revenue = (realized_interest + late_fees).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        net_revenue = (gross_revenue - discounts).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        realized_principal = min(
            total_received,
            max(
                Decimal('0.00'),
                (total_received - net_revenue).quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
            ),
        ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        if new_principal > Decimal('0.00'):
            roi_percent: Decimal | None = (
                (net_revenue / new_principal) * Decimal('100')
            ).quantize(ONE_PLACE, rounding=ROUND_HALF_UP)
            roi_base_label = 'sobre o capital novo emprestado no período'
        elif open_portfolio_fallback and open_portfolio_fallback > Decimal('0.00'):
            roi_percent = ((net_revenue / open_portfolio_fallback) * Decimal('100')).quantize(
                ONE_PLACE, rounding=ROUND_HALF_UP
            )
            roi_base_label = 'sobre o saldo aberto atual da carteira'
        else:
            roi_percent = None
            roi_base_label = 'sem capital alocado no período'

        # 3) Ranking dos 10 clientes mais rentáveis no período (1 query SQL agrupada)
        client_rows_raw = (
            tx_qs.values(
                'payment__loan__debtor_id',
                'payment__loan__debtor__name',
                'payment__loan__debtor__trust_score',
                'payment__loan__debtor__trust_tier',
            )
            .annotate(
                tx_count=Count('id'),
                total_received=Coalesce(Sum('amount'), Value(Decimal('0.00'))),
                realized_interest=Coalesce(
                    Sum(realized_interest_expr),
                    Value(0.0, output_field=FloatField()),
                ),
                late_fees=Coalesce(
                    Sum(late_fee_cash_expr),
                    Value(Decimal('0.00'), output_field=MONEY_FIELD),
                ),
                discounts=Greatest(
                    Coalesce(Sum('discount_part'), Value(Decimal('0.00'))),
                    Value(Decimal('0.00')),
                    output_field=MONEY_FIELD,
                ),
            )
            .annotate(
                net_revenue_sql=ExpressionWrapper(
                    F('realized_interest')
                    + Cast(F('late_fees'), output_field=FloatField())
                    - Cast(F('discounts'), output_field=FloatField()),
                    output_field=FloatField(),
                )
            )
            .order_by('-net_revenue_sql', '-total_received')[:10]
        )

        ranked_clients: list[ProfitableClientRow] = []
        for row in client_rows_raw:
            c_rec = Decimal(str(row['total_received'])).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            c_fees = Decimal(str(row['late_fees'])).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            c_disc = max(
                Decimal('0.00'),
                Decimal(str(row['discounts'])).quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
            )
            c_raw_int = Decimal(f"{float(row['realized_interest'] or 0.0):.6f}").quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
            c_cap = max(Decimal('0.00'), c_rec - c_fees + c_disc)
            c_int = min(c_cap, max(Decimal('0.00'), c_raw_int))
            c_net = (c_int + c_fees - c_disc).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            ranked_clients.append(
                ProfitableClientRow(
                    debtor_id=row['payment__loan__debtor_id'],
                    debtor_name=row['payment__loan__debtor__name'],
                    trust_score=row['payment__loan__debtor__trust_score'],
                    trust_tier=row['payment__loan__debtor__trust_tier'],
                    tx_count=row['tx_count'] or 0,
                    total_received=c_rec,
                    realized_interest=c_int,
                    late_fees=c_fees,
                    discounts=c_disc,
                    net_revenue=c_net,
                )
            )
        ranked_clients.sort(key=lambda r: (r.net_revenue, r.total_received), reverse=True)

        return DreReport(
            start_date=start_date,
            end_date=end_date,
            new_principal_loaned=new_principal,
            new_loans_count=new_count,
            renegotiated_principal=reneg_principal,
            renegotiated_loans_count=reneg_count,
            ticket_medio=ticket_medio,
            avg_interest_rate=avg_rate,
            total_received=total_received,
            transactions_count=tx_count,
            realized_principal=realized_principal,
            realized_interest=realized_interest,
            late_fees_received=late_fees,
            discounts_granted=discounts,
            gross_revenue=gross_revenue,
            net_revenue=net_revenue,
            roi_percent=roi_percent,
            roi_base_label=roi_base_label,
            top_clients=tuple(ranked_clients[:10]),
        )

    @classmethod
    def build_calendar_month(
        cls,
        company,
        *,
        year: int,
        month: int,
        reference_date: date | None = None,
    ) -> CalendarMonthView:
        today = reference_date or timezone.localdate()
        m_start = date(year, month, 1)
        m_end = add_months(m_start, 1)
        prev_start = add_months(m_start, -1)

        rem_expr = LoanPaymentQuerySet.remaining_amount_expression()
        active_loan_q = Q(loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE])
        open_q = active_loan_q & Q(
            status__in=[
                LoanPayment.STATUS_PENDING,
                LoanPayment.STATUS_OVERDUE,
                LoanPayment.STATUS_PARTIALLY_PAID,
            ]
        )
        overdue_q = open_q & (Q(status=LoanPayment.STATUS_OVERDUE) | Q(due_date__lt=today))

        # 1) Agregação diária de vencimentos previstos (1 query SQL)
        expected_rows = (
            LoanPayment.objects.filter(
                loan__company=company,
                due_date__gte=m_start,
                due_date__lt=m_end,
            )
            .exclude(status=LoanPayment.STATUS_CANCELLED)
            .exclude(
                loan__status__in=[
                    Loan.STATUS_PENDING_APPROVAL,
                    Loan.STATUS_REJECTED,
                    Loan.STATUS_CANCELLED,
                ]
            )
            .values('due_date')
            .annotate(
                expected_count=Count('id'),
                expected_total=Coalesce(Sum('amount'), Value(Decimal('0.00'))),
                open_total=Coalesce(Sum(rem_expr, filter=open_q), Value(Decimal('0.00'))),
                overdue_count=Count('id', filter=overdue_q),
            )
        )
        expected_by_day = {
            row['due_date']: {
                'expected_count': row['expected_count'] or 0,
                'expected_total': Decimal(str(row['expected_total'])).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                ),
                'open_total': Decimal(str(row['open_total'])).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                ),
                'overdue_count': row['overdue_count'] or 0,
            }
            for row in expected_rows
        }

        # 2) Agregação diária de recebimentos reais no caixa (1 query SQL)
        received_rows = (
            PaymentTransaction.objects.filter(
                company=company,
                reversed_at__isnull=True,
                paid_at__gte=m_start,
                paid_at__lt=m_end,
            )
            .values('paid_at')
            .annotate(
                received_count=Count('id'),
                received_total=Coalesce(Sum('amount'), Value(Decimal('0.00'))),
            )
        )
        received_by_day = {
            row['paid_at']: {
                'received_count': row['received_count'] or 0,
                'received_total': Decimal(str(row['received_total'])).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                ),
            }
            for row in received_rows
        }

        cal = calendar.Calendar(firstweekday=6)  # Domingo primeiro (padrão BR)
        weeks_built: list[tuple[CalendarDayCell, ...]] = []
        active_days: list[CalendarDayCell] = []
        month_expected_total = Decimal('0.00')
        month_open_total = Decimal('0.00')
        month_received_total = Decimal('0.00')
        month_expected_count = 0
        month_overdue_count = 0

        for week_dates in cal.monthdatescalendar(year, month):
            row_cells: list[CalendarDayCell] = []
            for d in week_dates:
                in_month = d.month == month and d.year == year
                exp = expected_by_day.get(d) if in_month else None
                rec = received_by_day.get(d) if in_month else None
                cell = CalendarDayCell(
                    day_date=d,
                    in_month=in_month,
                    is_today=d == today,
                    expected_count=exp['expected_count'] if exp else 0,
                    expected_total=exp['expected_total'] if exp else Decimal('0.00'),
                    open_total=exp['open_total'] if exp else Decimal('0.00'),
                    overdue_count=exp['overdue_count'] if exp else 0,
                    received_count=rec['received_count'] if rec else 0,
                    received_total=rec['received_total'] if rec else Decimal('0.00'),
                )
                row_cells.append(cell)
                if in_month:
                    month_expected_total += cell.expected_total
                    month_open_total += cell.open_total
                    month_received_total += cell.received_total
                    month_expected_count += cell.expected_count
                    month_overdue_count += cell.overdue_count
                    if cell.has_activity:
                        active_days.append(cell)
            weeks_built.append(tuple(row_cells))

        return CalendarMonthView(
            year=year,
            month=month,
            month_param=f'{year:04d}-{month:02d}',
            month_label=f'{MONTH_NAMES_PT[month]} de {year}',
            prev_month_param=f'{prev_start.year:04d}-{prev_start.month:02d}',
            next_month_param=f'{m_end.year:04d}-{m_end.month:02d}',
            today=today,
            weeks=tuple(weeks_built),
            active_days=tuple(active_days),
            month_expected_total=month_expected_total.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
            month_open_total=month_open_total.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
            month_received_total=month_received_total.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
            month_expected_count=month_expected_count,
            month_overdue_count=month_overdue_count,
        )
