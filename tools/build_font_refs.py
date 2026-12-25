#!/usr/bin/env python3
"""Regenerate app/fonts/reference_map.json from known reference fonts/maps.

Inputs live in tools/font_refs:
  <name>.ttf/.otf/.woff2/.woff  and  <name>_map.json  ({"hex_codepoint": "char"})

Only development use: the running service reads app/fonts/reference_map.json.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fontTools.ttLib import TTFont  # noqa: E402

from app.fonts import glyph_fingerprint  # noqa: E402

REF_DIR = ROOT / "tools" / "font_refs"
OUT_PATH = ROOT / "app" / "fonts" / "reference_map.json"


def build() -> dict[str, str]:
    refmap: dict[str, str] = {}
    conflicts: list[str] = []
    for map_path in sorted(REF_DIR.glob("*_map.json")):
        name = map_path.name[: -len("_map.json")]
        font_path = next(
            (p for p in REF_DIR.glob(f"{name}.*") if p.suffix.lower() in (".ttf", ".otf", ".woff", ".woff2")),
            None,
        )
        if font_path is None:
            raise SystemExit(f"missing reference font for {name}")
        char_by_cp = json.loads(map_path.read_text(encoding="utf-8"))
        font = TTFont(font_path)
        try:
            cmap = font.getBestCmap() or {}
            for hex_cp, char in char_by_cp.items():
                cp = int(hex_cp, 16)
                glyph_name = cmap.get(cp)
                if glyph_name is None:
                    print(f"warning: {name}: U+{cp:04X} not in font cmap, skipping", file=sys.stderr)
                    continue
                for normalized in (False, True):
                    fp = glyph_fingerprint(font, glyph_name, normalized=normalized)
                    existing = refmap.get(fp)
                    if existing is not None and existing != char:
                        conflicts.append(
                            f"{name} U+{cp:04X} {char!r} conflicts with {existing!r} ({fp[:12]})"
                        )
                    refmap[fp] = char
        finally:
            font.close()
    if conflicts:
        raise SystemExit("glyph conflicts:\n" + "\n".join(conflicts))
    return refmap


def main() -> None:
    refmap = build()
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(
        json.dumps(refmap, ensure_ascii=False, indent=0, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {len(refmap)} fingerprints to {OUT_PATH}")


if __name__ == "__main__":
    main()
