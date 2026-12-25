"""Traditional-Chinese preference helpers."""

from __future__ import annotations

from opencc import OpenCC


class TraditionalNormalizer:
    """Convert Simplified text to Traditional without corrupting Traditional prose.

    Traditional input is left completely untouched (running s2t blindly over
    Traditional Chinese can turn 干/后/里 into wrong forms).  A paragraph/value
    is converted only when t2s leaves it unchanged (i.e. it contains no
    Traditional indicator) while s2tw would change it.
    """

    def __init__(self) -> None:
        self._t2s = OpenCC("t2s")
        self._s2tw = OpenCC("s2tw")

    def normalize(self, text: str) -> str:
        if not text:
            return text
        if self._t2s.convert(text) != text:
            return text  # already Traditional (or mixed with Traditional)
        converted = self._s2tw.convert(text)
        return converted if converted != text else text


_default: TraditionalNormalizer | None = None


def normalize_traditional(text: str) -> str:
    global _default
    if _default is None:
        _default = TraditionalNormalizer()
    return _default.normalize(text)
