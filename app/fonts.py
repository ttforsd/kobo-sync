"""Decode twbook.cc font-obfuscated text.

The site maps common characters to arbitrary carrier codepoints and renders the
real glyphs through a private ``bqg`` webfont.  Glyph outlines are stable across
font generations, so we identify glyphs by a normalized outline fingerprint and
map the font's cmap codepoints back to real Unicode characters.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from fontTools.pens.recordingPen import RecordingPen
from fontTools.ttLib import TTFont

REFERENCE_MAP_PATH = Path(__file__).resolve().parent / "fonts" / "reference_map.json"

FONT_FACE_RE = re.compile(r"@font-face\s*\{([^}]*)\}", re.S | re.I)
BQG_FAMILY_RE = re.compile(r"font-family\s*:\s*['\"]?bqg['\"]?", re.I)
URL_RE = re.compile(r"url\(\s*['\"]?([^'\")]+?)['\"]?\s*\)", re.I)


class FontDecodeError(Exception):
    """Raised when a font contains a glyph missing from the reference map."""

    def __init__(self, unknown: set[int], font_sha256: str = "") -> None:
        self.unknown = unknown
        self.font_sha256 = font_sha256
        points = ", ".join(f"U+{cp:04X}" for cp in sorted(unknown)[:12])
        super().__init__(f"unmapped font glyph(s): {points}")


def _coord(point: tuple[float, float] | None, scale: float = 1.0):
    if point is None:
        return None
    x, y = point
    return [int(round(x * scale)), int(round(y * scale))]


def glyph_outline_ops(font: TTFont, glyph_name: str, scale: float = 1.0) -> list[list[Any]]:
    """Return a canonical command/coordinate representation of a glyph outline."""
    glyph_set = font.getGlyphSet()
    pen = RecordingPen()
    glyph_set[glyph_name].draw(pen)
    ops: list[list[Any]] = []
    for op, args in pen.value:
        if op in ("moveTo", "lineTo", "curveTo", "qCurveTo"):
            coords = [_coord(p, scale) for p in args]  # type: ignore[arg-type]
        else:
            coords = []
        ops.append([op, coords])
    return ops


def glyph_fingerprint(font: TTFont, glyph_name: str, normalized: bool = False) -> str:
    units_per_em = int(font["head"].unitsPerEm or 1000)
    scale = 1000.0 / units_per_em if normalized else 1.0
    ops = glyph_outline_ops(font, glyph_name, scale)
    payload = json.dumps(ops, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_reference_map(path: Path | str = REFERENCE_MAP_PATH) -> dict[str, str]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str) and len(v) == 1}


@dataclass
class FontDecoder:
    cmap: set[int]
    mapping: dict[int, str]
    unknown: set[int]
    sha256: str = ""

    def decode_text(self, text: str) -> str:
        out: list[str] = []
        bad: set[int] = set()
        for ch in text:
            cp = ord(ch)
            if cp in self.mapping:
                out.append(self.mapping[cp])
            elif cp in self.cmap:
                bad.add(cp)
                out.append(ch)
            else:
                out.append(ch)
        if bad:
            raise FontDecodeError(bad, self.sha256)
        return "".join(out)


class FontManager:
    """Resolve and cache cmap->character maps keyed by font content hash."""

    def __init__(self, fonts_dir: Path | str, reference_map_path: Path | str | None = None) -> None:
        self.fonts_dir = Path(fonts_dir)
        self.fonts_dir.mkdir(parents=True, exist_ok=True)
        self.reference_map = load_reference_map(reference_map_path or REFERENCE_MAP_PATH)
        self._memory: dict[str, FontDecoder] = {}

    def _cache_path(self, sha256: str) -> Path:
        return self.fonts_dir / f"{sha256}.json"

    def get_decoder(self, font_bytes: bytes) -> FontDecoder:
        sha256 = hashlib.sha256(font_bytes).hexdigest()
        if sha256 in self._memory:
            return self._memory[sha256]

        cache_path = self._cache_path(sha256)
        if cache_path.exists():
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                decoder = FontDecoder(
                    cmap={int(x, 16) for x in raw.get("cmap", [])},
                    mapping={int(k, 16): v for k, v in raw.get("mapping", {}).items()},
                    unknown={int(x, 16) for x in raw.get("unknown", [])},
                    sha256=sha256,
                )
                self._memory[sha256] = decoder
                return decoder
            except (OSError, ValueError, TypeError, KeyError):
                pass  # rebuild cache below

        font = TTFont(BytesIO(font_bytes))
        try:
            cmap = font.getBestCmap() or {}
            mapping: dict[int, str] = {}
            unknown: set[int] = set()
            for cp, glyph_name in cmap.items():
                char = self.reference_map.get(glyph_fingerprint(font, glyph_name))
                if char is None:
                    char = self.reference_map.get(
                        glyph_fingerprint(font, glyph_name, normalized=True)
                    )
                if char is None:
                    unknown.add(cp)
                else:
                    mapping[cp] = char
        finally:
            font.close()

        decoder = FontDecoder(cmap=set(cmap), mapping=mapping, unknown=unknown, sha256=sha256)
        self._memory[sha256] = decoder
        try:
            cache_path.write_text(
                json.dumps(
                    {
                        "mapping": {f"{k:04x}": v for k, v in mapping.items()},
                        "cmap": [f"{k:04x}" for k in sorted(decoder.cmap)],
                        "unknown": [f"{k:04x}" for k in sorted(unknown)],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass
        return decoder


def find_bqg_font_url(css_text: str, css_url: str) -> str | None:
    """Find the bqg @font-face src URL, preferring ttf > woff > woff2."""
    for block in FONT_FACE_RE.findall(css_text):
        if not BQG_FAMILY_RE.search(block):
            continue
        urls = URL_RE.findall(block)
        if not urls:
            continue

        def rank(url: str) -> int:
            clean = url.split("?", 1)[0].lower()
            if clean.endswith(".ttf") or clean.endswith(".otf"):
                return 0
            if clean.endswith(".woff"):
                return 1
            if clean.endswith(".woff2"):
                return 2
            return 3

        chosen = sorted(urls, key=rank)[0]
        return urljoin(css_url, chosen)
    return None


# Site noise appended to some paragraph endings (another novel's title + 最新章節).
TRAILING_NOISE_RE = re.compile(
    r"\s*[\u4e00-\u9fff0-9A-Za-z：:、·\-]{1,32}最新章節\s*$"
)


def strip_trailing_noise(text: str) -> tuple[str, bool]:
    cleaned, count = TRAILING_NOISE_RE.subn("", text)
    return cleaned, bool(count)
