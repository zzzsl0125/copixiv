"""Unit tests: multi-source contracts, registry, HTTP manager, Pixiv and Local plugins."""

from __future__ import annotations

from typing import Any, Literal, cast, get_args

import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError
from tests.factories import make_simple_epub

from copixiv.core.exceptions import ValidationError as DomainValidationError
from copixiv.core.models import SOURCE_ESJ, SOURCE_LOCAL, SOURCE_PIXIV, UNKNOWN_AUTHOR, NovelSource
from copixiv.core.sources import (
    FALLBACK_EDITABLE_FIELDS,
    FOLD_SERIES_SETTING_KEY,
    AuthorFeedSource,
    BookChapterSource,
    EntityLookupSource,
    EsjConfig,
    FallbackSourcePolicy,
    LocalConfig,
    ParsedSourceRef,
    PixivConfig,
    SourceCapability,
    SourceCredentialRecord,
    SourceManifest,
    SourcePlugin,
    SourceRuntimeConfig,
    SourceShelfDef,
    default_fold_series_for,
    make_fallback_manifest,
    resolve_fold_series,
)
from copixiv.features.novels import field_policy
from copixiv.features.sources.schemas import SourceConfigPayload, SourceShelfDefSchema
from copixiv.pixiv.accounts import AccountPool
from copixiv.pixiv.client import PixivClient
from copixiv.pixiv.http import PIXIV_IMAGE_HEADERS
from copixiv.sources import build_default_source_registry
from copixiv.sources.base import BaseSourcePlugin
from copixiv.sources.esj import EsjSourcePlugin
from copixiv.sources.http import SourceHttpManager
from copixiv.sources.local import (
    UNNAMED_TITLE,
    LocalSourcePlugin,
    ParsedUpload,
    UploadUnreadable,
    normalize_text,
    parse_filename,
    parse_upload,
    resolve_metadata,
)
from copixiv.sources.pixiv import PixivSourcePlugin
from copixiv.sources.registry import SourceRegistry
from copixiv.storage.encoding import DECODE_ERROR


class _SimpleBareIdPlugin(BaseSourcePlugin):
    manifest = SourceManifest(
        source="simple",
        display_name="Simple",
        capabilities=frozenset({SourceCapability.FETCH_BY_REF}),
        editable_fields=("title",),
    )

    def parse_ref(
        self,
        raw: str,
        *,
        allow_bare_id: bool = False,
        config: SourceRuntimeConfig | None = None,
    ) -> ParsedSourceRef | None:
        del config
        if raw.isdigit():
            return (
                ParsedSourceRef(source="simple", kind="book", series_key=raw, normalized_ref=f"simple:{raw}")
                if allow_bare_id
                else None
            )
        if raw.startswith("simple:") and (key := raw.removeprefix("simple:")):
            return ParsedSourceRef(
                source="simple", kind="book", series_key=key, normalized_ref=f"simple:{key}"
            )
        return None

    def build_external_url(
        self, kind: Literal["novel", "series", "author"], source_key: str, config: SourceRuntimeConfig
    ) -> str | None:
        return f"https://simple.example/{kind}/{source_key}"


def _cred(
    cid: int, name: str, tok: str | None = "tok", *, valid=True, sort_index=0, premium=False, is_follow=False
):
    return SourceCredentialRecord(
        id=cid,
        source=SOURCE_PIXIV,
        name=name,
        kind="refresh_token",
        secret={} if tok is None else {"refresh_token": tok},
        valid=valid,
        sort_index=sort_index,
        meta={"premium": premium, "is_follow": is_follow},
    )


def test_manifest_defaults_immutability_and_fallback_policy():
    m = SourceManifest(
        source="demo", display_name="Demo", capabilities=frozenset({SourceCapability.FETCH_BY_REF})
    )
    assert m.has_capability(SourceCapability.FETCH_BY_REF)
    assert not m.has_capability(SourceCapability.AUTH_POOL)
    with pytest.raises(PydanticValidationError):
        m.display_name = "Mutated"

    d = EsjConfig().model_dump()
    d["chapter_passwords"]["123"] = "pw"
    assert EsjConfig().chapter_passwords == {}
    assert not PixivConfig().fold_series
    assert LocalConfig().parse_filename_metadata

    fb = make_fallback_manifest("removed_src")
    assert (fb.badge_label, fb.capabilities, fb.editable_fields, fb.shelf, fb.allow_proxy_config) == (
        "REMOVED_SRC",
        frozenset(),
        FALLBACK_EDITABLE_FIELDS,
        None,
        False,
    )
    assert FallbackSourcePolicy.manifest_for("removed_src") == fb
    assert not FallbackSourcePolicy.can_sync
    assert FallbackSourcePolicy.external_url("novel", "1") is None


