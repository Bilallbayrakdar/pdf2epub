"""Render BookIR sections into Xteink-safe EPUB 3 / XHTML 1.1 spine documents."""
from __future__ import annotations

import re
from dataclasses import dataclass
from xml.sax.saxutils import escape, quoteattr

from modules.book_ir import (
    Block,
    BookIR,
    FigureBlock,
    FootnoteDef,
    HeadingBlock,
    ParagraphBlock,
    Section,
    StanzaBlock,
    TableBlock,
    TextRun,
    TocEntry,
    VerseLine,
)
from modules.epub_profiles import EpubProfile, to_unicode_sup

# @start EPUB-RENDER
_NCNAME_BAD_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class RenderedSpine:
    filename: str
    id: str
    title: str
    level: int
    xhtml: str


def _safe_id(raw: str, prefix: str = "id") -> str:
    s = _NCNAME_BAD_RE.sub("-", raw).strip("-")
    if not s or not (s[0].isalpha() or s[0] == "_"):
        s = f"{prefix}-{s}"
    return s


def _sec_filename(sec_id: str) -> str:
    return f"{_safe_id(sec_id, 'sec')}.xhtml"


def _wrap_xhtml(title: str, lang: str, body_html: str) -> str:
    esc_title = escape(title)
    esc_lang = quoteattr(lang or "tr")
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<!DOCTYPE html>\n"
        f'<html xmlns="http://www.w3.org/1999/xhtml" '
        f'xmlns:epub="http://www.idpf.org/2007/ops" xml:lang={esc_lang} lang={esc_lang}>\n'
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>{esc_title}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        "</head>\n"
        "<body>\n"
        f"{body_html}\n"
        "</body>\n"
        "</html>\n"
    )


def _render_runs(
    runs: list[TextRun],
    profile: EpubProfile,
    claimed_ref_ids: set[str],
    block_ref_id_slot: list[str],
) -> str:
    parts: list[str] = []
    for r in runs:
        if r.footnote_ref:
            fn_id = _safe_id(r.footnote_ref, "fn")
            ref_id = f"ref-{fn_id}"
            mk = escape(to_unicode_sup(r.text) if profile.unicode_sup else r.text)
            label = mk if profile.unicode_sup else f'<sup class="fn-num">{mk}</sup>'
            if ref_id not in claimed_ref_ids and not block_ref_id_slot:
                # Prefer placing return target ID on the enclosing block element (CrossPoint #3798)
                block_ref_id_slot.append(ref_id)
                claimed_ref_ids.add(ref_id)
                parts.append(
                    f'<a class="fn-ref" epub:type="noteref" href="#{fn_id}">{label}</a>'
                )
            elif ref_id not in claimed_ref_ids:
                claimed_ref_ids.add(ref_id)
                parts.append(
                    f'<a id="{ref_id}" class="fn-ref" epub:type="noteref" href="#{fn_id}">{label}</a>'
                )
            else:
                parts.append(
                    f'<a class="fn-ref" epub:type="noteref" href="#{fn_id}">{label}</a>'
                )
            continue

        txt = escape(r.text)
        if r.sup:
            txt = escape(to_unicode_sup(r.text)) if profile.unicode_sup else f"<sup>{txt}</sup>"
        if r.bold and r.italic:
            txt = f"<strong><em>{txt}</em></strong>"
        elif r.bold:
            txt = f"<strong>{txt}</strong>"
        elif r.italic:
            txt = f"<em>{txt}</em>"
        if r.href:
            txt = f"<a href={quoteattr(r.href)}>{txt}</a>"
        parts.append(txt)
    return "".join(parts)


