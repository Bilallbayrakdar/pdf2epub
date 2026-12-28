"""Package BookIR spines into verified EPUB 3 + EPUB 2 archives."""
from __future__ import annotations

import io
import os
import posixpath
import uuid
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from PIL import Image

from modules.book_ir import BookIR, encode_raster_image
from modules.epub_profiles import EpubProfile, get_profile
from modules.epub_render import RenderedSpine, _safe_id, _sec_filename, render_book_spines
from modules.ir_verify import verify_book_ir
from modules.xhtml_gate import ensure_xhtml, ensure_xml

# @start EPUB-PACK
_CONTAINER_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""


def _media_type(rel_path: str) -> str:
    ext = Path(rel_path).suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".svg": "image/svg+xml",
        ".webp": "image/webp",
    }.get(ext, "application/octet-stream")


def _prepare_image(img_path: Path, rel: str, max_width: int | None) -> tuple[str, bytes]:
    raw = img_path.read_bytes()
    ext = img_path.suffix.lower()
    if ext == ".svg":
        return rel, raw
    with Image.open(io.BytesIO(raw)) as im:
        is_baseline_jpg = ext in (".jpg", ".jpeg") and not im.info.get("progressive")
        if is_baseline_jpg and (max_width is None or im.width <= max_width):
            return rel, raw
        payload, new_ext = encode_raster_image(im, max_width=max_width, jpeg_quality=82)
        if new_ext == ext and len(payload) >= len(raw) and (max_width is None or im.width <= max_width):
            return rel, raw
        new_rel = rel if new_ext == ext else f"{posixpath.splitext(rel)[0]}{new_ext}"
        return new_rel, payload


def _toc_tree_entries(ir: BookIR, spines: list[RenderedSpine]) -> list[tuple[str, str, int]]:
    """Return ordered (title, href, level) entries for nav.xhtml and toc.ncx."""
    if ir.toc:
        out: list[tuple[str, str, int]] = []
        toc_sec = next((s for s in ir.sections if s.kind == "toc"), None)
        if toc_sec is not None:
            out.append((toc_sec.title, _sec_filename(toc_sec.id), 1))
        for entry in ir.toc:
            href = _sec_filename(entry.section_id)
            if entry.target_id:
                href += f"#{_safe_id(entry.target_id, 't')}"
            out.append((entry.title, href, max(1, entry.level)))
        return out
    return [(sp.title, sp.filename, max(1, sp.level)) for sp in spines if sp.id != "cover"]


def _build_nav_xhtml(ir: BookIR, entries: list[tuple[str, str, int]]) -> str:
    lang = quoteattr(ir.metadata.language or "tr")
    lines: list[str] = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<!DOCTYPE html>",
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang={lang} lang={lang}>',
        "<head>",
        '  <meta charset="utf-8"/>',
        f"  <title>{escape(ir.metadata.title)}</title>",
        '  <link rel="stylesheet" type="text/css" href="style.css"/>',
        "</head>",
        "<body>",
        '  <nav epub:type="toc" id="toc">',
        "    <h1>İçindekiler</h1>",
        "    <ol>",
    ]
    # Nest level-2/3 entries cleanly under preceding level-1 item
    i = 0
    n = len(entries)
    while i < n:
        title, href, lvl = entries[i]
        children: list[tuple[str, str, int]] = []
        j = i + 1
        while j < n and entries[j][2] > lvl:
            children.append(entries[j])
            j += 1
        if children:
            lines.append(f'      <li><a href={quoteattr(href)}>{escape(title)}</a>')
            lines.append("        <ol>")
            for ct, ch, _ in children:
                lines.append(f'          <li><a href={quoteattr(ch)}>{escape(ct)}</a></li>')
            lines.append("        </ol>")
            lines.append("      </li>")
        else:
            lines.append(f'      <li><a href={quoteattr(href)}>{escape(title)}</a></li>')
        i = j
    lines.extend(["    </ol>", "  </nav>", "</body>", "</html>", ""])
    return "\n".join(lines)


def _build_toc_ncx(uid: str, title: str, entries: list[tuple[str, str, int]]) -> str:
    lines: list[str] = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">',
        "  <head>",
        f'    <meta name="dtb:uid" content={quoteattr(uid)}/>',
        '    <meta name="dtb:depth" content="2"/>',
        '    <meta name="dtb:totalPageCount" content="0"/>',
        '    <meta name="dtb:maxPageNumber" content="0"/>',
        "  </head>",
        f"  <docTitle><text>{escape(title)}</text></docTitle>",
        "  <navMap>",
    ]
    order = 0
    i = 0
    n = len(entries)
    while i < n:
        etitle, href, lvl = entries[i]
        order += 1
        children: list[tuple[str, str, int]] = []
        j = i + 1
        while j < n and entries[j][2] > lvl:
            children.append(entries[j])
            j += 1
        lines.append(f'    <navPoint id="np-{order}" playOrder="{order}">')
        lines.append(f"      <navLabel><text>{escape(etitle)}</text></navLabel>")
        lines.append(f"      <content src={quoteattr(href)}/>")
        for ct, ch, _ in children:
            order += 1
            lines.append(f'      <navPoint id="np-{order}" playOrder="{order}">')
            lines.append(f"        <navLabel><text>{escape(ct)}</text></navLabel>")
            lines.append(f"        <content src={quoteattr(ch)}/>")
            lines.append("      </navPoint>")
        lines.append("    </navPoint>")
        i = j
    lines.extend(["  </navMap>", "</ncx>", ""])
    return "\n".join(lines)