@pytest.mark.parametrize(
    ("raw_mode", "raw_url", "exp_mode", "exp_url"),
    [
        ("inherit", None, "inherit", None),
        ("direct", "127.0.0.1:7890", "direct", "http://127.0.0.1:7890"),
        ("custom", "  127.0.0.1:20172  ", "custom", "http://127.0.0.1:20172"),
        ("custom", " socks5://127.0.0.1:1080 ", "custom", "socks5://127.0.0.1:1080"),
        ("custom", "   ", "custom", None),
        ("socks5", 1234, "inherit", None),
        (None, "", "inherit", None),
    ],
)
def test_source_runtime_config_from_values(raw_mode: Any, raw_url: Any, exp_mode: str, exp_url: str | None):
    raw = {"proxy_mode": raw_mode, "proxy_url": raw_url, "extra": 42}
    cfg = SourceRuntimeConfig.from_values("pixiv", False, raw)
    assert (cfg.enabled, cfg.proxy_mode, cfg.proxy_url, cfg.values["extra"]) == (False, exp_mode, exp_url, 42)
    raw["extra"] = 99
    assert cfg.values["extra"] == 42
    with pytest.raises(PydanticValidationError):
        cfg.proxy_mode = "direct"


def test_source_registry_lookups_and_parse_ref_routing():
    class _BrokenPlugin(BaseSourcePlugin):
        manifest = SourceManifest(source="", display_name="Broken")

    bad = _BrokenPlugin()
    with pytest.raises(ValueError, match="must not be empty"):
        SourceRegistry().register(bad)

    pixiv, local, simple = PixivSourcePlugin(), LocalSourcePlugin(), _SimpleBareIdPlugin()
    reg = SourceRegistry([local, pixiv])
    reg.register(simple)
    assert reg.sources() == [SOURCE_LOCAL, SOURCE_PIXIV, "simple"]
    assert reg.get("missing") is None
    assert reg.get_manifest_or_fallback("removed") == make_fallback_manifest("removed")
    assert reg.editable_fields("removed") == FALLBACK_EDITABLE_FIELDS
    assert reg.has_capability(SOURCE_PIXIV, SourceCapability.SYNC_NOVEL)
    assert not reg.has_capability(SOURCE_LOCAL, SourceCapability.SYNC_NOVEL)
    assert (
        reg.build_external_url(SOURCE_PIXIV, "novel", "123", SourceRuntimeConfig(source=SOURCE_PIXIV))
        == "https://www.pixiv.net/novel/show.php?id=123"
    )
    assert reg.build_external_url("removed", "novel", "1", SourceRuntimeConfig(source="removed")) is None

    assert reg.parse_ref("   ") is None
    assert reg.parse_ref("12345") is None
    assert reg.parse_ref("12345", preferred_source=SOURCE_LOCAL) is None
    assert reg.parse_ref("12345", preferred_source=SOURCE_PIXIV) == ParsedSourceRef(
        source=SOURCE_PIXIV,
        kind="chapter",
        series_key="",
        chapter_key="12345",
        normalized_ref="https://www.pixiv.net/novel/show.php?id=12345",
    )
    assert reg.parse_ref("12345", preferred_source="simple") == ParsedSourceRef(
        source="simple", kind="book", series_key="12345", normalized_ref="simple:12345"
    )
    assert reg.parse_ref(
        "https://www.pixiv.net/novel/show.php?id=42", preferred_source=SOURCE_LOCAL
    ) == ParsedSourceRef(
        source=SOURCE_PIXIV,
        kind="chapter",
        series_key="",
        chapter_key="42",
        normalized_ref="https://www.pixiv.net/novel/show.php?id=42",
    )


