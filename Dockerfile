FROM python:3.14-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Diretório de trabalho
WORKDIR /app

# Instala dependências do sistema (necessárias para o Postgres/Psycopg)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev gcc && \
    rm -rf /var/lib/apt/lists/*

# Copia arquivos de dependência primeiro (aproveita o cache do Docker)
COPY pyproject.toml uv.lock .python-version ./

# Instala as dependências sem instalar o projeto em si
RUN uv sync --frozen --no-cache

# Copia o restante do código
COPY . .

# Coleta arquivos estáticos (WhiteNoise CompressedManifestStaticFilesStorage)
RUN SECRET_KEY=build-collectstatic-placeholder DEBUG=False \
    uv run python manage.py collectstatic --noinput

EXPOSE 8000

# Comando padrão de produção (Gunicorn + WhiteNoise)
CMD ["uv", "run", "gunicorn", "core.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3", "--timeout", "60", "--access-logfile", "-"]