def _render_block(
    blk: Block,
    profile: EpubProfile,
    claimed_ref_ids: set[str],
    is_first_para: bool,
) -> str:
    if isinstance(blk, HeadingBlock):
        lvl = max(1, min(6, blk.level))
        id_attr = f' id="{_safe_id(blk.id, "h")}"' if blk.id else ""
        return f"<h{lvl}{id_attr}>{escape(blk.text)}</h{lvl}>"

    if isinstance(blk, ParagraphBlock):
        slot: list[str] = []
        inner = _render_runs(blk.runs, profile, claimed_ref_ids, slot)
        id_attr = f' id="{slot[0]}"' if slot else ""
        if blk.role == "quote":
            return f"<blockquote{id_attr}><p>{inner}</p></blockquote>"
        cls = (
            "epigraph-attr"
            if blk.role == "epigraph_attr"
            else (blk.role if blk.role in ("subtext", "imprint", "epigraph") else ("first" if is_first_para else ""))
        )
        cls_attr = f' class="{cls}"' if cls else ""
        return f"<p{id_attr}{cls_attr}>{inner}</p>"

    if isinstance(blk, StanzaBlock):
        if profile.verse_layout == "grouped":
            # Group lines into flowing verse-group paragraphs (split at numbered verse groups
            # like 5/10/15/20 inside long stanzas, separated cleanly by paragraph margin)
            groups: list[list[VerseLine]] = []
            cur_grp: list[VerseLine] = []
            for vl in blk.lines:
                if vl.line_num is not None and cur_grp:
                    groups.append(cur_grp)
                    cur_grp = [vl]
                else:
                    cur_grp.append(vl)
            if cur_grp:
                groups.append(cur_grp)

            paras: list[str] = []
            for grp in groups:
                slot = []
                chunks: list[str] = []
                for idx_l, vl in enumerate(grp):
                    inner = _render_runs(vl.runs, profile, claimed_ref_ids, slot).strip()
                    if not inner:
                        continue
                    if vl.line_num is not None:
                        num_str = str(vl.line_num)
                        prefix = (
                            f"{escape(to_unicode_sup(num_str))}&#160;"
                            if profile.unicode_sup
                            else f'<sup class="vn">{escape(num_str)}</sup>&#160;'
                        )
                        inner = prefix + inner
                    if chunks and chunks[-1].endswith("-") and not chunks[-1].endswith("--"):
                        chunks[-1] = chunks[-1][:-1] + inner
                    else:
                        chunks.append(inner)
                id_attr = f' id="{slot[0]}"' if slot else ""
                if chunks:
                    paras.append(f'<p{id_attr} class="vg">{" ".join(chunks)}</p>')
            return "\n".join(paras)

        line_html: list[str] = []
        for vl in blk.lines:
            slot = []
            inner = _render_runs(vl.runs, profile, claimed_ref_ids, slot)
            id_attr = f' id="{slot[0]}"' if slot else ""
            if vl.line_num is not None:
                num_str = str(vl.line_num)
                if profile.unicode_sup:
                    prefix = f"{escape(to_unicode_sup(num_str))}&#160;"
                else:
                    prefix = f'<sup class="vn">{escape(num_str)}</sup>&#160;'
                line_html.append(f'  <p{id_attr} class="v">{prefix}{inner}</p>')
            else:
                line_html.append(f'  <p{id_attr} class="v">{inner}</p>')
        return '<div class="stanza">\n' + "\n".join(line_html) + "\n</div>"

    if isinstance(blk, TableBlock):
        rows_html: list[str] = ["<table>"]
        if blk.headers:
            ths = "".join(f"<th>{escape(h)}</th>" for h in blk.headers)
            rows_html.append(f"  <thead><tr>{ths}</tr></thead>")
        rows_html.append("  <tbody>")
        for row in blk.rows:
            tds = "".join(f"<td>{escape(c)}</td>" for c in row)
            rows_html.append(f"    <tr>{tds}</tr>")
        rows_html.append("  </tbody>")
        rows_html.append("</table>")
        return "\n".join(rows_html)

    if isinstance(blk, FigureBlock):
        cap = f"\n  <figcaption><p class=\"caption\">{escape(blk.caption)}</p></figcaption>" if blk.caption else ""
        return f'<figure>\n  <img src={quoteattr(blk.src)} alt={quoteattr(blk.alt)}/>{cap}\n</figure>'

    return ""


def _render_footnotes(footnotes: list[FootnoteDef], profile: EpubProfile, claimed_ref_ids: set[str]) -> str:
    if not footnotes:
        return ""
    items: list[str] = ['<section class="footnotes" epub:type="footnotes">']
    for fn in footnotes:
        fn_id = _safe_id(fn.id, "fn")
        ref_id = f"ref-{fn_id}"
        slot: list[str] = []
        inner = _render_runs(fn.runs, profile, set(), slot)
        mk = escape(fn.marker)
        back = f'<a class="fn-back" href="#{ref_id}">{mk}.</a> ' if ref_id in claimed_ref_ids else f"<strong>{mk}.</strong> "
        # Target ID strictly on block element <aside> (CrossPoint #3798)
        items.append(f'  <aside id="{fn_id}" epub:type="footnote" class="fn"><p>{back}{inner}</p></aside>')
    items.append("</section>")
    return "\n".join(items)