@pytest.mark.asyncio
async def test_source_http_manager_proxy_reuse_strip_cookies_and_retirement():
    hm = SourceHttpManager(global_proxy_url=" 127.0.0.1:7890 ", timeout=30.0)
    try:
        assert hm.resolve_proxy("inherit", "http://ignored:1") == "http://127.0.0.1:7890"
        assert hm.resolve_proxy("direct", "http://ignored:1") is None
        assert hm.resolve_proxy("custom", "socks5://127.0.0.1:1080") == "socks5://127.0.0.1:1080"
        assert SourceHttpManager(global_proxy_url="  ").resolve_proxy("inherit", None) is None

        c1 = hm.configure_source(
            "pixiv",
            proxy_mode="inherit",
            strip_cookies=True,
            image_headers={"Referer": "https://a/", "UA": "x"},
            timeout=20.0,
        )
        assert (
            hm.configure_source(
                "pixiv",
                proxy_mode="inherit",
                strip_cookies=True,
                image_headers={"UA": "x", "Referer": "https://a/"},
                timeout=20.0,
            )
            is c1
        )
        assert hm._retired == []
        assert hm.get_image_downloader("pixiv")._http_client is not c1

        c2 = hm.configure_source(
            "pixiv",
            proxy_mode="direct",
            strip_cookies=True,
            image_headers={"Referer": "https://a/", "UA": "x"},
            timeout=20.0,
        )
        c3 = hm.configure_source(
            "pixiv",
            proxy_mode="custom",
            proxy_url="127.0.0.1:8080",
            strip_cookies=False,
            image_headers={"Referer": "https://b/"},
            timeout=45.0,
        )
        assert c2 is not c1
        assert c3 is not c2
        assert len(hm._retired) == 4

        seen: list[dict[str, str]] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            seen.append(dict(req.headers))
            return httpx.Response(200, headers=[("Set-Cookie", "sid=abc; Path=/")], text="ok")

        st = hm.configure_source("stripped", proxy_mode="direct", strip_cookies=True)
        await st._transport.aclose()
        st._transport = httpx.MockTransport(_handler)
        st.cookies.set("jar", "v")
        r1 = await st.get("https://example.test/api", headers={"Cookie": "x=1", "X-Keep": "y"})
        assert "cookie" not in seen[0]
        assert seen[0]["x-keep"] == "y"
        assert dict(st.cookies) == {}
        assert dict(r1.cookies) == {}

        nm = hm.configure_source("normal", proxy_mode="direct", strip_cookies=False)
        await nm._transport.aclose()
        nm._transport = httpx.MockTransport(_handler)
        nm.cookies.set("jar", "v")
        await nm.get("https://example.test/api")
        assert seen[1]["cookie"] == "jar=v"
        assert dict(nm.cookies) == {"jar": "v", "sid": "abc"}

        await hm.aclose_retired()
        assert c1.is_closed
        assert not c3.is_closed
        assert not nm.is_closed
        assert hm._retired == []
        await hm.aclose()
        assert c3.is_closed
        assert nm.is_closed
        assert hm._entries == {}
    finally:
        await hm.aclose()


@pytest.mark.parametrize(
    ("raw", "allow_bare", "expected"),
    [
        (
            "https://www.pixiv.net/novel/show.php?id=12345",
            False,
            ("chapter", "", "12345", "https://www.pixiv.net/novel/show.php?id=12345"),
        ),
        (
            "http://pixiv.net/novel/show.php?id=99&lang=ja",
            False,
            ("chapter", "", "99", "https://www.pixiv.net/novel/show.php?id=99"),
        ),
        ("  PIXIV:42  ", False, ("chapter", "", "42", "https://www.pixiv.net/novel/show.php?id=42")),
        (
            "https://www.pixiv.net/en/novel/series/678",
            False,
            ("book", "678", None, "https://www.pixiv.net/novel/series/678"),
        ),
        ("  PIXIV:SERIES:321  ", False, ("book", "321", None, "https://www.pixiv.net/novel/series/321")),
        ("12345", False, None),
        ("12345", True, ("chapter", "", "12345", "https://www.pixiv.net/novel/show.php?id=12345")),
        ("0", True, None),
        ("pixiv:series:0", True, None),
        ("https://www.pixiv.net/artworks/12345", False, None),
        ("https://evil-pixiv.net/novel/show.php?id=12345", False, None),
        ("ftp://www.pixiv.net/novel/show.php?id=12345", False, None),
    ],
)
def test_pixiv_parse_ref_and_external_url(raw: str, allow_bare: bool, expected: Any):
    p = PixivSourcePlugin()
    parsed = p.parse_ref(raw, allow_bare_id=allow_bare)
    if expected is None:
        assert parsed is None
    else:
        k, sk, ck, url = expected
        assert parsed == ParsedSourceRef(
            source=SOURCE_PIXIV, kind=k, series_key=sk, chapter_key=ck, normalized_ref=url
        )

    cfg = SourceRuntimeConfig(source=SOURCE_PIXIV)
    assert p.build_external_url("novel", "12", cfg) == "https://www.pixiv.net/novel/show.php?id=12"
    assert p.build_external_url("series", "34", cfg) == "https://www.pixiv.net/novel/series/34"
    assert p.build_external_url("author", "56", cfg) == "https://www.pixiv.net/users/56"
    assert p.build_external_url(cast(Any, "unknown"), "1", cfg) is None