def _build_content_opf(
    ir: BookIR,
    uid: str,
    spines: list[RenderedSpine],
    image_rels: list[str],
    cover_rel: str | None = None,
) -> str:
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta_lines = [
        f'    <dc:identifier id="bookid">{escape(uid)}</dc:identifier>',
        f"    <dc:title>{escape(ir.metadata.title)}</dc:title>",
        f"    <dc:language>{escape(ir.metadata.language or 'tr')}</dc:language>",
        f'    <meta property="dcterms:modified">{modified}</meta>',
    ]
    if ir.metadata.author:
        meta_lines.append(f"    <dc:creator>{escape(ir.metadata.author)}</dc:creator>")
    if ir.metadata.publisher:
        meta_lines.append(f"    <dc:publisher>{escape(ir.metadata.publisher)}</dc:publisher>")
    cover_href = cover_rel if cover_rel is not None else ir.metadata.cover_image
    if cover_href and cover_href in image_rels:
        meta_lines.append('    <meta name="cover" content="cover-img"/>')

    manifest: list[str] = [
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '    <item id="css" href="style.css" media-type="text/css"/>',
    ]
    spine_refs: list[str] = []
    for sp in spines:
        item_id = f"sp-{sp.id}"
        manifest.append(
            f'    <item id={quoteattr(item_id)} href={quoteattr(sp.filename)} media-type="application/xhtml+xml"/>'
        )
        spine_refs.append(f'    <itemref idref={quoteattr(item_id)}/>')

    for idx, rel in enumerate(image_rels, start=1):
        is_cover = rel == cover_href
        iid = "cover-img" if is_cover else f"img-{idx}"
        props = ' properties="cover-image"' if is_cover else ""
        manifest.append(
            f'    <item id={quoteattr(iid)} href={quoteattr(rel)} media-type={quoteattr(_media_type(rel))}{props}/>'
        )

    guide_lines: list[str] = []
    if cover_href and cover_href in image_rels:
        guide_lines = [
            "  <guide>",
            '    <reference type="cover" title="Kapak" href="cover.xhtml"/>',
            "  </guide>",
        ]

    return "\n".join([
        '<?xml version="1.0" encoding="utf-8"?>',
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">',
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">',
        *meta_lines,
        "  </metadata>",
        "  <manifest>",
        *manifest,
        "  </manifest>",
        '  <spine toc="ncx">',
        *spine_refs,
        "  </spine>",
        *guide_lines,
        "</package>",
        "",
    ])


def verify_epub_integrity(epub_path: Path) -> None:
    """Validate EPUB ZIP layout, XML well-formedness, internal links, fragment IDs, and block targets."""
    epub_path = Path(epub_path)
    with zipfile.ZipFile(epub_path, "r") as zf:
        infos = zf.infolist()
        if not infos or infos[0].filename != "mimetype":
            raise ValueError("EPUB violation: first archive member must be 'mimetype'")
        if infos[0].compress_type != zipfile.ZIP_STORED:
            raise ValueError("EPUB violation: 'mimetype' must be ZIP_STORED (uncompressed)")
        if zf.read("mimetype") != b"application/epub+zip":
            raise ValueError("EPUB violation: invalid mimetype content")

        names = set(zf.namelist())
        for req in ("META-INF/container.xml", "OEBPS/content.opf", "OEBPS/nav.xhtml", "OEBPS/toc.ncx"):
            if req not in names:
                raise ValueError(f"EPUB violation: missing required file {req}")
            ensure_xml(zf.read(req).decode("utf-8"), req)

        # Parse all XHTML members and collect their element IDs + check no <span id>
        ids_by_member: dict[str, set[str]] = {}
        links_to_check: list[tuple[str, str]] = []

        for member in sorted(names):
            if not member.endswith(".xhtml"):
                continue
            raw = zf.read(member).decode("utf-8")
            ensure_xml(raw, member)
            root = ET.fromstring(raw)
            m_ids: set[str] = set()
            for el in root.iter():
                tag = el.tag.rsplit("}", 1)[-1]
                eid = el.attrib.get("id")
                if eid:
                    if tag == "span":
                        raise ValueError(f"CrossPoint #3798 violation: <span id={eid!r}> in {member}")
                    m_ids.add(eid)
                for attr in ("href", "src"):
                    val = el.attrib.get(attr)
                    if val and not val.startswith(("http://", "https://", "mailto:", "data:")):
                        links_to_check.append((member, val))
            ids_by_member[member] = m_ids

        # Also check OPF manifest items exist
        opf_root = ET.fromstring(zf.read("OEBPS/content.opf").decode("utf-8"))
        for el in opf_root.iter():
            if el.tag.rsplit("}", 1)[-1] == "item":
                href = el.attrib.get("href", "")
                target = posixpath.normpath(posixpath.join("OEBPS", href))
                if target not in names:
                    raise ValueError(f"EPUB manifest href missing from archive: {target}")

        # Verify every internal href/src and #fragment resolves cleanly
        for src_member, ref in links_to_check:
            base_dir = posixpath.dirname(src_member)
            path_part, _, frag = ref.partition("#")
            target = src_member if not path_part else posixpath.normpath(posixpath.join(base_dir, path_part))
            if target not in names:
                raise ValueError(f"Broken link in {src_member}: {ref!r} -> {target} missing")
            if frag and target in ids_by_member and frag not in ids_by_member[target]:
                raise ValueError(f"Broken fragment in {src_member}: {ref!r} -> #{frag} missing in {target}")


