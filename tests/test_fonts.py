from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.fonts import (
    FontDecodeError,
    FontManager,
    find_bqg_font_url,
    glyph_fingerprint,
    load_reference_map,
    strip_trailing_noise,
)
from app.traditional import TraditionalNormalizer

ROOT = Path(__file__).resolve().parents[1]
REF_DIR = ROOT / "tools" / "font_refs"


def test_f24092_font_decodes_all_glyphs(tmp_path):
    fm = FontManager(tmp_path)
    dec = fm.get_decoder((REF_DIR / "f24092.ttf").read_bytes())
    assert len(dec.cmap) == 149
    assert not dec.unknown
    assert dec.decode_text("\ub185\ub18a\ub186\ub0ea") == "的不是幻"
    # cache is preferred on second load
    dec2 = fm.get_decoder((REF_DIR / "f24092.ttf").read_bytes())
    assert dec2.mapping == dec.mapping


def test_old_my_font_decodes_all_glyphs(tmp_path):
    fm = FontManager(tmp_path)
    dec = fm.get_decoder((REF_DIR / "my.ttf").read_bytes())
    assert len(dec.cmap) == 100
    assert not dec.unknown
    # 3C55 -> 的, 3c57 -> 在
    assert dec.decode_text("\u3c55\u3c57") == "的在"


def test_unknown_glyph_raises_and_fails_loudly(tmp_path):
    ref = load_reference_map()
    # remove every fingerprint belonging to the glyph for U+B185 (的)
    from fontTools.ttLib import TTFont

    font = TTFont(REF_DIR / "f24092.ttf")
    glyph_name = font.getBestCmap()[0xB185]
    fp_exact = glyph_fingerprint(font, glyph_name)
    fp_norm = glyph_fingerprint(font, glyph_name, normalized=True)
    reduced = {k: v for k, v in ref.items() if k not in {fp_exact, fp_norm}}
    ref_path = tmp_path / "ref.json"
    ref_path.write_text(json.dumps(reduced), encoding="utf-8")
    fm = FontManager(tmp_path, reference_map_path=ref_path)
    dec = fm.get_decoder((REF_DIR / "f24092.ttf").read_bytes())
    assert 0xB185 in dec.unknown
    with pytest.raises(FontDecodeError):
        dec.decode_text("\ub185")


def test_find_bqg_font_url_prefers_ttf():
    css = """
    @font-face{font-family:'bqg';src:url(/fonts/abc.woff2) format('woff2'),url(/fonts/abc.woff) format('woff'),url(/fonts/abc.ttf) format('truetype')}
    """
    assert find_bqg_font_url(css, "https://i1.twbook.cc/min/read.38.css") == (
        "https://i1.twbook.cc/fonts/abc.ttf"
    )
    assert find_bqg_font_url("@font-face{font-family:other;src:url(/x.ttf)}", "https://x/y.css") is None


def test_strip_trailing_noise():
    text, stripped = strip_trailing_noise("……如初戀的恆心與熱情！絕世獸武最新章節")
    assert stripped is True
    assert text.endswith("！")
    text2, stripped2 = strip_trailing_noise("他說：這是最新章節嗎？")
    assert stripped2 is False
    assert text2 == "他說：這是最新章節嗎？"


def test_traditional_preference_preserves_traditional_and_converts_simplified():
    norm = TraditionalNormalizer()
    trad = "春花秋月何時了？往事知多少。小樓昨夜又東風，故國不堪回首月明中！"
    assert norm.normalize(trad) == trad
    # Shared characters that s2t corrupts must remain untouched in Traditional prose.
    for text in ("干預", "皇后", "後來", "裡面", "乾杯"):
        assert norm.normalize(text) == text
    simp = "春花秋月何时了？往事知多少。小楼昨夜又东风，故国不堪回首月明中！"
    assert norm.normalize(simp) == "春花秋月何時了？往事知多少。小樓昨夜又東風，故國不堪回首月明中！"