@pytest.mark.asyncio
async def test_pixiv_on_reload_updates_pool_and_client():
    hm = SourceHttpManager(global_proxy_url="127.0.0.1:7890")
    try:
        c0 = hm.get_client(SOURCE_PIXIV)
        pool = AccountPool(http_client=c0, min_interval=2.0, cooling_duration=120.0)
        cli = PixivClient(account_pool=pool, max_concurrency=5)
        plugin = PixivSourcePlugin(http_manager=hm, account_pool=pool, client=cli)

        rt = SourceRuntimeConfig.from_values(
            SOURCE_PIXIV,
            True,
            {
                "proxy_mode": "custom",
                "proxy_url": "127.0.0.1:1080",
                "min_interval": 3.5,
                "cooling_duration": 300.0,
                "max_concurrency": 8,
            },
        )
        plugin.on_reload(
            rt,
            [
                _cred(2, "second", "tok_2", sort_index=20, premium=True),
                _cred(1, "first", "tok_1", sort_index=10, is_follow=True),
                _cred(3, "dis", "tok_d", valid=False),
                _cred(4, "blank", "  "),
                _cred(5, "none", None),
            ],
        )
        c1 = hm.get_client(SOURCE_PIXIV)
        assert c1 is not c0
        assert hm._entries[SOURCE_PIXIV].spec.proxy == "http://127.0.0.1:1080"
        assert hm.get_image_downloader(SOURCE_PIXIV)._default_headers == PIXIV_IMAGE_HEADERS
        assert [a.username for a in pool.accounts] == ["first", "second"]
        assert cli.max_concurrency == 8
        first_acc = pool.accounts[0]

        rt2 = SourceRuntimeConfig.from_values(
            SOURCE_PIXIV,
            True,
            {"proxy_mode": "direct", "min_interval": 1.0, "cooling_duration": 45.0, "max_concurrency": 0},
        )
        plugin.on_reload(
            rt2, [_cred(1, "first_renamed", "tok_1", sort_index=1, premium=True, is_follow=False)]
        )
        assert pool.accounts == [first_acc]
        assert first_acc.username == "first_renamed"
        assert first_acc.token_info.premium
        assert cli.max_concurrency == 1
    finally:
        await hm.aclose()


