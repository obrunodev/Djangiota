# 🦈 Djangiota

Sistema web para gestão formalizada de operações de crédito pessoal/empresarial utilizando **Borderôs**, **Notas Promissórias**, **Rating de Confiança dinâmico com Bonificação de juros** e um **Avatar Interativo de Tubarão** que monitora a carteira em tempo real.

## ✨ Funcionalidades do MVP

- **Multi-empresa (Carteiras Isoladas):** login/cadastro próprios, onboarding de carteira e isolamento multi-tenant completo.
- **Clientes (Sacados):** cadastro com CPF/CNPJ validado, endereço, bloqueio manual, atalho WhatsApp (`wa.me`), Ficha Financeira completa e **Rating de Confiança (0–1000)**.
- **Pedidos -> Borderôs -> Notas Promissórias:** fila de pedidos pendentes para análise/aprovação, emissão automática de Borderôs (`BRD-YYYY-NNNN`) e Notas Promissórias (`NP-YYYY-NNNN-XX/YY`), simulador HTMX ao vivo, baixas totais/parciais, estornos, sincronização de atrasos e **impressão formal A4/PDF** com valor e data por extenso.
- **Rating de Confiança & Bonificação:** motor automático de ganho/perda de pontos por pagamento antecipado (`+30`), em dia (`+20`), borderô quitado sem atrasos (`+50`) e atrasos (`-15` a `-80`, com penalidades idempotentes), extrato auditável e política configurável por empresa para **juros reduzidos a bons pagantes**.
- **Avatar Interativo do Tubarão:** mascote SVG animado que nada pela tela com 4 expressões (`calm`, `alert`, `angry`, `celebrating`), balões de fala sobre pendências reais, CTAs diretos, Central do Radar, Modo Barbatana (minimizado) e reações instantâneas.
- **Dashboard Executivo:** KPIs reais (Capital na Rua, Juros Projetados, Recebido no Mês, Inadimplência, Pedidos Pendentes), gráfico 6 meses Previsto × Recebido e Radar de Confiança.

## 🛠️ Stack

- **Backend:** Python 3.14+ • Django 6 • Pydantic Settings • `uv`
- **Frontend:** Tailwind CSS • HTMX • Alpine.js • SVG + Vanilla JS leve
- **Banco:** PostgreSQL (Produção/Docker) | SQLite (automático localmente quando `DB_NAME` está vazio)
- **Qualidade:** `pytest`, `pytest-django`, `ruff` e GitHub Actions CI

## 🚀 Como Rodar (Local com Demo Pronta)

1. Copie `.env.sample` para `.env` (mantenha `DB_NAME=` vazio para SQLite local).
2. Instale dependências, aplique migrations e popule o ambiente de demonstração:
   ```bash
   uv sync
   uv run python manage.py migrate
   uv run python manage.py seed_demo --reset
   ```
3. Inicie o servidor:
   ```bash
   uv run python manage.py runserver
   ```
4. Acesse `http://127.0.0.1:8000` com `admin` / `admin123`.
   - **`Djangiota Demo`**: carteira completa com pedidos pendentes, promissórias atrasadas, vencimentos de hoje e clientes em todas as faixas de score (Tubarão em alerta/caçador).
   - **`Águas Calmas Crédito`**: segunda carteira 100% em dia (troque na sidebar para ver o Tubarão no modo tranquilo de óculos escuros!).

## 🐳 Docker (PostgreSQL)

Preencha `DB_NAME`, `DB_USER`, `DB_PASSWORD` e `DB_HOST=db` no `.env`:

```bash
make up
make migrate
make superuser
```

## 🧪 Testes & Lint

```bash
uv run pytest -v
uv run ruff check .
```

## 🏗️ Estrutura do Projeto

- **`apps/users/`**: Autenticação própria, empresas (multi-tenant), mixins de isolamento e comando `seed_demo`.
- **`apps/customers/`**: Clientes (sacados), validadores CPF/CNPJ, Rating de Confiança (`TrustScoreService`) e Política de Bonificação (`BonusPolicyService`).
- **`apps/loans/`**: Dashboard Executivo, Pedidos, Borderôs, Notas Promissórias, motor financeiro (`BorderoCalculatorService`), baixas (`PromissoryPaymentService`) e layouts de impressão.
- **`apps/shark/`**: Motor de briefing de pendências (`SharkAdvisorService`) e endpoints `/api/shark/briefing/` e `/api/shark/dismiss/`.
- **`templates/` & `static/`**: Design System Tailwind/HTMX/Alpine, layouts de impressão A4 e Avatar do Tubarão (`shark_avatar.html`, `shark.css`, `shark.js`).