_TOC_NUM_PREFIX_RE = re.compile(r"^(\d{1,3})\.?\s+(.+)$")
_TOC_LABEL_PREFIX_RE = re.compile(
    r"^((?:Ek|Appendix|Bölüm|Kısım|Kitap|Chapter|Part)\s+[IVXLCDM\d]+)\s*[-–—:.]?\s+(.+)$",
    re.I,
)
_TOC_ROMAN_PREFIX_RE = re.compile(r"^([IVXLCDM]+)\.\s+(.+)$")


def _split_toc_prefix(title: str) -> tuple[str, str]:
    """Split a leading chapter index/label from the TOC entry title for clean visual separation."""
    if m := _TOC_NUM_PREFIX_RE.match(title):
        return f"{m.group(1)}.", m.group(2).strip()
    if m := _TOC_LABEL_PREFIX_RE.match(title):
        return f"{m.group(1)} —", m.group(2).strip()
    if m := _TOC_ROMAN_PREFIX_RE.match(title):
        return f"{m.group(1)}.", m.group(2).strip()
    return "", title


def _render_toc_section(sec: Section, toc: list[TocEntry], lang: str) -> RenderedSpine:
    rows: list[str] = []
    for entry in toc:
        href = _sec_filename(entry.section_id)
        if entry.target_id:
            href += f"#{_safe_id(entry.target_id, 't')}"
        lvl = max(1, min(3, entry.level))
        prefix, body_title = _split_toc_prefix(entry.title)
        if prefix:
            inner = f'<strong class="toc-num">{escape(prefix)}</strong>&#160;&#160;<a href={quoteattr(href)}>{escape(body_title)}</a>'
        else:
            inner = f'<a href={quoteattr(href)}>{escape(body_title)}</a>'
        rows.append(f'  <p class="toc-l{lvl}" style="text-align:left;">{inner}</p>')
    body = (
        f'<h1 id="{_safe_id(sec.id, "sec")}">{escape(sec.title)}</h1>\n'
        '<nav class="toc-list">\n'
        + "\n".join(rows)
        + "\n</nav>"
    )
    return RenderedSpine(
        filename=_sec_filename(sec.id),
        id=_safe_id(sec.id, "sec"),
        title=sec.title,
        level=sec.level,
        xhtml=_wrap_xhtml(sec.title, lang, body),
    )


def render_book_spines(ir: BookIR, profile: EpubProfile) -> list[RenderedSpine]:
    """Render all BookIR sections into valid XHTML 1.1 / EPUB 3 spines."""
    spines: list[RenderedSpine] = []
    lang = ir.metadata.language or "tr"

    if ir.metadata.cover_image:
        cover_body = (
            '<div class="cover" style="text-align:center;">\n'
            f'  <img src={quoteattr(ir.metadata.cover_image)} alt={quoteattr(ir.metadata.title)}/>\n'
            "</div>"
        )
        spines.append(
            RenderedSpine(
                filename="cover.xhtml",
                id="cover",
                title="Kapak",
                level=1,
                xhtml=_wrap_xhtml(ir.metadata.title, lang, cover_body),
            )
        )

    for sec in ir.sections:
        if sec.kind == "toc" and ir.toc:
            spines.append(_render_toc_section(sec, ir.toc, lang))
            continue

        sec_id = _safe_id(sec.id, "sec")
        hdr_lvl = max(1, min(3, sec.level))
        parts: list[str] = [f'<h{hdr_lvl} id="{sec_id}">{escape(sec.title)}</h{hdr_lvl}>']
        if sec.subtitle:
            parts.append(f'<p class="subtext">{escape(sec.subtitle)}</p>')

        claimed_refs: set[str] = set()
        first_para = True
        for blk in sec.blocks:
            rendered = _render_block(blk, profile, claimed_refs, is_first_para=first_para)
            if rendered:
                parts.append(rendered)
            if isinstance(blk, ParagraphBlock):
                first_para = False
            elif isinstance(blk, HeadingBlock):
                first_para = True

        if sec.footnotes:
            parts.append(_render_footnotes(sec.footnotes, profile, claimed_refs))

        spines.append(
            RenderedSpine(
                filename=_sec_filename(sec.id),
                id=sec_id,
                title=sec.title,
                level=sec.level,
                xhtml=_wrap_xhtml(sec.title, lang, "\n".join(parts)),
            )
        )
    return spines
# @end EPUB-RENDER