def test_local_source_plugin_and_fold_series_defaults():
    p_txt = parse_upload("story.txt", "  第一行\r\n第二行  ".encode())
    assert p_txt == ParsedUpload(body="  第一行\r\n第二行  ", title=None, author_name=None, original=None)
    assert normalize_text(p_txt.body) == "第一行\n第二行"
    with pytest.raises(UploadUnreadable, match=DECODE_ERROR):
        parse_upload("bad.txt", b"\x80\x81\xff\xfe\x00\x01")
    epub_bytes = make_simple_epub("嵌入书名", "嵌入作者", "第一章 正文")
    p_epub = parse_upload("book.epub", epub_bytes)
    assert (p_epub.title, p_epub.author_name, p_epub.original) == (
        "嵌入书名",
        "嵌入作者",
        epub_bytes,
    )
    assert "第一章 正文" in p_epub.body
    with pytest.raises(UploadUnreadable):
        parse_upload("corrupt.epub", b"nope")

    assert parse_filename("【猫耳】星辰大海 (完结).txt") == ("星辰大海", "猫耳")
    assert parse_filename("[Author] Tale [txt].TXT") == ("Tale", "Author")
    assert parse_filename(
        "【猫耳】星辰大海 (完结).txt", parse_filename_metadata=False, default_unknown_author="路人"
    ) == ("【猫耳】星辰大海 (完结)", "路人")
    assert parse_filename(".txt", default_unknown_author="  ") == (UNNAMED_TITLE, UNKNOWN_AUTHOR)
    assert resolve_metadata(
        "纯标题.epub",
        ParsedUpload(body="x", title="T", author_name="  "),
        parse_filename_metadata=False,
        default_unknown_author="A",
    ) == ("T", "A")

    local = LocalSourcePlugin()
    assert local.validate_config(
        {"parse_filename_metadata": "false", "default_unknown_author": " 氏 ", "fold_series": "true"}
    ) == {
        "parse_filename_metadata": False,
        "default_unknown_author": "氏",
        "fold_series": True,
    }
    assert local.validate_config({"default_unknown_author": None})["default_unknown_author"] == UNKNOWN_AUTHOR
    with pytest.raises(DomainValidationError):
        local.validate_config({"parse_filename_metadata": "bad"})

    assert (
        default_fold_series_for(SOURCE_ESJ),
        default_fold_series_for(SOURCE_PIXIV),
        default_fold_series_for(SOURCE_LOCAL),
    ) == (True, False, False)
    assert resolve_fold_series(SOURCE_ESJ, None)
    assert not resolve_fold_series(SOURCE_PIXIV, None)
    assert resolve_fold_series("custom", {FOLD_SERIES_SETTING_KEY: "bad"}, default=True)
    assert (
        PixivSourcePlugin().validate_config({FOLD_SERIES_SETTING_KEY: "true"})[FOLD_SERIES_SETTING_KEY]
        is True
    )


def test_source_exhaustiveness_classvar_manifest_and_capability_protocols():
    reg = build_default_source_registry()
    registered = set(reg.sources())
    expected_sources = {s.value for s in NovelSource}
    assert registered == expected_sources
    assert set(field_policy.EDITABLE_FIELDS) == expected_sources

    payload_models = {arg for arg in get_args(SourceConfigPayload) if isinstance(arg, type)}
    zombie_fields = {"section_id", "min_like", "min_text", "order_by", "order_direction"}
    assert not (zombie_fields & set(SourceShelfDef.model_fields))
    assert not (zombie_fields & set(SourceShelfDefSchema.model_fields))

    for plugin in reg.all_plugins():
        cls = type(plugin)
        assert isinstance(plugin, SourcePlugin)
        assert isinstance(cls.__dict__.get("manifest"), SourceManifest), (
            f"{cls.__name__}.manifest must be a ClassVar"
        )
        assert field_policy.EDITABLE_FIELDS[cls.manifest.source] == cls.manifest.editable_fields
        assert getattr(cls, "config_model", None) in payload_models
        if cls.manifest.shelf is not None:
            assert not (zombie_fields & set(cls.manifest.shelf.model_dump()))

    pixiv = PixivSourcePlugin()
    local = LocalSourcePlugin()
    esj = EsjSourcePlugin()

    assert isinstance(esj, BookChapterSource)
    assert not isinstance(pixiv, BookChapterSource)
    assert not isinstance(local, BookChapterSource)

    assert isinstance(pixiv, EntityLookupSource)
    assert not isinstance(esj, EntityLookupSource)
    assert not isinstance(local, EntityLookupSource)

    assert isinstance(pixiv, AuthorFeedSource)
    assert isinstance(esj, AuthorFeedSource)
    assert not isinstance(local, AuthorFeedSource)

    assert not hasattr(BaseSourcePlugin, "fetch_book_outline")
    assert not hasattr(BaseSourcePlugin, "fetch_chapter")
    assert not hasattr(BaseSourcePlugin, "fetch_novel_for_sync")
    assert not hasattr(BaseSourcePlugin, "fetch_author_feed")
    assert not hasattr(BaseSourcePlugin, "resolve_author_attribution")


@pytest.mark.asyncio
async def test_build_default_source_registry_wire_pixiv_client():
    with pytest.raises(ValueError, match="http_manager"):
        build_default_source_registry(wire_pixiv_client=True)

    hm = SourceHttpManager()
    try:
        reg = build_default_source_registry(http_manager=hm, wire_pixiv_client=True)
        pixiv = reg.get(SOURCE_PIXIV)
        assert isinstance(pixiv, PixivSourcePlugin)
        assert pixiv.has_client
        assert pixiv.account_pool is not None
    finally:
        await hm.aclose()
