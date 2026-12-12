import json
from typing import Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    SECRET_KEY: str
    DEBUG: bool = False
    ALLOWED_HOSTS: str | list[str] = ["*"]

    DB_NAME: Optional[str] = None
    DB_USER: Optional[str] = None
    DB_PASSWORD: Optional[str] = None
    DB_HOST: str = "localhost"
    DB_PORT: int = 5432
    DB_CONN_MAX_AGE: int = 60

    REDIS_URL: Optional[str] = None

    EMAIL_HOST: str = "localhost"
    EMAIL_PORT: int = 587
    EMAIL_HOST_USER: str = ""
    EMAIL_HOST_PASSWORD: str = ""
    EMAIL_USE_TLS: bool = True
    DEFAULT_FROM_EMAIL: str = "Djangiota <nao-responder@djangiota.local>"

    @field_validator("ALLOWED_HOSTS", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return []
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return [host.strip() for host in value.split(",") if host.strip()]
        return value

    @field_validator("DB_NAME", "DB_USER", "DB_PASSWORD", "REDIS_URL", mode="before")
    @classmethod
    def empty_str_to_none(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("DB_PORT", mode="before")
    @classmethod
    def default_db_port(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return 5432
        return value

    @field_validator("DB_CONN_MAX_AGE", mode="before")
    @classmethod
    def default_db_conn_max_age(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return 60
        return value

    @field_validator("EMAIL_PORT", mode="before")
    @classmethod
    def default_email_port(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return 587
        return value

    @property
    def use_postgres(self) -> bool:
        return bool(self.DB_NAME)

    @property
    def use_redis(self) -> bool:
        return bool(self.REDIS_URL)

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


settings = Settings()
