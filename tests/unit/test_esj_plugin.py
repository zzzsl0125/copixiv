"""Unit tests: ESJZone parser, HTTP client, password unlock, WAF guard, and plugin."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import httpx
import pytest
import respx
from tests.factories import ESJ_LOCKED_HTML

from copixiv.core.exceptions import ValidationError as DomainValidationError
from copixiv.core.models import SOURCE_ESJ
from copixiv.core.sources import (
    ExternalAuthor,
    ParsedSourceRef,
    SourceCapability,
    SourceCredentialRecord,
    SourcePlugin,
    SourceRuntimeConfig,
)
from copixiv.sources.esj import (
    DEFAULT_ESJ_BASE_URL,
    EsjChallengeError,
    EsjClient,
    EsjNotFoundError,
    EsjPasswordRequiredError,
    EsjRequestError,
    EsjSourcePlugin,
    build_esj_author_key,
    extract_jinjing_token,
    is_challenge_html,
    is_original_genre,
    parse_book_outline,
    parse_chapter,
    parse_esj_count,
    parse_esj_datetime,
    parse_esj_ref,
    resolve_chapter_password,
)
from copixiv.sources.esj.parser import parse_book_list
from copixiv.sources.http import SourceHttpManager
from copixiv.sources.registry import SourceRegistry

_UTC8 = timezone(timedelta(hours=8))
_ESJ = "https://www.esjzone.cc"


def _rt(base_url: str = DEFAULT_ESJ_BASE_URL, **kw: Any) -> SourceRuntimeConfig:
    return SourceRuntimeConfig.from_values(
        SOURCE_ESJ, True, {"base_url": base_url, "request_interval_sec": 0.0, **kw}
    )


def _cookie_cred(cookie: str = "ws_key=abc; PHPSESSID=xyz", cred_id: int = 1) -> SourceCredentialRecord:
    return SourceCredentialRecord(
        id=cred_id, source=SOURCE_ESJ, name="c", kind="cookie", secret={"cookie": cookie}
    )


def _pw_cred(cred_id: int = 2) -> SourceCredentialRecord:
    return SourceCredentialRecord(
        id=cred_id,
        source=SOURCE_ESJ,
        name="p",
        kind="password",
        secret={"username": "reader@example.com", "password": "secret123"},
    )


def _ref(kind: str, series_key: str, normalized_ref: str, chapter_key: str | None = None) -> ParsedSourceRef:
    return ParsedSourceRef(
        source=SOURCE_ESJ,
        kind=kind,
        series_key=series_key,
        chapter_key=chapter_key,
        normalized_ref=normalized_ref,
    )


def test_esj_manifest_config_and_external_url():
    plugin = EsjSourcePlugin()
    assert isinstance(plugin, SourcePlugin)
    m = plugin.manifest
    assert (m.source, m.display_name, m.badge_label, m.enabled_by_default) == (
        SOURCE_ESJ,
        "ESJZone",
        "ESJ",
        False,
    )
    assert m.editable_fields == ("series_index", "tags", "create_time")
    assert m.capabilities == frozenset(
        {
            SourceCapability.FETCH_BY_REF,
            SourceCapability.SYNC_NOVEL,
            SourceCapability.AUTHOR_FEED,
            SourceCapability.RETRY_FAILURE,
            SourceCapability.AUTH_POOL,
            SourceCapability.TEST_CONNECTION,
        }
    )
    assert m.shelf is not None
    assert m.shelf.intake_action == "ref_fetch"
    assert [c.kind for c in m.credential_kinds] == ["cookie", "password"]

    assert plugin.validate_config({}) == {
        "base_url": _ESJ,
        "proxy_mode": "direct",
        "proxy_url": "",
        "request_interval_sec": 1.0,
        "chapter_passwords": {},
        "download_images": True,
        "task_timeout_sec": 7200,
        "fold_series": True,
    }
    custom = plugin.validate_config(
        {
            "base_url": "www.esjzone.one/",
            "proxy_mode": "custom",
            "proxy_url": "127.0.0.1:7890",
            "request_interval_sec": "2.5",
            "chapter_passwords": {" 10/20 ": "pw", "*": "fb"},
            "download_images": "false",
            "fold_series": "false",
        }
    )
    assert custom["base_url"] == "https://www.esjzone.one"
    assert custom["proxy_url"] == "http://127.0.0.1:7890"
    assert custom["chapter_passwords"] == {"10/20": "pw", "*": "fb"}
    assert custom["download_images"] is False
    assert custom["fold_series"] is False
    assert plugin.validate_config({"base_url": "   "})["base_url"] == _ESJ

    for bad in (
        {"base_url": "ftp://www.esjzone.cc"},
        {"proxy_mode": "custom", "proxy_url": ""},
        {"chapter_passwords": {"": "pw"}},
    ):
        with pytest.raises(DomainValidationError):
            plugin.validate_config(bad)

    cfg = _rt(base_url="https://www.esjzone.me/")
    assert plugin.build_external_url("series", "123", cfg) == "https://www.esjzone.me/detail/123.html"
    assert plugin.build_external_url("novel", "123/456", cfg) == "https://www.esjzone.me/forum/123/456.html"
    assert plugin.build_external_url("author", "uid:42", cfg) == "https://www.esjzone.me/my/profile?uid=42"
    assert plugin.build_external_url("author", "name:山田", cfg) is None
    assert plugin.build_external_url("novel", "bad_key", cfg) is None
    assert plugin.build_external_url(cast(Any, "other"), "123", cfg) is None


@pytest.mark.parametrize(
    ("raw", "allow_bare", "expected"),
    [
        (
            f"{_ESJ}/detail/1660702902.html",
            False,
            _ref("book", "1660702902", f"{_ESJ}/detail/1660702902.html"),
        ),
        ("http://esjzone.one/detail/123.html?ref=1", False, _ref("book", "123", f"{_ESJ}/detail/123.html")),
        (
            "https://m.esjzone.me/forum/123/456.html#post",
            False,
            _ref("chapter", "123", f"{_ESJ}/forum/123/456.html", "456"),
        ),
        (
            "https://esjzone.cc/forum/123/456.html/",
            False,
            _ref("chapter", "123", f"{_ESJ}/forum/123/456.html", "456"),
        ),
        ("esj:789", False, _ref("book", "789", f"{_ESJ}/detail/789.html")),
        ("  ESJ:789/1011  ", False, _ref("chapter", "789", f"{_ESJ}/forum/789/1011.html", "1011")),
        ("789", False, None),
        ("789/1011", False, None),
        ("789", True, _ref("book", "789", f"{_ESJ}/detail/789.html")),
        ("789/1011", True, _ref("chapter", "789", f"{_ESJ}/forum/789/1011.html", "1011")),
        ("0", True, None),
        ("esj:0", True, None),
        ("esj:123/0", True, None),
        (f"{_ESJ}/detail/0.html", False, None),
        ("https://evil-esjzone.cc/detail/123.html", False, None),
        ("https://www.esjzone.cc.evil.com/detail/123.html", False, None),
        ("ftp://www.esjzone.cc/detail/123.html", False, None),
        (f"{_ESJ}/tags/fantasy.html", False, None),
        ("   ", True, None),
    ],
)
def test_esj_parse_ref_and_registry_routing(raw: str, allow_bare: bool, expected: ParsedSourceRef | None):
    plugin = EsjSourcePlugin()
    assert parse_esj_ref(raw, allow_bare_id=allow_bare) == expected
    assert plugin.parse_ref(raw, allow_bare_id=allow_bare) == expected


def test_esj_registry_parse_ref_preferred_source():
    reg = SourceRegistry([EsjSourcePlugin()])
    assert reg.parse_ref("12345") is None
    assert reg.parse_ref("12345/678") is None
    assert reg.parse_ref("12345", preferred_source=SOURCE_ESJ) == _ref(
        "book", "12345", f"{_ESJ}/detail/12345.html"
    )
    assert reg.parse_ref("12345/678", preferred_source=SOURCE_ESJ) == _ref(
        "chapter", "12345", f"{_ESJ}/forum/12345/678.html", "678"
    )


def test_author_key_count_datetime_helpers():
    assert is_original_genre("原創")
    assert is_original_genre("原创")
    assert not is_original_genre("日輕")
    assert not is_original_genre("原創(譯)")
    assert not is_original_genre("")
    assert build_esj_author_key("原創作者", uid="88", genre="原創") == "uid:88"
    assert build_esj_author_key("原創作者", uid=None, genre="原創") == "name:原創作者"
    assert build_esj_author_key("山田太郎", uid="88", genre="日輕") == "name:山田太郎"
    assert build_esj_author_key("", uid=None, genre="韓輕") == "name:佚名"
    assert build_esj_author_key(None, uid="99", is_original=True) == "uid:99"
    assert (
        parse_esj_count("12,345"),
        parse_esj_count("1.5K"),
        parse_esj_count("2.35w"),
        parse_esj_count("1.2萬"),
        parse_esj_count("--"),
    ) == (12345, 1500, 23500, 12000, 0)
    assert parse_esj_datetime("發佈於 2026-05-01 18:30:45") == datetime(2026, 5, 1, 18, 30, 45, tzinfo=_UTC8)
    assert parse_esj_datetime("2026/5/9") == datetime(2026, 5, 9, tzinfo=_UTC8)
    assert parse_esj_datetime("invalid-date") is None


def test_parse_book_outline_and_chapter_and_challenge_markers():
    outline_html = (
        '<div class="product-gallery"><img src="data:image/gif;base64,R0" data-src="/uploads/covers/book_100.jpg"></div>'
        '<div class="book-detail"><h2>  異世界轉生冒險譚 &amp; 記錄  </h2>'
        '<ul class="list-unstyled"><li>類型：日輕</li><li>作者: <a href="/tags/author/">山田太郎</a></li></ul>'
        '<span id="vtimes">12.5k</span><span id="favorite">1,234</span></div>'
        '<section class="widget widget-tags"><a href="/t/1">奇幻</a><a href="/t/2">異世界</a><a href="/t/3">冒險</a></section>'
        '<section class="widget widget-tags"><a href="/t/1">奇幻</a><a href="/t/4">R18</a></section>'
        '<div id="chapterList"><details open><summary>第一卷</summary>'
        f'<a href="{_ESJ}/forum/100/1001.html"><p>序章 啟程</p></a>'
        '<a href="/forum/100/1002.html">第一章 遇見</a></details>'
        '<a href="https://ncode.syosetu.com/n9999aa/" target="_blank">日文生肉</a>'
        '<a href="https://www.esjzone.one/forum/100/1003.html">第二章 番外</a>'
        f'<a href="{_ESJ}/forum/999/8888.html">其他書本外鏈</a><a href="#">無效錨點</a></div>'
    )
    outline = parse_book_outline(outline_html, "100", _ESJ)
    assert outline.series.title == "異世界轉生冒險譚 & 記錄"
    assert outline.series.cover_url == f"{_ESJ}/uploads/covers/book_100.jpg"
    assert outline.author == ExternalAuthor(source_key="name:山田太郎", name="山田太郎")
    assert (outline.view, outline.like, outline.tags) == (12500, 1234, ("奇幻", "異世界", "冒險", "R18"))
    assert [(c.source_key, c.series_index, c.is_external_link) for c in outline.chapter_entries] == [
        ("100/1001", 1, False),
        ("100/1002", 2, False),
        (outline.chapter_entries[2].source_key, 3, True),
        ("100/1003", 4, False),
        (outline.chapter_entries[4].source_key, 5, True),
    ]

    empty_orig = parse_book_outline(
        '<div class="book-detail"><h2>無名原創</h2><ul><li>類型: 原創</li><li>作者: </li></ul></div>',
        "200",
        _ESJ,
    )
    assert empty_orig.author == ExternalAuthor(source_key="name:佚名", name="佚名")
    assert empty_orig.extra["is_original"] is True

    ch_html = (
        "<nav><h2>導覽列</h2></nav><h2>第一章 繁體測試 &amp; 冒險</h2>"
        '<div class="single-post-meta"><a href="/my/profile?uid=54321">譯者小張</a>'
        "<div>發佈時間：2026-08-15 21:05:30</div></div>"
        '<div class="forum-content"><script>alert("ignore")</script>'
        "<p>　　繁體「引號」&lt;符號&gt;。</p><p>第二段A<br>第二段B</p><div>第三段&nbsp;續</div>"
        '<p><img src="/assets/img/p1.jpg" /></p>'
        '<p><img src="data:image/png;base64,AA" data-src="https://img.example.com/p2.png" /></p>'
        '<p><img src="data:image/gif;base64,ONLY" /><img src="blob:https://www.esjzone.one/abc" /></p>'
        '<p><img data-src="blob:https://www.esjzone.one/tmp" src="/assets/img/p4.png" /></p>'
        '<p><img data-original="/assets/img/p3.webp" /></p></div>'
    )
    ch = parse_chapter(ch_html, "100", "1001", f"{_ESJ}/forum/100/1001.html", _ESJ)
    assert (ch.title, ch.poster_uid, ch.poster_name, ch.requires_password) == (
        "第一章 繁體測試 & 冒險",
        "54321",
        "譯者小張",
        False,
    )
    assert ch.create_time == datetime(2026, 8, 15, 21, 5, 30, tzinfo=_UTC8)
    assert ch.images == {
        "1": f"{_ESJ}/assets/img/p1.jpg",
        "2": "https://img.example.com/p2.png",
        "3": f"{_ESJ}/assets/img/p4.png",
        "4": f"{_ESJ}/assets/img/p3.webp",
    }
    assert "alert" not in ch.content
    assert "[uploadedimage:4]" in ch.content
    assert "第二段A\n第二段B" in ch.content

    assert (
        parse_chapter(ESJ_LOCKED_HTML, "100", "1001", f"{_ESJ}/forum/100/1001.html", _ESJ).requires_password
        is True
    )
    assert extract_jinjing_token("ok <JinJing>tok-abc-123</JinJing> end") == "tok-abc-123"
    assert extract_jinjing_token("<JinJing>  </JinJing>") is None

    for bad_html in (
        '<div class="cf-turnstile" data-sitekey="x"></div>',
        "<title>Just a moment...</title>",
        "<title>Attention Required! | Cloudflare</title>",
        '<script src="/cdn-cgi/challenge-platform/h/b/orchestrate"></script>',
        '<input type="hidden" name="__cf_chl_tk" value="x">',
    ):
        assert is_challenge_html(bad_html) is True
    for ok_html in (
        '<div class="forum-content"><p>He said "Just a moment" quietly.</p></div>',
        '<div class="book-detail"><h2>Book</h2></div><div id="chapterList"></div><p>?__cf_chl_rt_tk=abc</p>',
        '<div class="forum-content"><p>cf-turnstile and ?__cf_chl_opt=1 mentioned</p></div>',
    ):
        assert is_challenge_html(ok_html) is False


@pytest.mark.asyncio
async def test_esj_password_unlock_flow_and_loop_guard():
    hm = SourceHttpManager()
    try:
        plugin = EsjSourcePlugin(http_manager=hm, default_request_interval=0.0)
        unlocked = (
            '<h2>第二章 已解鎖</h2><div class="single-post-meta"><a href="/my/profile?uid=77">原創者</a>'
            '<span>2026-09-01 10:00:00</span></div><div class="forum-content"><p>解鎖後正文內容</p></div>'
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/forum/10/20.html").mock(return_value=httpx.Response(200, text=ESJ_LOCKED_HTML))
            with pytest.raises(EsjPasswordRequiredError):
                await plugin.fetch_chapter("10", "20", _rt(), ())

        rt_pw = _rt(chapter_passwords={"10/20": "exact_pw", "10": "book_pw", "*": "wild"})
        with respx.mock(assert_all_called=True) as mock:
            gr = mock.get(f"{_ESJ}/forum/10/20.html").mock(
                side_effect=[httpx.Response(200, text=ESJ_LOCKED_HTML), httpx.Response(200, text=unlocked)]
            )
            tr = mock.post(f"{_ESJ}/forum/20/10.html").mock(
                return_value=httpx.Response(200, text="<JinJing>jin-999</JinJing>")
            )
            pr = mock.post(f"{_ESJ}/inc/forum_pw.php").mock(
                return_value=httpx.Response(200, text="ok", headers={"Set-Cookie": "esj_pw=unlocked; Path=/"})
            )
            ch = await plugin.fetch_chapter("10", "20", rt_pw, ())
            assert (gr.call_count, tr.call_count, pr.call_count) == (2, 1, 1)
            assert pr.calls[0].request.headers["authorization"] == "jin-999"
            assert b"pw=exact_pw" in pr.calls[0].request.content
            assert "esj_pw=unlocked" in gr.calls[1].request.headers.get("cookie", "")
            assert ch.content == "解鎖後正文內容"
            assert ch.author == ExternalAuthor(source_key="uid:77", name="原創者")

        with respx.mock(assert_all_called=True) as mock:
            gr = mock.get(f"{_ESJ}/forum/10/21.html").mock(
                side_effect=[
                    httpx.Response(200, text=ESJ_LOCKED_HTML),
                    httpx.Response(200, text=ESJ_LOCKED_HTML),
                ]
            )
            mock.post(f"{_ESJ}/forum/21/10.html").mock(
                return_value=httpx.Response(200, text="<JinJing>t</JinJing>")
            )
            mock.post(f"{_ESJ}/inc/forum_pw.php").mock(return_value=httpx.Response(200, text="wrong"))
            with pytest.raises(EsjPasswordRequiredError, match="仍处于锁定状态"):
                await plugin.fetch_chapter("10", "21", _rt(), (), password="wrong_pw")
            assert gr.call_count == 2

        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/forum/10/22.html").mock(return_value=httpx.Response(200, text=ESJ_LOCKED_HTML))
            mock.post(f"{_ESJ}/forum/22/10.html").mock(return_value=httpx.Response(200, text="no token"))
            with pytest.raises(EsjPasswordRequiredError, match="JinJing"):
                await plugin.fetch_chapter("10", "22", _rt(), (), password="pw")
    finally:
        await hm.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "headers", "body", "exc"),
    [
        (403, {}, "<html>Forbidden</html>", EsjChallengeError),
        (503, {}, "<html>Unavailable</html>", EsjChallengeError),
        (200, {}, '<div class="cf-turnstile"></div>', EsjChallengeError),
        (200, {}, "<title>Just a moment...</title>", EsjChallengeError),
        (200, {}, "<script src='/cdn-cgi/challenge-platform/x'></script>", EsjChallengeError),
        (
            200,
            {"cf-mitigated": "challenge"},
            '<div class="book-detail"><h2>Book</h2></div><div id="chapterList"></div>',
            EsjChallengeError,
        ),
        (404, {}, "Not Found", EsjNotFoundError),
    ],
)
async def test_esj_waf_challenge_and_404_abort_immediately(
    status_code: int, headers: dict[str, str], body: str, exc: type[Exception]
):
    hm = SourceHttpManager()
    try:
        plugin = EsjSourcePlugin(http_manager=hm, default_request_interval=0.0)
        with respx.mock(assert_all_called=True) as mock:
            route = mock.get(f"{_ESJ}/detail/300.html").mock(
                return_value=httpx.Response(status_code, headers=headers, text=body)
            )
            with pytest.raises(exc):
                await plugin.fetch_book_outline("300", _rt(), ())
            assert route.call_count == 1
    finally:
        await hm.aclose()


@pytest.mark.asyncio
async def test_esj_test_connection_variants():
    hm = SourceHttpManager()
    try:
        plugin = EsjSourcePlugin(http_manager=hm, default_request_interval=0.0)
        rt, ck, pw = _rt(), _cookie_cred(), _pw_cred()
        with respx.mock(assert_all_called=True) as mock:
            r = mock.get(f"{_ESJ}/my/profile").mock(
                return_value=httpx.Response(
                    200, text='<a href="/my/profile?uid=777">書友甲</a><a href="/my/logout">登出</a>'
                )
            )
            res = await plugin.test_connection(rt, [ck])
            assert res.ok
            assert res.account_summary == "書友甲 (uid:777)"
            assert r.calls[0].request.headers["cookie"] == "ws_key=abc; PHPSESSID=xyz"

        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/my/profile").mock(
                return_value=httpx.Response(302, headers={"Location": "/my/login"})
            )
            assert (await plugin.test_connection(rt, ())).account_summary == "匿名访问"
            assert (await plugin.test_connection(rt, [ck])).ok is False

        with respx.mock(assert_all_called=True) as mock:
            lr = mock.post(f"{_ESJ}/inc/mem_login.php").mock(
                return_value=httpx.Response(
                    200, json={"status": 200}, headers={"Set-Cookie": "esj_sess=s123; Path=/"}
                )
            )
            pr = mock.get(f"{_ESJ}/my/profile").mock(
                return_value=httpx.Response(200, text='<a href="/my/profile?uid=888">帳密用戶</a>')
            )
            res = await plugin.test_connection(rt, [pw])
            assert res.ok
            assert res.account_summary == "帳密用戶 (uid:888)"
            assert lr.call_count == 1
            assert "esj_sess=s123" in pr.calls[0].request.headers.get("cookie", "")

        login_form = '<form action="/inc/mem_login.php"><input name="pwd"></form>'
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/my/profile").mock(return_value=httpx.Response(200, text=login_form))
            assert (await plugin.test_connection(rt, ())).ok is True
            assert (await plugin.test_connection(rt, [ck])).ok is False

        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/my/profile").mock(return_value=httpx.Response(403, text="cf-turnstile"))
            assert (await plugin.test_connection(rt, ())).ok is False

        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/999.html").mock(side_effect=httpx.PoolTimeout(""))
            with pytest.raises(EsjRequestError, match="PoolTimeout"):
                await plugin.fetch_book_outline("999", rt, ())
            mock.get(f"{_ESJ}/my/profile").mock(side_effect=httpx.ReadTimeout(""))
            assert "ReadTimeout" in (await plugin.test_connection(rt, ())).message
    finally:
        await hm.aclose()


@pytest.mark.asyncio
async def test_esj_on_reload_sync_rate_limit_and_cookie_hygiene():
    hm = SourceHttpManager(global_proxy_url="127.0.0.1:7890")
    try:
        c0 = hm.get_client(SOURCE_ESJ)
        plugin = EsjSourcePlugin(
            http_manager=hm, client=EsjClient(http_manager=hm, default_request_interval=0.05)
        )
        rt = _rt(
            base_url="https://www.esjzone.one/",
            proxy_mode="direct",
            request_interval_sec=0.05,
            download_images=True,
        )
        plugin.on_reload(rt, ())
        c1 = hm.get_client(SOURCE_ESJ)
        assert c1 is not c0
        assert hm._entries[SOURCE_ESJ].spec.proxy is None
        assert hm.get_image_downloader(SOURCE_ESJ)._default_headers == {"Referer": "https://www.esjzone.one/"}

        detail_html = (
            '<div class="product-gallery"><img src="/cover.jpg"></div>'
            '<div class="book-detail"><h2>原創測試小說</h2><ul><li>類型: 原創</li><li>作者: 甲</li></ul>'
            '<span id="vtimes">500</span><span id="favorite">50</span></div>'
            '<section class="widget-tags"><a href="/t/1">奇幻</a></section>'
            '<div id="chapterList"><a href="/forum/555/1001.html">一</a><a href="/forum/555/1002.html">二</a></div>'
        )
        ch_html = (
            '<h2>第二章</h2><div class="single-post-meta"><a href="/my/profile?uid=321">甲</a>'
            '<span>2026-07-01 12:00:00</span></div><div class="forum-content"><p>正文</p><img src="/img/ch2.jpg"></div>'
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://www.esjzone.one/detail/555.html").mock(
                return_value=httpx.Response(200, text=detail_html)
            )
            mock.get("https://www.esjzone.one/forum/555/1002.html").mock(
                return_value=httpx.Response(200, text=ch_html)
            )
            t0 = time.monotonic()
            synced = await plugin.fetch_novel_for_sync("555/1002", None, rt, ())
            assert time.monotonic() - t0 >= 0.04
            assert synced is not None
            assert (synced.series_index, synced.author, synced.images) == (
                2,
                ExternalAuthor(source_key="uid:321", name="甲"),
                {"1": "https://www.esjzone.one/img/ch2.jpg"},
            )

        rt_no_img = _rt(base_url="https://www.esjzone.one", download_images=False)
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://www.esjzone.one/forum/555/1002.html").mock(
                return_value=httpx.Response(200, text=ch_html)
            )
            assert (await plugin.fetch_chapter("555", "1002", rt_no_img, ())).images == {}
            mock.get("https://www.esjzone.one/detail/500.html").mock(return_value=httpx.Response(500))
            with pytest.raises(EsjRequestError) as exc:
                await plugin.fetch_book_outline("500", rt_no_img, ())
            assert exc.value.status_code == 500
        with pytest.raises(DomainValidationError):
            await plugin.fetch_novel_for_sync("bad_key", None, rt_no_img, ())

        # Duplicate cookies in jar avoid conflict; on_reload clears jar on reused client.
        c1.cookies.set("hidden", "root_val", domain="www.esjzone.one", path="/")
        c1.cookies.set("hidden", "dot_val", domain=".esjzone.one", path="/")
        c1.cookies.set("hidden", "forum_val", domain="www.esjzone.one", path="/forum")
        c1.cookies.set("hidden", "cc_val", domain="www.esjzone.cc", path="/")
        c1.cookies.set("PHPSESSID", "new", domain="www.esjzone.one", path="/")
        ck = _cookie_cred("ews_key=k1; PHPSESSID=old")
        with respx.mock(assert_all_called=True) as mock:
            cr = mock.get("https://www.esjzone.one/forum/100/200.html").mock(
                return_value=httpx.Response(200, text=ch_html)
            )
            pr = mock.get("https://www.esjzone.one/my/profile").mock(
                return_value=httpx.Response(
                    200, text='<a href="/my/profile?uid=777">甲</a><a href="/my/logout">x</a>'
                )
            )
            await plugin.fetch_chapter("100", "200", rt_no_img, [ck])
            await plugin.test_connection(rt_no_img, [ck])
            cc, pc = cr.calls[0].request.headers["cookie"], pr.calls[0].request.headers["cookie"]
            assert "PHPSESSID=new" in cc
            assert "PHPSESSID=old" not in cc
            assert "hidden=forum_val" in cc
            assert "cc_val" not in cc
            assert "PHPSESSID=new" in pc
            assert "forum_val" not in pc
            assert "cc_val" not in pc

        plugin.on_reload(rt, [ck])
        assert hm.get_client(SOURCE_ESJ) is c1
        assert len(c1.cookies.jar) == 0
    finally:
        await hm.aclose()


_LIST_HTML = (
    '<div class="card"><div class="product-badge top">18+</div>'
    '<h5 class="card-title"><a href="/detail/1001.html">星際旅人</a></h5>'
    '<div class="card-ep"><a href="/forum/1001/9001.html">第10話</a></div>'
    '<div class="card-author"><a href="/tags/Yamada/">山田</a></div>'
    '<div class="card-other"><div class="column"><i class="icon-file-text"></i> 12.5萬</div>'
    '<div class="column"><i class="icon-eye"></i> 5.2k</div><div class="column"><i class="icon-heart"></i> 320</div>'
    '<div class="column"><i class="icon-feather"></i> 18</div><div class="column"><i class="icon-message-square"></i> 42</div></div></div>'
    '<div class="card"><h5 class="card-title"><a href="/detail/1002.html">普通日常</a></h5>'
    '<div class="card-author"><a href="/tags/Other/">路人</a></div>'
    '<div class="card-other"><div class="column"><i class="icon-file-text"></i> 8000</div><div class="column"><i class="icon-heart"></i> 50</div></div></div>'
    "<script>$('.pagination').bootpag({ total: 4, page: 1 });</script>"
)


@pytest.mark.asyncio
async def test_parse_book_list_and_author_feed():
    parsed = parse_book_list(_LIST_HTML, page=1)
    assert (parsed.page, parsed.total_pages, len(parsed.items)) == (1, 4, 2)
    a, b = parsed.items
    assert (
        a.book_id,
        a.author_name,
        a.is_r18,
        a.word_count,
        a.views,
        a.likes,
        a.chapter_count,
        a.comment_count,
    ) == ("1001", "山田", True, 125_000, 5200, 320, 18, 42)
    assert (b.book_id, b.is_r18, b.word_count, b.likes) == ("1002", False, 8000, 50)

    hm = SourceHttpManager()
    try:
        plugin = EsjSourcePlugin(http_manager=hm, default_request_interval=0.0)
        p1 = (
            '<div class="card"><h5 class="card-title"><a href="/detail/2001.html">一</a></h5>'
            '<div class="card-author"><a href="/tags/Y/">山田</a></div></div>'
            '<div class="card"><h5 class="card-title"><a href="/detail/2002.html">錯</a></h5>'
            '<div class="card-author"><a href="/tags/O/">別的</a></div></div>'
            "<script>$('.pagination').bootpag({ total: 2, page: 1 });</script>"
        )
        p2 = (
            '<div class="card"><h5 class="card-title"><a href="/detail/2003.html">二</a></h5>'
            '<div class="card-author"><a href="/tags/Y/">山田</a></div></div>'
            "<script>$('.pagination').bootpag({ total: 2, page: 2 });</script>"
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/list-27/").mock(return_value=httpx.Response(200, text=_LIST_HTML))
            assert [
                c.book_id
                for c in (
                    await plugin.fetch_book_list(category=2, sort=7, page=1, runtime=_rt(), credentials=())
                ).items
            ] == ["1001", "1002"]
            mock.get(f"{_ESJ}/tags-01/%E5%B1%B1%E7%94%B0/1.html").mock(
                return_value=httpx.Response(200, text=p1)
            )
            mock.get(f"{_ESJ}/tags-01/%E5%B1%B1%E7%94%B0/2.html").mock(
                return_value=httpx.Response(200, text=p2)
            )
            assert await plugin.fetch_author_feed(["name:山田", "uid:42", "name:佚名"], _rt(), ()) == [
                "2001",
                "2003",
            ]
            mock.get(f"{_ESJ}/tags-01/Blocked/1.html").mock(
                return_value=httpx.Response(403, text='<div class="cf-turnstile"></div>')
            )
            with pytest.raises(EsjChallengeError):
                await plugin.fetch_author_feed(["name:Blocked"], _rt(), ())
    finally:
        await hm.aclose()


@pytest.mark.asyncio
async def test_esj_redirect_login_verification_reauth_retry_and_immutable_labels(
    monkeypatch: pytest.MonkeyPatch,
):
    from copixiv.sources.esj.client import ESJ_CATEGORY_LABELS, ESJ_SORT_LABELS

    with pytest.raises(TypeError):
        ESJ_CATEGORY_LABELS[99] = "x"  # type: ignore[index]
    with pytest.raises(TypeError):
        ESJ_SORT_LABELS[99] = "x"  # type: ignore[index]

    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr("copixiv.sources.esj.client.asyncio.sleep", _fake_sleep)

    hm = SourceHttpManager()
    try:
        client = EsjClient(http_manager=hm, default_request_interval=0.0)
        rt, pw = _rt(), _pw_cred()

        # Non-login 302 redirect in test_connection must NOT be flagged as unauthenticated
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/my/profile").mock(
                return_value=httpx.Response(302, headers={"Location": "/my/profile/"})
            )
            res = await client.test_connection(rt, [_cookie_cred()])
            assert res.ok is True

        # HTTP 200 non-JSON HTML error page on login must fail & NOT cache session
        with respx.mock(assert_all_called=True) as mock:
            mock.post(f"{_ESJ}/inc/mem_login.php").mock(
                return_value=httpx.Response(200, text="<p>wrong password</p>")
            )
            with pytest.raises(EsjRequestError, match="登录失败"):
                await client.fetch_book_html("1", rt, [pw])
            assert len(client._logged_in_sessions) == 0

        # Expired session triggers one re-auth + retry on fetch_book_html
        with respx.mock(assert_all_called=True) as mock:
            lr = mock.post(f"{_ESJ}/inc/mem_login.php").mock(
                return_value=httpx.Response(200, json={"status": 200}, headers={"Set-Cookie": "s=ok; Path=/"})
            )
            br = mock.get(f"{_ESJ}/detail/2.html").mock(
                side_effect=[
                    httpx.Response(200, text='<form action="/inc/mem_login.php"><input name="pwd"></form>'),
                    httpx.Response(200, text='<div class="book-detail"><h2>OK</h2></div>'),
                ]
            )
            html = await client.fetch_book_html("2", rt, [pw])
            assert "OK" in html
            assert lr.call_count == 2
            assert br.call_count == 2

        # Transient 429 (with Retry-After) + 500 retry and eventually succeed
        sleeps.clear()
        with respx.mock(assert_all_called=True) as mock:
            route = mock.get(f"{_ESJ}/detail/3.html").mock(
                side_effect=[
                    httpx.Response(429, headers={"Retry-After": "3"}),
                    httpx.Response(500, text="err"),
                    httpx.Response(200, text='<div class="book-detail"><h2>Retried</h2></div>'),
                ]
            )
            html = await client.fetch_book_html("3", rt, ())
            assert "Retried" in html
            assert route.call_count == 3
            assert sleeps[0] == 3.0
    finally:
        await hm.aclose()


def test_resolve_chapter_password_precedence_and_wildcard_syntax():
    rt_all = _rt(
        chapter_passwords={
            "10/20": "exact_pw",
            "10/*": "glob_pw",
            "10": "legacy_book_pw",
            "*": "global_pw",
        }
    )
    assert resolve_chapter_password("10", "20", rt_all, explicit_password="explicit_pw") == "explicit_pw"
    assert resolve_chapter_password("10", "20", rt_all, explicit_password="   ") == "exact_pw"
    assert resolve_chapter_password("10", "20", rt_all) == "exact_pw"
    assert resolve_chapter_password("10", "99", rt_all) == "glob_pw"

    rt_legacy = _rt(chapter_passwords={"10": "legacy_book_pw", "*": "global_pw"})
    assert resolve_chapter_password("10", "99", rt_legacy) == "legacy_book_pw"
    assert resolve_chapter_password("99", "1", rt_legacy) == "global_pw"

    rt_none = _rt(chapter_passwords={})
    assert resolve_chapter_password("10", "20", rt_none) is None


def test_esj_parse_ref_accepts_runtime_config_without_on_reload():
    plugin = EsjSourcePlugin()
    custom_cfg = _rt(base_url="https://mirror.esj-alt.example")
    url = "https://mirror.esj-alt.example/detail/12345.html"
    assert plugin.parse_ref(url) is None
    assert plugin.parse_ref(url, config=custom_cfg) == _ref(
        "book", "12345", "https://mirror.esj-alt.example/detail/12345.html"
    )
    reg = SourceRegistry([plugin])
    assert reg.parse_ref(url) is None
    assert reg.parse_ref(url, runtime_configs={SOURCE_ESJ: custom_cfg}) == _ref(
        "book", "12345", "https://mirror.esj-alt.example/detail/12345.html"
    )
