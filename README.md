# 🦈 Djangiota

Sistema financeiro para gestão formalizada de operações de crédito, borderôs, notas promissórias e rating de confiança por cliente.

## 🛠️ Stack

- **Linguagem**: Python 3.14+
- **Framework**: Django 6
- **Frontend**: Tailwind CSS + HTMX + Alpine.js
- **Banco**: PostgreSQL (Produção/Docker) | SQLite (Local automático quando `DB_NAME` está vazio)
- **Gerenciador**: `uv`
- **Configuração**: Pydantic Settings (`.env`)
- **Testes & Lint**: `pytest`, `pytest-django`, `ruff`
- **Infra**: Docker & Docker Compose

## 📌 Requisitos

- `uv` (Gerenciador de pacotes Python)
- Python 3.14+ (para rodar localmente sem Docker)
- Docker & Docker Compose (opcional)

## 🚀 Como Rodar

### Opção 1: Local (SQLite automático)

1. Copie `.env.sample` para `.env` mantendo `DB_NAME=` vazio.
2. Instale as dependências:
   ```bash
   uv sync
   ```
3. Aplique as migrações e crie um usuário:
   ```bash
   uv run python manage.py migrate
   uv run python manage.py createsuperuser
   ```
4. Inicie o servidor:
   ```bash
   uv run python manage.py runserver
   ```
5. Acesse `http://127.0.0.1:8000` (o login próprio está em `/auth/login/`).

### Opção 2: Com Docker (PostgreSQL)

Preencha `DB_NAME`, `DB_USER`, `DB_PASSWORD` e `DB_HOST=db` no `.env` e use o `Makefile`:

```bash
make up        # Sobe os containers (web, postgres, redis)
make migrate   # Roda as migrações
make superuser # Cria o superusuário
make test      # Executa a suíte pytest no container
```

## 🧪 Testes e Qualidade

```bash
uv run pytest
uv run ruff check .
```

## 🏗️ Estrutura

- **apps/users/**: Autenticação própria, empresas (multi-tenant), membros e mixins de isolamento.
- **apps/customers/**: Clientes (sacados) e rating de confiança.
- **apps/loans/**: Dashboard, empréstimos/borderôs e parcelas/notas promissórias.
- **core/**: Configurações globais (`settings.py`, `config.py`, `urls.py`).
- **templates/**: Design system base (`base.html`, `base_auth.html`) e componentes reutilizáveis.