def build_epub_from_ir(
    ir: BookIR,
    work_dir: Path,
    out_path: Path,
    *,
    profile_name: str = "xteink-x4",
    unicode_sup: bool = False,
    verse_layout: str | None = None,
    strict_ir: bool = True,
    check_ocr_loops: bool = True,
    on_stage: object | None = None,
) -> Path:
    """Compile BookIR into a verified, atomic EPUB 3 + EPUB 2 file."""
    def _stage(msg: str) -> None:
        if on_stage is not None:
            on_stage(msg)  # type: ignore[operator]

    verify_book_ir(ir, strict=strict_ir, check_ocr_loops=check_ocr_loops)
    profile: EpubProfile = get_profile(
        profile_name, unicode_sup=unicode_sup, verse_layout=verse_layout  # type: ignore[arg-type]
    )
    _stage(f"rendering {len(ir.sections)} spines")
    spines = render_book_spines(ir, profile)
    uid = ir.metadata.identifier or f"urn:uuid:{uuid.uuid4()}"

    # Collect & compact existing figures from work_dir
    work_dir = Path(work_dir)
    image_rels: list[str] = []
    image_payloads: dict[str, bytes] = {}
    rel_map: dict[str, str] = {}
    if ir.figures:
        _stage(f"preparing {len(ir.figures)} image(s)")
    for rel in ir.figures:
        img_p = work_dir / rel
        if img_p.is_file():
            final_rel, payload = _prepare_image(img_p, rel, profile.max_image_width)
            if final_rel in image_payloads and final_rel != rel:
                stem, ext = posixpath.splitext(final_rel)
                n = 1
                while f"{stem}_{n}{ext}" in image_payloads:
                    n += 1
                final_rel = f"{stem}_{n}{ext}"
            image_rels.append(final_rel)
            image_payloads[final_rel] = payload
            if final_rel != rel:
                rel_map[rel] = final_rel

    if rel_map:
        remapped: list[RenderedSpine] = []
        for sp in spines:
            xh = sp.xhtml
            for old_r, new_r in rel_map.items():
                xh = xh.replace(f"src={quoteattr(old_r)}", f"src={quoteattr(new_r)}")
            remapped.append(RenderedSpine(sp.filename, sp.id, sp.title, sp.level, xh))
        spines = remapped

    cover_rel = rel_map.get(ir.metadata.cover_image, ir.metadata.cover_image) if ir.metadata.cover_image else None
    toc_entries = _toc_tree_entries(ir, spines)
    nav_xhtml = _build_nav_xhtml(ir, toc_entries)
    toc_ncx = _build_toc_ncx(uid, ir.metadata.title, toc_entries)
    content_opf = _build_content_opf(ir, uid, spines, image_rels, cover_rel=cover_rel)

    # Pre-validate all XML/XHTML through [XHT-GATE] before packaging
    _stage(f"validating {len(spines)} XHTML spine(s)")
    ensure_xml(_CONTAINER_XML, "META-INF/container.xml")
    ensure_xml(content_opf, "OEBPS/content.opf")
    nav_xhtml = ensure_xhtml(nav_xhtml, "OEBPS/nav.xhtml")
    ensure_xml(toc_ncx, "OEBPS/toc.ncx")
    verified_spines = [
        RenderedSpine(sp.filename, sp.id, sp.title, sp.level, ensure_xhtml(sp.xhtml, f"OEBPS/{sp.filename}"))
        for sp in spines
    ]
    spines = verified_spines

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")

    _stage("packing & verifying EPUB archive")
    with zipfile.ZipFile(tmp_path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", _CONTAINER_XML, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/toc.ncx", toc_ncx, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", profile.css, compress_type=zipfile.ZIP_DEFLATED)
        for sp in spines:
            zf.writestr(f"OEBPS/{sp.filename}", sp.xhtml, compress_type=zipfile.ZIP_DEFLATED)
        for rel, data in image_payloads.items():
            zf.writestr(f"OEBPS/{rel}", data, compress_type=zipfile.ZIP_DEFLATED)

    verify_epub_integrity(tmp_path)
    os.replace(tmp_path, out_path)
    return out_path
# @end EPUB-PACK
