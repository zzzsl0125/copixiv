"""Deployment-layer application configuration — Pydantic Settings with YAML + env support.

Only process-boot deployment parameters live here (read-only after startup):
  - ``database_url``: PostgreSQL 16 connection URL
  - ``data_dir``: root directory for downloads, backups, exports, and logs (default ``./runtime``)
  - ``server``: bind host/port, CIDR allow-list, Host allow-list, and CORS origins

All mutable runtime settings (proxy, export format/naming, browse defaults, Telegram,
per-source configs) live strictly in PostgreSQL (``setting`` / ``source_config``).

Load order (highest precedence first):
  1. Explicit init kwargs (``AppConfig(...)``)
  2. Environment variables (prefix ``COPIXIV_``, nested delimiter ``__``)
  3. YAML file (loaded explicitly by :func:`load_config`, never implicitly
     on direct ``AppConfig()`` instantiation)
  4. Model defaults
"""

from __future__ import annotations

import ipaddress
from contextvars import ContextVar
from pathlib import Path

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

DEFAULT_ALLOWED_CIDRS: tuple[str, ...] = ("127.0.0.0/8", "::1/128")


def _default_allowed_cidrs() -> list[str]:
    return list(DEFAULT_ALLOWED_CIDRS)


def _format_host_for_url(host: str) -> str:
    """Bracket bare IPv6 literals for HTTP origin URLs."""
    cleaned = host.strip()
    if ":" in cleaned and not cleaned.startswith("["):
        return f"[{cleaned}]"
    return cleaned


class ServerConfig(BaseModel):
    """HTTP server binding and network/origin guardrails (Localhost + EasyTier)."""

    model_config = ConfigDict(extra="forbid")

    bind_host: str = "127.0.0.1"
    port: int = Field(default=9000, ge=1, le=65535)
    allowed_cidrs: list[str] = Field(default_factory=_default_allowed_cidrs)
    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_origins: list[str] | None = None  # None=由 localhost + allowed_hosts 推导；[]=禁用跨域

    @field_validator("allowed_cidrs")
    @classmethod
    def _validate_cidrs(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in values:
            cleaned = str(raw).strip()
            if not cleaned:
                continue
            try:
                net = ipaddress.ip_network(cleaned, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid CIDR entry in server.allowed_cidrs: {raw!r}") from exc
            normalized.append(str(net))
        return normalized

    @model_validator(mode="after")
    def _derive_allowed_origins(self) -> ServerConfig:
        if self.allowed_origins is None:
            # Always keep localhost & 127.0.0.1 alongside explicit allowed_hosts,
            # and preserve default HTTP/HTTPS ports (80/443) as well as server/dev ports.
            hosts = list(
                dict.fromkeys(
                    ["localhost", "127.0.0.1", *(h.strip() for h in self.allowed_hosts if h.strip())]
                )
            )
            ports = list(dict.fromkeys([self.port, 9000, 5173, 4173]))
            origins: list[str] = []
            for host in hosts:
                url_host = _format_host_for_url(host)
                origins.append(f"http://{url_host}")
                origins.append(f"https://{url_host}")
                for port in ports:
                    if port not in (80, 443):
                        origins.append(f"http://{url_host}:{port}")
                        origins.append(f"https://{url_host}:{port}")
            self.allowed_origins = list(dict.fromkeys(origins))
        return self


_DEFAULT_CONFIG_PATH = Path("config.yaml")

# Scoped YAML path bound only inside load_config() so direct AppConfig(...)
# instantiation never touches CWD config.yaml.
_yaml_path_ctx: ContextVar[Path | None] = ContextVar("_yaml_path_ctx", default=None)


class _CheckedYamlSettingsSource(YamlConfigSettingsSource):
    """YAML source that converts parse errors to SystemExit."""

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        yaml_file: Path,
        yaml_file_encoding: str = "utf-8",
    ) -> None:
        try:
            super().__init__(
                settings_cls,
                yaml_file=yaml_file,
                yaml_file_encoding=yaml_file_encoding,
            )
        except yaml.YAMLError as exc:
            raise SystemExit(f"Failed to parse {yaml_file}: {exc}") from exc

        if not isinstance(self.yaml_data, dict):
            raise SystemExit(f"Failed to parse {yaml_file}: expected mapping at root")


class AppConfig(BaseSettings):
    """Root deployment configuration backed by ``pydantic-settings``."""

    model_config = SettingsConfigDict(
        extra="forbid",
        env_prefix="COPIXIV_",
        env_nested_delimiter="__",
    )

    database_url: str = "postgresql+psycopg2://postgres@127.0.0.1:5433/copixiv"
    data_dir: str = "./runtime"
    server: ServerConfig = Field(default_factory=ServerConfig)

    @property
    def download_dir(self) -> str:
        """Resolved novel download directory (``<data_dir>/download``)."""
        return str(Path(self.data_dir) / "download")

    @property
    def backup_dir(self) -> str:
        """Resolved database backup directory (``<data_dir>/backups``)."""
        return str(Path(self.data_dir) / "backups")

    @property
    def exports_dir(self) -> str:
        """Resolved batch-export ZIP directory (``<data_dir>/exports``)."""
        return str(Path(self.data_dir) / "exports")

    @property
    def log_dir(self) -> str:
        """Resolved log directory (``<data_dir>/log``)."""
        return str(Path(self.data_dir) / "log")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        del dotenv_settings, file_secret_settings
        yaml_path = _yaml_path_ctx.get()
        if yaml_path is not None and yaml_path.exists():
            return (
                init_settings,
                env_settings,
                _CheckedYamlSettingsSource(
                    settings_cls,
                    yaml_file=yaml_path,
                    yaml_file_encoding="utf-8",
                ),
            )
        return (init_settings, env_settings)


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load deployment configuration from YAML file (if present) merged with ``COPIXIV_`` env vars.

    When an explicit *config_path* is supplied and does not exist, raises :class:`FileNotFoundError`
    instead of silently falling back to environment defaults.
    """
    if config_path is not None:
        path = Path(config_path)
        if not path.is_file():
            raise FileNotFoundError(f"Config file not found: {path}")
    else:
        path = _DEFAULT_CONFIG_PATH
    token = _yaml_path_ctx.set(path)
    try:
        return AppConfig()
    except ValidationError as exc:
        raise SystemExit(
            f"Failed to construct AppConfig: {exc}\nPlease check that all required fields are present."
        ) from exc
    finally:
        _yaml_path_ctx.reset(token)
