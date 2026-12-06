# Namespace: [EPUB] (Device-Profiled EPUB 3 + EPUB 2 Compiler)

## 1. Overview

Compiles a verified `BookIR` directly into a standards-compliant EPUB 3 + EPUB 2 archive tailored to a target device profile (`xteink-x4` or `standard`). Produces per-chapter XHTML spine documents with hanging-indent small superscript verse numbers, clean stanza breaks, italicized/styled subtexts, clickable in-book `İçindekiler`, dual nested `TOC.xhtml` + `toc.ncx` navigation, block-anchored footnotes with backlinks, device-optimized images, and strict pre-packaging syntax and link integrity checks.

## 2. Component Logic

### [EPUB-PROF] Device profiles and minimal CSS generator
- **Intent:** Encapsulate e-reader display capabilities (`xteink-x4` vs `standard`) into declarative profiles that control CSS emission, verse number markup, and image sizing.
- **Logic:**
  1. Define `DeviceProfile` (`name`, `max_img_width`, `max_img_height`, `grayscale_images`, `unicode_sup`, `css_text`).
  2. `xteink-x4` profile (default): `480×800` max image bounds with 4-bit/grayscale optimization (`L` mode PNG/JPEG), strictly CrossPoint/Xteink-supported CSS subset (zero `display: table`/`table-cell`, zero `flex`, zero `visibility: hidden`, zero complex descendant selectors), hanging-indent verse CSS:
     - `div.stanza { margin: 0.9em 0; }`
     - `p.v { margin: 0 0 0 1.6em; text-indent: -1.6em; text-align: left; }`
     - `sup.vn { font-size: 0.72em; }`
     - `p.subtext { font-style: italic; margin: 0.4em 0 0.8em 0; }`
     - `section.footnotes`, `aside.footnote`, `a.footnote-ref`.
  3. `standard` profile: `1800×1800` RGB images and full EPUB 3 typography (`tabular-nums`, muted color on `sup.vn`, richer table/callout spacing).
  4. Support optional `unicode_sup=True` flag (`--unicode-sup`) on any profile, converting verse line numbers (`5` → `⁵`, `125` → `¹²⁵`) into Unicode superscript digits without nested `<sup>` (for Stock Xteink OS or readers with Embedded Style OFF).
- **Constraint:** `xteink-x4` CSS must never contain `display: table`, `display: table-cell`, `display: flex`, or `visibility: hidden`.

