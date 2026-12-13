"""Device-aware EPUB CSS profiles and Stock-OS Unicode superscript helper."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# @start EPUB-PROF
ProfileName = Literal["xteink-x4", "standard"]
VerseLayout = Literal["grouped", "lines"]

_SUP_TRANS = str.maketrans("0123456789+-()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁽⁾")

_XTEINK_X4_CSS = """\
body {
  margin: 0;
  padding: 0;
  line-height: 1.45;
  text-align: justify;
}
h1, h2, h3 {
  text-align: left;
  page-break-after: avoid;
  break-after: avoid;
  margin: 1.1em 0 0.5em 0;
  line-height: 1.25;
}
h1 { font-size: 1.35em; }
h2 { font-size: 1.15em; }
h3 { font-size: 1.02em; }
p {
  margin: 0 0 0.4em 0;
  text-indent: 1.2em;
}
p.first, p.subtext, p.imprint, p.caption, p.epigraph, p.epigraph-attr {
  text-indent: 0;
}
p.epigraph {
  margin: 0.6em 1.2em 0.35em 1.2em;
  font-style: italic;
  font-size: 0.92em;
  text-align: left;
}
p.epigraph-attr {
  margin: 0 1.2em 0.9em 2.2em;
  font-style: normal;
  font-size: 0.86em;
  text-align: right;
}
p.subtext {
  font-style: italic;
  margin: 0.45em 0 0.65em 0;
  text-align: left;
}
p.imprint {
  font-size: 0.9em;
  text-align: left;
  margin: 0.25em 0;
}
blockquote {
  margin: 0.6em 1em;
  font-style: italic;
  text-align: left;
}
div.stanza {
  margin: 0.65em 0;
}
p.v {
  margin: 0 0 0 1.6em;
  text-indent: -1.6em;
  text-align: left;
  line-height: 1.4;
}
p.vg {
  margin: 0 0 0.9em 0;
  text-indent: 0;
  text-align: left;
  line-height: 1.45;
}
sup.vn, sup.fn-num {
  font-size: 0.72em;
  line-height: 0;
}
a.fn-ref, a.fn-back {
  text-decoration: none;
}
section.footnotes {
  margin-top: 1.4em;
  border-top: 1px solid #888888;
  padding-top: 0.5em;
}
aside.fn {
  margin: 0.4em 0;
  font-size: 0.88em;
  text-indent: 0;
  text-align: left;
}
nav.toc-list ol {
  list-style-type: none;
  padding-left: 0;
  margin: 0.4em 0;
}
nav.toc-list li {
  margin: 0.3em 0;
  text-align: left;
}
nav.toc-list li.toc-l2 { padding-left: 1.1em; }
nav.toc-list li.toc-l3 { padding-left: 2.0em; }
figure {
  margin: 0.8em 0;
  text-align: center;
}
img {
  max-width: 100%;
  height: auto;
}
table {
  border-collapse: collapse;
  width: 100%;
  margin: 0.6em 0;
  font-size: 0.9em;
}
th, td {
  border: 1px solid #888888;
  padding: 0.25em 0.4em;
  text-align: left;
}
"""

_STANDARD_CSS = (
    _XTEINK_X4_CSS
    + """\
body {
  font-family: Georgia, "Liberation Serif", serif;
}
"""
)


@dataclass(frozen=True)
class EpubProfile:
    name: ProfileName
    css: str
    unicode_sup: bool = False
    max_image_width: int | None = None
    verse_layout: VerseLayout = "grouped"


def to_unicode_sup(text: str) -> str:
    """Convert ASCII digits/signs to Unicode superscripts for Stock OS fallback."""
    return text.translate(_SUP_TRANS)


def get_profile(
    name: str = "xteink-x4",
    *,
    unicode_sup: bool = False,
    verse_layout: VerseLayout | None = None,
) -> EpubProfile:
    if name == "xteink-x4":
        return EpubProfile(
            name="xteink-x4",
            css=_XTEINK_X4_CSS,
            unicode_sup=unicode_sup,
            max_image_width=480,
            verse_layout=verse_layout or "grouped",
        )
    if name == "standard":
        return EpubProfile(
            name="standard",
            css=_STANDARD_CSS,
            unicode_sup=unicode_sup,
            max_image_width=None,
            verse_layout=verse_layout or "lines",
        )
    raise ValueError(f"Unknown EPUB profile: {name!r} (expected 'xteink-x4' or 'standard')")
# @end EPUB-PROF
