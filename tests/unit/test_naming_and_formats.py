"""Layer 1 unit tests: filename safety, NAME_MAX truncation, naming templates, and v3 unified sharding."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from copixiv.core import naming as formats
from copixiv.core.naming import NovelNamingTemplate, build_path, safe_filename
from copixiv.storage.file_storage import FileStorage


def test_naming_template_requires_id():
    with pytest.raises(ValueError, match=r"\{id\}"):
        NovelNamingTemplate("{author_name}/{title}")


def test_naming_template_sanitizes_illegal_chars_and_reserved_names():
    tpl = NovelNamingTemplate("{author_name}/{series_name}/#{series_index}_{title}_{id}")
    novel = SimpleNamespace(
        id=42,
        title='A/B:C*D?E<F>G|H\\I"J\x00',
        author_name="CON",
        series_name="..NUL",
        series_index=0,
        like=0,
        view=10,
        text=0,
        create_time=datetime(2026, 5, 1, tzinfo=UTC),
    )
    resolved = tpl.resolve(novel)
    parts = resolved.split("/")
    assert parts[0] == "CON[WinReserved]"
    assert parts[1] == "NUL[WinReserved]"
    assert not parts[2].startswith("#")
    assert "/" not in parts[2]
    assert "\x00" not in parts[2]
    assert parts[2].endswith("_42")


def test_naming_template_keeps_zero_and_supports_v3_and_legacy_tokens():
    tpl_legacy = NovelNamingTemplate("{author_name}/{like}_{text}_{date}_{id}")
    tpl_v3 = NovelNamingTemplate("{author_name}/{likes}_{char_count}_{date}_{id}")
    novel = SimpleNamespace(
        id=9,
        title="T",
        author_name=None,
        likes=0,
        views=0,
        char_count=0,
        create_time="2026-10-01T12:00:00+09:00",
    )
    assert tpl_legacy.resolve(novel) == "未知作者/0_0_2026-10-01_9"
    assert tpl_v3.resolve(novel) == "未知作者/0_0_2026-10-01_9"

    jst_rollover = SimpleNamespace(
        id=10,
        title="T",
        author_name="A",
        likes=1,
        views=1,
        char_count=1,
        create_time=datetime(2026, 5, 1, 15, 0, tzinfo=UTC),
    )
    assert tpl_v3.resolve(jst_rollover) == "A/1_1_2026-05-02_10"
    same_jst_day = SimpleNamespace(
        id=11,
        title="T",
        author_name="A",
        likes=1,
        views=1,
        char_count=1,
        create_time=datetime(2026, 5, 1, 14, 59, tzinfo=UTC),
    )
    assert tpl_v3.resolve(same_jst_day) == "A/1_1_2026-05-01_11"


def test_safe_filename_and_build_path_unified_sharding_and_name_max():
    assert safe_filename('///\\:*?"<>|') == "untitled"

    long_cjk_title = "星辰大海的彼端" * 40
    novel_id = 123456789
    built = Path(build_path(novel_id, long_cjk_title, download_dir="dl", source="pixiv"))
    assert built.parent == Path(f"dl/pixiv/{novel_id // 10_000:04d}")
    epub_name = formats.sibling_path(built, formats.EPUB).name
    assert len(epub_name.encode("utf-8")) <= 255
    assert built.name.endswith(f"_{novel_id}.txt")

    with pytest.raises(ValueError, match="non-empty source"):
        build_path(123, "Title", download_dir="dl")
    with pytest.raises(ValueError, match="non-empty source"):
        build_path(123, "Title", download_dir="dl", source="   ")

    # Small IDs go into 0000 shard for every source
    assert Path(build_path(123, "Title", download_dir="dl", source="pixiv")).parent == Path("dl/pixiv/0000")
    assert Path(build_path(123, "标题", download_dir="dl", source="local")) == Path(
        "dl/local/0000/标题_123.txt"
    )
    assert Path(build_path(123, "标题", download_dir="dl", source="local")) == FileStorage(
        "dl"
    ).local_novel_path(123, "标题")
    assert Path(build_path(123, "标题", download_dir="dl", source="local", kind="epub")) == FileStorage(
        "dl"
    ).local_novel_path(123, "标题", "epub")
    assert Path(build_path(25_042, "ESJ书名", download_dir="dl", source="esj")) == Path(
        "dl/esj/0002/ESJ书名_25042.txt"
    )

    # Naming template clamps dir segments <=255 UTF-8 bytes and leaf <=250 UTF-8 bytes preserving _{id}
    long_tpl = NovelNamingTemplate("{author_name}/{title}_{id}")
    overlong = SimpleNamespace(
        id=999,
        title="星" * 120,
        author_name="甲" * 120,
        series_name=None,
        series_index=None,
        like=0,
        view=0,
        text=0,
        create_time=None,
    )
    resolved = long_tpl.resolve(overlong)
    dir_part, leaf_part = resolved.split("/")
    assert len(dir_part.encode("utf-8")) <= 255
    assert len(leaf_part.encode("utf-8")) <= 250
    assert leaf_part.endswith("_999")
    assert len((leaf_part + ".epub").encode("utf-8")) <= 255


def test_build_path_series_layout_and_file_storage_guards(tmp_path: Path):
    pixiv_series = Path(
        build_path(
            999,
            "序章",
            download_dir="dl",
            source="pixiv",
            series_id=777,
            series_name="魔法纪元",
            series_index=1,
        )
    )
    assert pixiv_series == Path("dl/pixiv/魔法纪元_777/0001_序章_999.txt")

    esj_series = Path(
        build_path(
            42,
            "第一章",
            download_dir="dl",
            source="esj",
            series_id=10,
            series_name="異世界",
            series_index=2,
        )
    )
    assert esj_series == Path("dl/esj/異世界_10/0002_第一章_42.txt")

    reused_dir = Path("dl/esj/固定目录_10")
    assert Path(
        build_path(
            43,
            "第二章",
            download_dir="dl",
            source="esj",
            series_id=10,
            series_index=3,
            series_dir=reused_dir,
        )
    ) == Path("dl/esj/固定目录_10/0003_第二章_43.txt")

    dl_root = tmp_path / "dl_layout"
    fs = FileStorage(str(dl_root))
    # Shard dirs (>=4 digits) ignored for ALL sources
    assert fs.find_existing_series_dir([str(dl_root / "pixiv" / "0001" / "Solo_1.txt")], "pixiv") is None
    assert fs.find_existing_series_dir([str(dl_root / "esj" / "12345" / "Solo_1.txt")], "esj") is None
    found_dir = fs.find_existing_series_dir(
        [str(dl_root / "pixiv" / "旧名_777" / "0001_Cap_1.txt")],
        "pixiv",
    )
    assert found_dir == (dl_root / "pixiv" / "旧名_777").resolve()

    nested = dl_root / "esj" / "Book_100"
    nested.mkdir(parents=True)
    ch_txt = nested / "0001_Ch1_1.txt"
    ch_txt.write_text("hello", encoding="utf-8")
    ch_epub = ch_txt.with_suffix(".epub")
    ch_epub.write_bytes(b"epub")
    fs.delete_novel_files(str(ch_txt))
    assert not ch_txt.exists()
    assert not ch_epub.exists()
    assert not nested.exists()
    assert not (dl_root / "esj").exists()
    assert dl_root.exists()

    # Traversal attempts cannot escape download_dir
    base = tmp_path / "dl"
    for bad_source in ("../escape", "esj/sub", "..", "/abs/path", "a\\b"):
        built = Path(build_path(1, "T", download_dir=str(base), source=bad_source))
        assert ".." not in built.parts
        assert built.resolve().parent.parent.parent == base.resolve()

    # Root itself must never be deleted
    dl_root.mkdir(exist_ok=True)
    fs.delete_novel_files(str(dl_root))
    assert dl_root.is_dir()

    # adopt_anchor rejects NAME_MAX overflow on sibling .epub
    prefix = "a" * (255 - len("_1.txt"))
    edge_txt = dl_root / "0000" / f"{prefix}_1.txt"
    assert fs.adopt_anchor(str(edge_txt)) is None


def test_atomic_write_and_naming_safety(tmp_path: Path):
    from concurrent.futures import ThreadPoolExecutor

    from copixiv.storage.atomic import atomic_write, write_text_atomic

    dl_root = tmp_path / "dl"
    dl_root.mkdir()

    max_name = "b" * (255 - len(".txt")) + ".txt"
    max_target = dl_root / max_name
    write_text_atomic(max_target, "hello-255", root=dl_root)
    assert max_target.read_text(encoding="utf-8") == "hello-255"

    shared_target = dl_root / "concurrent.txt"
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: write_text_atomic(shared_target, f"v{i}", root=dl_root), range(8)))
    assert list(dl_root.glob("*.tmp")) == []

    def _boom_write() -> None:
        with atomic_write(dl_root / "fail.txt", root=dl_root) as tmp_f:
            tmp_f.write_bytes(b"partial")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _boom_write()
    assert list(dl_root.glob("*.tmp")) == []
    with pytest.raises(OSError, match="download 根之外"):
        write_text_atomic(tmp_path / "outside.txt", "nope", root=dl_root)

    tpl = NovelNamingTemplate("{title}_{author_name}_{series_name}_{id}")
    novel = SimpleNamespace(
        id=7,
        title="Book {author_name} {series_name}",
        author_name="Auth{id}",
        series_name="Ser",
        series_index=1,
        like=0,
        view=0,
        text=0,
        create_time=None,
    )
    assert tpl.resolve(novel) == "Book {author_name} {series_name}_Auth{id}_Ser_7"

    naming_src = Path("src/copixiv/core/naming.py").read_text(encoding="utf-8")
    raw_bidi = {chr(cp) for r in (range(0x202A, 0x202F), range(0x2066, 0x206A), (0x200E, 0x200F)) for cp in r}
    assert not any(ch in naming_src for ch in raw_bidi)


def test_epub_builder_explicit_assets_and_allow_missing_images(tmp_path: Path):
    import zipfile

    from PIL import Image

    from copixiv.core.draft import build_novel
    from copixiv.storage.epub.builder import EpubBuilder

    novel_id = 123
    draft = build_novel(
        id=novel_id,
        title="显式插图",
        author_id=10,
        author_name="本地作者",
        content="段1\n[uploadedimage:1]\n段2\n[uploadedimage:2]",
        source="esj",
        download_dir=str(tmp_path),
    )
    txt_path = Path(draft.path)
    txt_path.parent.mkdir(parents=True, exist_ok=True)
    txt_path.write_text(draft.content or "", encoding="utf-8")

    asset_dir = tmp_path / "tmp_assets"
    asset_dir.mkdir()
    cover_file = asset_dir / "cover.jpg"
    img_file = asset_dir / "img1.png"
    Image.new("RGB", (12, 12), (10, 20, 30)).save(cover_file, format="JPEG")
    Image.new("RGBA", (12, 12), (200, 10, 10, 255)).save(img_file, format="PNG")

    res_explicit = EpubBuilder().create_epub(draft, cover_path=cover_file, image_map={"1": img_file})
    assert res_explicit.ok is True
    assert res_explicit.written is True
    assert res_explicit.has_cover is True
    assert res_explicit.embedded_images == 1
    assert res_explicit.missing_images == 1
    epub_path = txt_path.with_suffix(".epub")
    with zipfile.ZipFile(epub_path) as zf:
        assert "EPUB/cover.jpg" in zf.namelist()
        assert "EPUB/images/1.jpg" in zf.namelist()
        assert "illust-missing" in zf.read("EPUB/content.xhtml").decode("utf-8")

    # Missing body image: strict default preserves existing epub; allow_missing_images emits cover-only
    sentinel = b"preserve-existing"
    epub_path.write_bytes(sentinel)
    res_strict = EpubBuilder().create_epub(draft, cover_path=cover_file, image_map={})
    assert res_strict.ok is False
    assert res_strict.written is False
    assert epub_path.read_bytes() == sentinel

    res_best_effort = EpubBuilder().create_epub(
        draft, cover_path=cover_file, image_map={}, allow_missing_images=True
    )
    assert res_best_effort.ok is True
    assert res_best_effort.written is True
    assert res_best_effort.has_cover is True
    assert res_best_effort.embedded_images == 0
    assert res_best_effort.missing_images == 2
