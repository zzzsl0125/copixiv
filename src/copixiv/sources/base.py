"""Default base implementation for in-process source plugins."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, ClassVar, Literal

from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from copixiv.core.exceptions import ValidationError
from copixiv.core.sources import (
    ExternalBookOutline,
    ExternalChapter,
    ParsedSourceRef,
    SourceCredentialRecord,
    SourceManifest,
    SourceRuntimeConfig,
    SourceTestResult,
    normalize_proxy_url,
)

_VALID_PROXY_MODES = frozenset({"inherit", "direct", "custom"})


def _format_pydantic_error(exc: PydanticValidationError) -> str:
    first = exc.errors()[0] if exc.errors() else None
    if not first:
        return "配置校验失败"
    msg = str(first.get("msg") or "配置校验失败")
    if msg.startswith("Value error, "):
        return msg.removeprefix("Value error, ")
    loc = ".".join(str(part) for part in first.get("loc", ()))
    return f"{loc}: {msg}" if loc else msg


class BookChapterPluginMixin:
    """Default author-attribution helpers shared by multi-chapter book sources."""

    def resolve_author_attribution(
        self,
        outline: ExternalBookOutline,
        chapter: ExternalChapter | None = None,
    ) -> tuple[str, str]:
        """Resolve ``(author_source_key, author_name)`` for a chapter or outline."""
        if outline.author is None and chapter is not None and chapter.author is not None:
            name = (chapter.author.name or "").strip() or "佚名"
            key = chapter.author.source_key or f"name:{name}"
            return key, name
        if outline.author is not None:
            name = (outline.author.name or "").strip() or "佚名"
            key = outline.author.source_key or f"name:{name}"
            return key, name
        return "name:佚名", "佚名"

    def resolve_book_author(
        self,
        outline: ExternalBookOutline,
        chapters: Sequence[ExternalChapter],
    ) -> tuple[str, str]:
        """Resolve book/series-level ``(author_source_key, author_name)``."""
        del chapters
        return self.resolve_author_attribution(outline, None)

    def merge_sticky_book_author(
        self,
        current: tuple[str, str] | None,
        outline: ExternalBookOutline,
        chapters: Sequence[ExternalChapter],
    ) -> tuple[str, str]:
        """Preserve the authoritative book author across incremental chapter flushes."""
        candidate = self.resolve_book_author(outline, chapters)
        return candidate if current is None else current


class BaseSourcePlugin:
    """Shared base class implementing default :class:`SourcePlugin` behaviour."""

    manifest: ClassVar[SourceManifest]
    config_model: type[BaseModel] | None = None

    def default_config(self) -> dict[str, Any]:
        """Return a fresh dict of default runtime settings from ``config_model``."""
        if self.config_model is not None:
            return self.config_model().model_dump()
        return {}

    def validate_config(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Validate, coerce, and fill defaults for *raw* against ``config_model``."""
        if raw is None:
            data: dict[str, Any] = {}
        elif isinstance(raw, Mapping):
            data = dict(raw)
        else:
            raise ValidationError("配置必须是字典对象")

        if self.config_model is not None:
            try:
                model = self.config_model.model_validate(data)
            except PydanticValidationError as exc:
                raise ValidationError(_format_pydantic_error(exc)) from exc
            return model.model_dump()

        validated: dict[str, Any] = {}
        if self.manifest.allow_proxy_config:
            if "proxy_mode" in data:
                mode = data["proxy_mode"]
                if not isinstance(mode, str) or mode not in _VALID_PROXY_MODES:
                    raise ValidationError("代理模式无效，仅支持 inherit / direct / custom")
                validated["proxy_mode"] = mode
            if "proxy_url" in data:
                raw_url = data["proxy_url"]
                if raw_url is not None and not isinstance(raw_url, str):
                    raise ValidationError("代理地址必须是字符串")
                validated["proxy_url"] = (
                    normalize_proxy_url(raw_url) or "" if isinstance(raw_url, str) else ""
                )
            if validated.get("proxy_mode") == "custom" and not validated.get("proxy_url"):
                raise ValidationError("自定义代理模式下必须填写代理地址")
        return validated

    def parse_ref(
        self,
        raw: str,
        *,
        allow_bare_id: bool = False,
        config: SourceRuntimeConfig | None = None,
    ) -> ParsedSourceRef | None:
        """Parse a user-supplied URL or ID reference; defaults to unsupported."""
        del raw, allow_bare_id, config
        return None

    def build_external_url(
        self,
        kind: Literal["novel", "series", "author"],
        source_key: str,
        config: SourceRuntimeConfig,
    ) -> str | None:
        """Return an external origin URL for an entity; defaults to ``None``."""
        del kind, source_key, config
        return None

    async def on_author_deleted(
        self,
        author_source_key: str,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> None:
        """Optional remote hook invoked when a local author row is deleted."""
        del author_source_key, runtime, credentials
        return None

    async def test_connection(
        self,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> SourceTestResult:
        """Verify source connectivity; defaults to offline-ready success."""
        del runtime, credentials
        return SourceTestResult(ok=True, message="无需网络连接")

    def on_reload(
        self,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> None:
        """Optional synchronous hook invoked when config or credentials change."""
        del runtime, credentials
        return None


__all__ = ["BaseSourcePlugin", "BookChapterPluginMixin"]