### [EPUB-RENDER] Structured `BookIR` to per-chapter XHTML spine renderer
- **Intent:** Render each `Section` of `BookIR` deterministically into a valid XHTML 1.1 / EPUB 3 spine document with hanging-indent verse lines, subtexts, clickable TOC links, and block-level footnotes.
- **Logic:**
  1. Map each `Section.id` to a deterministic spine filename `s{idx:05d}.xhtml` and resolve all internal `TextRun.href` / `TocNode.target_id` references to `{filename}#{anchor}`.
  2. Render `HeadingBlock` (`h1`–`h3` with `id` placed directly on the heading block element), `ParagraphBlock` (respecting `role="body"|"subtext"|"epigraph"|"dialogue"`), `TableBlock`, and `FigureBlock` (`<figure><img .../><figcaption>...</figcaption></figure>`).
  3. Render `StanzaBlock` as `<div class="stanza">` containing one `<p class="v">` per `VerseLine`:
     - When `line_num is not None` and `not profile.unicode_sup`: `<p class="v"><sup class="vn">{line_num}</sup>&#160;{runs}</p>`.
     - When `line_num is not None` and `profile.unicode_sup`: `<p class="v">{to_unicode_sup(line_num)}&#160;{runs}</p>`.
     - When `line_num is None`: `<p class="v">{runs}</p>`.
  4. Render inline `TextRun` formatting (`<em>`, `<strong>`, `<sup>`, `<a href="...">`) and footnote callouts as `<a class="footnote-ref" epub:type="noteref" role="doc-noteref" id="fnref-{id}" href="#{id}"><sup>{seq}</sup></a>` (or Unicode superscript when `profile.unicode_sup` is enabled).
  5. Render section footnotes inside `<section class="footnotes" epub:type="footnotes" role="doc-endnotes"><hr/>...</section>` with each note in a block-level `<aside class="footnote" epub:type="footnote" id="{id}"><p><a class="footnote-num" href="#fnref-{id}">{seq}.</a> {runs} <a class="footnote-backref" role="doc-backlink" href="#fnref-{id}">↩</a></p></aside>` (never placing target `id` on `<span>`, preventing CrossPoint `#3798` navigation bugs).
  6. Generate an in-book clickable `İçindekiler` spine (`s00001.xhtml`) from `BookIR.toc` using clean nested `<ol>` links (no wide multi-column tables that overflow 4.3" screens).
- **Constraint:** Every XHTML document must declare `xmlns="http://www.w3.org/1999/xhtml"` and `xmlns:epub="http://www.idpf.org/2007/ops"` and never emit `<span id="...">` as a link destination.

### [EPUB-PACK] Package assembly, image optimization, integrity gate, and CLI entry
- **Intent:** Validate all rendered XHTML/XML documents, links, and footnotes, optimize surviving images per `DeviceProfile`, pack the `.epub` zip, and expose the unified CLI.
- **Logic:**
  1. Build `OPS/titlepage.xhtml`, `OPS/TOC.xhtml` (EPUB 3 nested nav), `OPS/toc.ncx` (EPUB 2 navMap), `OPS/package.opf` (with `dcterms:modified`, `dc:language`, manifest, spine, guide), and `META-INF/container.xml`.
  2. Run every spine XHTML, `titlepage.xhtml`, and `TOC.xhtml` through `[XHT-GATE]` (`ensure_xhtml`) and every package XML through `ensure_xml`.
  3. Run post-render link & content integrity checks across all gated spines:
     - Every internal `href="doc#id"` or `href="#id"` resolves to an existing block element `id` in the target spine.
     - Every `epub:type="footnote"` `id` is referenced by at least one `noteref`.
     - Zero newly introduced duplicated prose paragraphs (length `>= 50` occurring more times than in `BookIR`).
     - Abort without writing `.epub` if any check fails.
  4. Optimize only referenced images according to `DeviceProfile` (`max_img_width`, `max_img_height`, `grayscale_images`) and pack the zip with uncompressed `mimetype` first, followed by XML/XHTML, `OPS/css/style.css`, and `OPS/images/*`.
  5. Update `main.py` CLI to orchestrate `PDF-IR` → `EPUB` with flags: `--profile xteink-x4|standard`, `--ocr-backend auto|mlx|llamacpp|transformers|none`, `--unicode-sup`, `--force-ocr`, `--no-ocr`, `--from-ir`, `--export-md`, `--max-pages`, `--start-page`, `--non-interactive`.
- **Constraint:** Never write a partial `.epub` on failure (write to `.epub.tmp` and atomically rename on full gate pass); preserve backward-compatible `python main.py <pdf_or_dir>` invocation.

## 3. Verification

### [EPUB-PROF]
```bash
. .venv/bin/activate && python -c "from modules.epub_profiles import get_profile, to_unicode_sup; p=get_profile('xteink-x4'); assert 'display: table' not in p.css_text and 'flex' not in p.css_text and 'visibility: hidden' not in p.css_text and 'text-indent: -1.6em' in p.css_text and p.max_img_width==480 and p.grayscale_images; assert to_unicode_sup(125)=='¹²⁵'; print('PASS')"
```
Expected: `PASS`.

### [EPUB-RENDER]
```bash
. .venv/bin/activate && python -c "from modules.book_ir import BookIR, Metadata, Section, StanzaBlock, VerseLine, TextRun, FootnoteDef, TocNode; from modules.epub_profiles import get_profile; from modules.epub_render import render_book_spines; from modules.xhtml_gate import find_xhtml_errors; ir=BookIR(1, Metadata('İlyada','Homeros','tr'), [TocNode('I. Bölüm',1,'ch-001')], [Section('ch-001','I. Bölüm','',1,'verse',[StanzaBlock([VerseLine(None,[TextRun('Söyle tanrıça,')]), VerseLine(5,[TextRun('Buyruğu yerine'), TextRun('', footnote_ref='fn-1-1')])])],[FootnoteDef('fn-1-1','1',[TextRun('Zeus notu.')])])], []); spines, toc_links = render_book_spines(ir, get_profile('xteink-x4')); verse_doc=next(s for s in spines if 'Buyruğu yerine' in s.xhtml); assert find_xhtml_errors(verse_doc.xhtml)==[] and '<sup class=\"vn\">5</sup>' in verse_doc.xhtml and '<aside class=\"footnote\" epub:type=\"footnote\" id=\"fn-1-1\">' in verse_doc.xhtml and '<span id=' not in verse_doc.xhtml; spines_u,_=render_book_spines(ir, get_profile('xteink-x4', unicode_sup=True)); vu=next(s for s in spines_u if 'Buyruğu yerine' in s.xhtml); assert '⁵&#160;Buyruğu' in vu.xhtml or '⁵\u00a0Buyruğu' in vu.xhtml; print('PASS')"
```
Expected: `PASS`.

### [EPUB-PACK]
```bash
. .venv/bin/activate && python -c "import tempfile, zipfile; from pathlib import Path; from modules.book_ir import BookIR, Metadata, Section, StanzaBlock, VerseLine, TextRun, FootnoteDef, TocNode; from modules.epub_profiles import get_profile; from modules.epub_pack import build_epub_from_ir; ir=BookIR(1, Metadata('İlyada','Homeros','tr'), [TocNode('I. Bölüm',1,'ch-001')], [Section('ch-001','I. Bölüm','',1,'verse',[StanzaBlock([VerseLine(5,[TextRun('Buyruğu'), TextRun('', footnote_ref='fn-1-1')])])],[FootnoteDef('fn-1-1','1',[TextRun('Not.')])])], []); out=Path(tempfile.mkdtemp())/'out.epub'; build_epub_from_ir(ir, out, get_profile('xteink-x4')); zf=zipfile.ZipFile(out); assert zf.namelist()[0]=='mimetype' and 'OPS/TOC.xhtml' in zf.namelist() and 'OPS/toc.ncx' in zf.namelist(); print('PASS')"
```
Expected: `PASS`.
