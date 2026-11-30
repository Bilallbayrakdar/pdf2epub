# Verse Line-Numbering, TOC-less Chapters, Manzum Footnotes & Glyph Validation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate foreign OCR diacritics (`Ä`), extract bottom-of-page footnotes inside `manzum` (verse) chapters, synthesize multi-spine chapter navigation and strip repeating running headers on TOC-less books, and unwrap/relocate right-margin verse line numbers (`<table>` rows and end-of-page counter dumps) via PDF `y`-geometry and Markdown fallbacks.

**Architecture:** Four self-contained pipeline upgrades across `[PDF-MD]` and `[MD-EPUB]`: (1) neighbor-clamped vertical crop padding and Turkish-alphabet validation in `modules/glyph_repair.py` (`[PDF-MD-GLYPH]`), (2) frequency-based running-header detection and TOC-less structural chapter anchoring in `modules/contents_toc.py` + `modules/structure_norm.py` (`[MD-EPUB-TOC]`, `[MD-EPUB-HEAD]`), (3) 2-column verse-table unwrapping, `manzum`-aware PDF footnote alignment/recovery, thousands-separator/verse-counter callout guards, and PDF `y`-aligned right-margin counter relocation in `modules/structure_norm.py` + `modules/verse_lineno.py` + `modules/mark2epub.py` (`[PDF-MD-FOOT]`, `[MD-EPUB-VERSE]`, `[MD-EPUB-CHAP]`), and (4) anchor registration plus 4-book end-to-end verification (`Argonautika`, `Odysseia`, `Kahramanlar`, `Troya`).

**Tech Stack:** Python 3.13 (`.venv`), `pypdfium2`, `onnxruntime`, `python-markdown`, `regex`, `lxml`, `Pillow`.

**Spec:**
- `project_specs/pdf_md/SPEC.md` (`[PDF-MD-GLYPH]`, `[PDF-MD-FOOT]`, `[PDF-MD-CONV]`)
- `project_specs/md_epub/SPEC.md` (`[MD-EPUB-TOC]`, `[MD-EPUB-HEAD]`, `[MD-EPUB-VERSE]`, `[MD-EPUB-CHAP]`)

## Global Constraints

- Always activate `.venv` before running Python (`. .venv/bin/activate && python ...`); `pytest` and `mcp` are not installed in `.venv` — run deterministic inline `python -c "..."` checks and `ruff check --select E9,F`.
- Zero new third-party dependencies (`requirements.txt` unchanged).
- Zero book-specific title/author literals in production code (`modules/`, `main.py`).
- All Markdown transformations (`normalize_footnotes_and_breaks`, `link_contents`, `normalize_heading_hierarchy`, `format_verse_line_numbers`, `unwrap_verse_counter_tables`) must remain idempotent and work both with `pdf_path` and in Markdown-only (`pdf_path=None`) mode.
- Remove any temporary test files immediately after verification; never stage or commit anything under `data/`.
- Every generated `.epub` must pass `xhtml_gate` (`0` XML/XHTML errors) and `verify_no_prose_duplication`.

## Review Focus

1. **Stale `/tmp/glyph_repair_ocr.json` cache poisoning (`HASAN ÄLİ`):** If cache keys ignore `crop_box` or reuse cached strings containing foreign pan-Latin letters (`Ä`), updated crop padding is bypassed. Pin in Task 1 by keying on rounded `crop_box` and rejecting cached strings failing `_valid_ocr_chars`.
2. **Genuine data/TOC Markdown tables vs. 2-column verse-counter tables:** Unwrapping `[verse | counter]` tables must NOT unwrap printed `İçindekiler` tables (`| Bölüm | 15 |`) or multi-column prose tables. Pin in Task 3 by requiring empty-cell interleaving (`>= 50%` of rows have blank col 2 while non-empty col 2 cells form an ascending periodic counter sequence such as `step=5`).
3. **Thousands-separated numbers (`1.200-1.500`) and line-leading verse counters (`15 Kral`, `20 inşa`) vs. inline footnote callouts (`Pelias'ın2`, `Tritonialı15`):** Footnote callout insertion must never split `1.200` into `[^fn-1].200` and must never eat line-leading `manzum` counters (`15 `, `20 `) as footnotes. Pin in Task 3 unit tests.
4. **Single-chapter or short TOC-less snippets (`get_chapter_XML` tests like `# T\n\nParagraph`):** TOC-less chapter synthesis must only emit `{: #ch-NNN}` anchors when `>= 2` structural body chapters exist, leaving 1-heading snippets untouched. Pin in Task 2 unit tests.
5. **Bracketed Greek etymology glosses (`[Ἀρκτοῦρος]`) vs. intraword mixed-script OCR errors (`taşıτken`):** Glyph validation must allow pure Greek tokens inside `[...]`/`(...)` citations while rejecting tokens mixing Latin/Turkish letters with Greek letters or pan-Latin umlauts (`Ä`, `å`, `ð`). Pin in Task 1 unit tests.

---

### Task 1: Implement `[PDF-MD-GLYPH]` neighbor-clamped crop padding and Turkish alphabet validation

**Files:**
- Modify: `modules/glyph_repair.py`

**Interfaces:**
- Consumes: `pdf_path: str | Path`, `markdown: str`
- Produces:
  - `repair_markdown(pdf_path, markdown) -> tuple[str, RepairReport]`
  - `_has_foreign_letters(text: str) -> bool` (True when any word mixes Latin+Greek letters or contains pan-Latin diacritics outside `[A-Za-zÇĞİÖŞÜçğıöşüİıÂâÊêÎîÔôÛû]`)

- [ ] **Step 1: Write the failing test**

Run:
```bash
. .venv/bin/activate && python -c "
from modules.glyph_repair import _splice_markdown, _scan_pdf, LineJob
j_bad = LineJob('HASAN Ali YÜCEL KLASİKLER DİZİSİ ', 'HASAN Ali YÜCEL KLASİKLER DİZİSİ', 3, (0.0,0.0,10.0,10.0), 28, True, frozenset())
out1, ap1, _ = _splice_markdown('# HASAN ÂLİ YÜCEL KLASİKLER DİZİSİ\n', [j_bad], ['HASAN ÄLİ YÜCEL KLASİKLER DİZİSİ'])
assert 'Ä' not in out1 and 'HASAN ÂLİ YÜCEL' in out1, out1
out2, ap2, _ = _splice_markdown('Sıvı atıkları dışarı taşıirken Kirke geldi.\n', [LineJob('taşıirken','taşıirken',1,(0,0,5,5),9,False,frozenset({'taşıirken'}))], ['taşıτken'])
assert 'τ' not in out2, out2
out3, ap3, _ = _splice_markdown('# HASAN ÄLİ YÜCEL KLASİKLER DİZİSİ\n', [j_bad], ['HASAN ÂLİ YÜCEL KLASİKLER DİZİSİ'])
assert 'HASAN ÂLİ YÜCEL KLASİKLER DİZİSİ' in out3, out3
print('PASS')
"
```

- [ ] **Step 2: Run test to verify it fails**

Expected: `AssertionError` (`out1` becomes `'# HASAN ÄLİ YÜCEL KLASİKLER DİZİSİ\n'` because `_valid_line_ocr` accepts `'Ä'`).

- [ ] **Step 3: Implement `[PDF-MD-GLYPH]` in `modules/glyph_repair.py`**

1. Wrap `modules/glyph_repair.py` core logic with `# @start PDF-MD-GLYPH` / `# @end PDF-MD-GLYPH`.
2. Add `_TR_LATIN_CHAR = re.compile(r"[A-Za-zÇĞİÖŞÜçğıöşüİıÂâÊêÎîÔôÛû]")`, `_GREEK_CHAR = re.compile(r"[\u0370-\u03ff\u1f00-\u1fff]")`, and `_has_foreign_letters(text: str) -> bool`:
   - For each whitespace-delimited token stripped of punctuation/brackets, inspect all `ch` where `ch.isalpha()`:
   - If the token contains only Greek characters (`all(_GREEK_CHAR.match(c) for c in letters)`), allow it (e.g., `[Ἀρκτοῦρος]`).
   - Otherwise, if ANY `c` in `letters` does NOT match `_TR_LATIN_CHAR` (catching `Ä`, `ä`, `å`, `ð`, `ß`, `ø`, or mixed Latin+Greek `taşıτken`), return `True`.
3. Update `_norm_ocr(text)`: keep `</?br>` strip ONLY — do **not** strip `Â` on uppercase headings, and keep lowercase `â`/`î` intact when source already uses circumflex or allow both cleanly. (Keep `text.replace("â", "a").replace("î", "i")` for lowercase word matching if needed, leaving uppercase `Â`/`Î`/`Û` intact!).
4. In `_needs_surya`, `_valid_line_ocr`, and `_ok`: reject (return `True` in `_needs_surya`, `False` in `_valid_line_ocr` and `_ok`) whenever `_has_foreign_letters(...)` is `True`.
5. In `_scan_pdf_open(pdf)`:
   - Record `(y0, y1)` for all non-empty lines per page `pi`.
   - For each flagged line on page `pi`, compute `gap_above = min((other_y0 - y1 for other_y0, other_y1 in page_y_spans[pi] if other_y0 >= y1 - 0.5), default=10.0)` and `gap_below = min((y0 - other_y1 for other_y0, other_y1 in page_y_spans[pi] if other_y1 <= y0 + 0.5), default=10.0)` (note PDF coordinates have `y` increasing upward: `top = y1`, `bottom = y0`! Verify `crop` tuple order `(left, bottom_crop, right_crop, top_crop)` in `pypdfium2`: `page.render(crop=(left, bottom, right, top))` subtracts margins from `(left, bottom, right, top)` of page `(0, 0, W, H)` — specifically `crop = (max(0.0, x0 - pad_x), max(0.0, y0 - pad_bot), max(0.0, W - (x1 + pad_x)), max(0.0, H - (y1 + pad_top)))` where `pad_x = 3.0`, `pad_top = max(1.5, min(4.0, 0.42 * gap_above))`, `pad_bot = max(1.5, min(3.5, 0.42 * gap_below))`!).
6. In `_recognize_jobs`:
   - Key cache by `hashlib.sha1(f"{j.raw}|{tuple(round(c, 1) for c in j.crop_box)}".encode()).hexdigest()`.
   - Ignore cached entries where `_has_foreign_letters(cache[k])` is `True` so stale `/tmp/glyph_repair_ocr.json` entries are re-recognized cleanly.
7. In `_replace_standalone_lines`: also match standalone headings/cells via Turkish/diacritic-folded skeleton when `body` in `md` was previously corrupted by an umlaut/OCR glitch (e.g. `# HASAN ÄLİ YÜCEL KLASİKLER DİZİSİ` matching `job.norm = 'HASAN Ali YÜCEL KLASİKLER DİZİSİ'` when `_has_foreign_letters(body)` is `True`), replacing it with validated `line_map[key]`.

- [ ] **Step 4: Run test to verify it passes**

Run the Step 1 test + verify `argonautika.pdf` p. 3 job produces `'HASAN ÂLİ YÜCEL KLASİKLER DİZİSİ'`:
```bash
. .venv/bin/activate && python -c "
from modules.glyph_repair import _scan_pdf, _recognize_jobs, _splice_markdown, LineJob
jobs = [j for j in _scan_pdf('data/argonautika.pdf') if j.page_idx == 3 and 'HASAN' in j.norm]
assert len(jobs) == 1
ocrs = _recognize_jobs('data/argonautika.pdf', jobs)
assert ocrs == ['HASAN ÂLİ YÜCEL KLASİKLER DİZİSİ'], ocrs
out, ap, _ = _splice_markdown('# HASAN ÄLİ YÜCEL KLASİKLER DİZİSİ\n', jobs, ocrs)
assert out == '# HASAN ÂLİ YÜCEL KLASİKLER DİZİSİ\n', out
print('PASS')
"
```
Expected: `PASS`.

- [ ] **Step 5: Commit**

```bash
git add modules/glyph_repair.py
git commit -m "Clamp glyph_repair vertical line crops and reject foreign OCR diacritics"
```

---

### Task 2: Implement `[MD-EPUB-TOC]` TOC-less chapter synthesis and `[MD-EPUB-HEAD]` general running-header stripping

**Files:**
- Modify: `modules/contents_toc.py`
- Modify: `modules/structure_norm.py`

**Interfaces:**
- Consumes: `markdown: str`, optional `pdf_path: Path | str | None = None`
- Produces:
  - `link_contents(markdown: str, pdf_path: Path | str | None = None) -> tuple[str, list[TocEntry]]` in `modules/contents_toc.py`
  - `normalize_heading_hierarchy(markdown_text: str, doc_hint: str = "") -> str` in `modules/structure_norm.py`

- [ ] **Step 1: Write the failing test**

Run:
```bash
. .venv/bin/activate && python -c "
from modules.contents_toc import link_contents
from modules.structure_norm import normalize_heading_hierarchy

tl = '''# RODOSLU APOLLONIOS

# ARGONAUTIKA

ISBN 978-605-295-639-7
Sertifika No: 40077

# RODOSLU APOLLONIOS

# ARGONAUTIKA

# Altın Post ve Argonotlar Efsanesi

Giriş paragrafı tamamlandı.

# Argonautika

Destan hakkında açıklama.

# **ARGONAUTİKA**

![](_page_14_Picture_0.jpeg)

# I. Kitap

Phoibos senden başlayarak anlatacağım,

# Rodoslu Apollonios

devam eden dizeler burada

# Argoııautika

sürüp gidiyor.

# II. Kitap

İkinci kitap dizeleri

#### Rodoslu Apollonios

devam ediyor.

# Hasan Âli Yücel Klasikler Dizisi

1. Birinci eser
'''
out, entries = link_contents(tl)
norm = normalize_heading_hierarchy(out, doc_hint='argonautika.md')
assert [e.title for e in entries] == [
    'Altın Post ve Argonotlar Efsanesi',
    'I. Kitap',
    'II. Kitap',
    'Hasan Âli Yücel Klasikler Dizisi',
], [e.title for e in entries]
assert '## Argonautika' in norm, norm
assert 'Rodoslu Apollonios' not in norm.split('# I. Kitap', 1)[1], norm
assert 'Argoııautika' not in norm, norm
single_out, single_ent = link_contents('# T\n\nKısa metin.\n')
assert single_ent == [] and '{: #ch-' not in single_out
print('PASS')
"
```

- [ ] **Step 2: Run test to verify it fails**

Expected: `AssertionError` (`entries` is `[]`).

- [ ] **Step 3: Implement TOC-less chapter synthesis & general running-header stripping**

1. In `modules/contents_toc.py`:
   - Add optional `pdf_path: Path | str | None = None` parameter to `link_contents(markdown: str, pdf_path: Path | str | None = None = None)`.
   - When `start is None`:
     - If `{: #ch-` is already in `markdown`, parse existing `{: #ch-\d+}` headings into `TocEntry` items and return `(markdown, entries)` idempotently.
     - Otherwise call `_synthesize_tocless_chapters(lines, markdown, pdf_path)`:
       - Collect repeating running-header keys:
         - Cluster all heading `_key(clean_txt)` values across `lines` by fuzzy similarity (`SequenceMatcher >= 0.76`); any cluster with total count `>= 3` (excluding numbered chapter patterns `^[IVXLCDM\d]+\.\s*(?:Kitap|Bölüm|Kısım)\b`) is a running-header key.
         - If `pdf_path` exists, also scan page-top first non-empty lines (`>= 3` pages) and add their `_key`s to running-header keys.
         - Also collect frontmatter title/author heading keys from headings appearing above the imprint/copyright block (`ISBN\b`, `Sertifika No`, `\bBasım\b`, `©`, `Tüm yayın hakları`, `Tel\s*:`).
       - Locate `body_start`: first heading after the last imprint/copyright line and after any consecutive frontmatter half-title headings whose `_key` matches the frontmatter title/author keys (if no imprint block exists, `body_start = 0`).
       - Walk headings from `body_start`:
         - Numbered book/chapter headings (`_BOOK_CHAP_RE = re.compile(r"^(?:[IVXLCDM\d]+\.\s*(?:Kitap|Bölüm|Kısım|Sahne)|Kitap\s+[IVXLCDM\d]+|Bölüm\s+[IVXLCDM\d]+)\b", re.I)`) are always structural chapters!
         - If an ALL-CAPS book-title divider heading (`# **ARGONAUTİKA**`) sits immediately before a `_BOOK_CHAP_RE` heading with only blanks, horizontal rules, or `![](...)` images between them, drop the redundant text-only divider heading (keeping the image) or fold it so `# I. Kitap` starts cleanly.
         - For any other heading after `body_start` whose `_key` matches a running-header cluster (`SequenceMatcher >= 0.76`):
           - If it appears *before* the first `_BOOK_CHAP_RE` chapter, occurs right after terminal punctuation (`.!?:`), and is the first prose subheading of that key after `body_start` (like `# Argonautika` inside the `Sunuş` essay), demote it to `## <clean_txt>` so `normalize_heading_hierarchy` keeps it as an `<h2>` subsection of the introduction rather than a top-level spine or running header!
           - Otherwise (inside or after `_BOOK_CHAP_RE`, or preceded by non-terminal text / mid-verse), drop the running-header line!
         - Surviving `# ` (`lvl == 1`) headings from `body_start` onward become candidate structural chapters.
         - Only anchor when `len(chapter_cands) >= 2` (so single-heading test snippets like `# T\n\nParagraph` stay untouched!). Tag each with `{: #ch-{seq:03d}}` and return `(updated_md, entries)`.
2. In `modules/structure_norm.py` (`normalize_heading_hierarchy`):
   - Build `running_keys` from any unanchored heading fuzzy-key cluster occurring `>= 3` times across `lines` (excluding numbered items `^\d+\.` and `_BOLUM_RE`), plus `book_keys` from pre-anchor frontmatter headings.
   - Inside each chapter (`for k in range(cs + 1, ce)`), in addition to checking similarity against `chap_key`, drop `lines[k]` (`to_drop.add(k)`) when `sk` matches any `rk in running_keys` at `SequenceMatcher >= 0.76`, OR matches `bk in book_keys` (`SequenceMatcher >= 0.78`) when the chapter is a numbered book/chapter (`Kitap`/`Bölüm`) or the preceding non-empty line lacks terminal punctuation.

- [ ] **Step 4: Run test to verify it passes**

Run Step 1 test + `[MD-EPUB-TOC]` and `[MD-EPUB-HEAD]` spec verification commands:
```bash
. .venv/bin/activate && python -c "from pathlib import Path; from modules.contents_toc import link_contents; md=Path('data/Homeros Odysseia I\u0307s\u0327 Bankas\u0131 Yay\u0131nlar\u0131/Homeros Odysseia I\u0307s\u0327 Bankas\u0131 Yay\u0131nlar\u0131.md').read_text(); out,entries=link_contents(md); assert len(entries)>=30 and all(e.anchor for e in entries); print('PASS')"
```
Expected: `PASS`.

- [ ] **Step 5: Commit**

```bash
git add modules/contents_toc.py modules/structure_norm.py
git commit -m "Synthesize TOC-less chapter anchors and strip repeating running headers"
```

---

### Task 3: Implement `[PDF-MD-FOOT]`, `[MD-EPUB-VERSE]`, and `[MD-EPUB-CHAP]` verse-table unwrapping, `manzum` footnotes, and right-margin counter relocation

**Files:**
- Modify: `modules/structure_norm.py`
- Modify: `modules/verse_lineno.py`
- Modify: `modules/mark2epub.py`

**Interfaces:**
- Consumes: `markdown_text: str`, `pdf_path: Path | str | None = None`
- Produces:
  - `unwrap_verse_counter_tables(markdown_text: str) -> str` in `modules/structure_norm.py` (also imported in `modules/verse_lineno.py`)
  - `normalize_footnotes_and_breaks(markdown_text: str, pdf_path: Path | str | None = None) -> str` in `modules/structure_norm.py`
  - `format_verse_line_numbers(md: str, pdf_path: Path | str | None = None) -> str` in `modules/verse_lineno.py`

- [ ] **Step 1: Write the failing test**

Run:
```bash
. .venv/bin/activate && python -c "
from modules.structure_norm import normalize_footnotes_and_breaks, unwrap_verse_counter_tables
from modules.verse_lineno import format_verse_line_numbers

# 1. Thousands separator & manzum verse-counter protection in footnote callouts
s_fn = '''# I. Kitap {: #ch-001}

Tragedyaların 1.200-1.500 dizeden oluştuğu ve Pelias'ın1 emriyle

15 Kral delikanlıyı görünce ve Tritonialı15 Athena göndermişti onu.

<sup>1</sup>İlk dipnot açıklaması.

<sup>15</sup>On beşinci dipnot açıklaması.
'''
fn_out = normalize_footnotes_and_breaks(s_fn)
assert '1.200-1.500' in fn_out, fn_out
assert \"Pelias'ın[^fn-1]\" in fn_out, fn_out
assert '15 Kral delikanlıyı' in fn_out and 'Tritonialı[^fn-2] Athena' in fn_out, fn_out

# 2. 2-column verse-counter table unwrap vs TOC table preservation
toc_tbl = '| Bölüm Bir | 5 |\n|---|---|\n| Bölüm İki | 10 |\n'
assert unwrap_verse_counter_tables(toc_tbl) == toc_tbl
v_tbl = '| dize bir | |\n|---|---|\n| dize iki | |\n| dize üç | |\n| dize dört | 265 |\n| dize beş | |\n| dize altı | |\n| dize yedi | |\n| dize sekiz | |\n| dize dokuz | 270 |\n'
uv = unwrap_verse_counter_tables(v_tbl)
assert '|' not in uv and '265 dize dört' in uv and '270 dize dokuz' in uv, uv

# 3. Right-margin cluster dump + footnote callout safety in format_verse_line_numbers
v_md = '''# I. Kitap {: #ch-001}

Başlangıç dizesi[^fn-15], 5 ikinci dize. 10 üçüncü dize, 15 dördüncü dize, 20 beşinci dize.

| altıncı dize | |
|---|---|
| yedinci dize | 25 |
| sekizinci dize | |
| dokuzuncu dize | 30 |

Birinci cümle burada biter. İkinci cümle devam eder. Üçüncü cümle sonlanır. 35 40 45
'''
v_out = format_verse_line_numbers(v_md)
assert all(f'>{n}<' in v_out for n in (5,10,15,20,25,30,35,40,45)), v_out
assert '[^fn-15]' in v_out and '35 40 45' not in v_out, v_out
print('PASS')
"
```

- [ ] **Step 2: Run test to verify it fails**

Expected: `ImportError` (`cannot import name 'unwrap_verse_counter_tables'`) and assertions fail.

- [ ] **Step 3: Implement `[PDF-MD-FOOT]`, `[MD-EPUB-VERSE]`, and `[MD-EPUB-CHAP]`**

1. **`unwrap_verse_counter_tables(markdown_text: str) -> str` in `modules/structure_norm.py`:**
   - Match contiguous Markdown pipe-table blocks `(?:^[ \t]*\|.*\|[ \t]*\n?)+`.
   - Inspect non-separator rows: a table is a 2-column verse-counter table iff:
     - Every row has `<= 2` cells (`| col1 | col2 |`),
     - `len(data_rows) >= 4`,
     - At least `35%` of `data_rows` have an empty `col2` (distinguishing `[verse | sparse every-5th-line counter]` tables from TOC tables where virtually every row has a page number!),
     - Every non-empty `col2` matches an integer/OCR-digit counter `1..9999` (e.g. `265`, `1 045`) and the parsed counters are strictly ascending with differences divisible by a common step (`5` or `10`), while `col1` contains alphabetic verse text.
   - Unwrap matching tables into a single paragraph block joining rows with spaces, prefixing `<clean_counter> ` immediately before `col1` on rows with a non-empty `col2` (de-hyphenating trailing `word-` across consecutive rows). Leave all other tables untouched!
2. **Manzum footnote extraction & callout guards in `modules/structure_norm.py`:**
   - Call `unwrap_verse_counter_tables` right after masking fenced code blocks in `normalize_footnotes_and_breaks`.
   - In `_align_pdf_fn_zones(zones, blocks, manzum)`: do **NOT** skip `manzum` blocks when indexing/matching PDF footnote zones (`zones` already come strictly from below PDF horizontal footnote separator rules!). Lower multi-note span threshold slightly (`r >= 0.66`) and normalize OCR `1/ı/I/l` & `0/o/O` digits inside `_norm_nodig` so OCR-garbled footnote prefixes (`29 ... ıo Euripides...`) align cleanly.
   - For any remaining unaligned PDF `fn_zone` (e.g. short 1-line bottom footnotes omitted by `marker-pdf` such as `6 Samothrake...`, `20 Akhilleus...`, `30 Tanrı Dionysos.`): match `z.body_last` against surviving blocks via `_norm`; if a unique block matches and contains the zone's explicit footnote marker callout, synthesize the `note` anchored to that block!
   - Outside PDF zones (`fb_i` Markdown-only `<sup>` fallback), also allow explicit `<sup>\d+</sup> <Footnote sentence.>` blocks inside `manzum` ONLY when the block is a short prose explanation not containing periodic `5, 10, 15` counters (or when `marker` is NOT a multiple of `5` matching the surrounding verse progression).
   - In `_insert_callout_in_block(text, marker, fn_id, min_pos=0, in_manzum=False)`:
     - Reject any digit match immediately followed by `\.\d{3}\b` (thousands-separated numbers like `1.200` or `5.835`) or preceded by `\b\d+\.`!
     - When `in_manzum=True` and `marker.isdigit()` and `int(marker) % 5 == 0`: ONLY match `<sup>marker</sup>`, word-glued `word15` (`(?<=[A-Za-zÇĞİÖŞÜçğıöşü'’])15`), punctuation-attached `.15` / `, 15` (`(?<=[.,;!?])\s*15`), and NEVER match a whitespace-separated line-start or mid-clause standalone verse counter `15 CapitalWord` (`15 Kral`, `20 inşa`)!
3. **Right-margin counter relocation & chapter-scoped scanning in `modules/verse_lineno.py`:**
   - Update `format_verse_line_numbers(md: str, pdf_path: Path | str | None = None) -> str`:
     - First call `unwrap_verse_counter_tables(md)`.
     - Mask Markdown footnote definitions (`^\[\^[^\]]+\]:.*`) and inline footnote references (`\[\^[^\]]+\]`) with `\x00FNREF{i}\x00` placeholders before counter detection & sequence scanning, restoring them at the end so `[^fn-15]` is 100% invisible to regexes!
     - Partition `md` at `{: #(?:icindekiler|arka-kapak|ch-\d+)}` lines whenever chapter anchors exist in `md`; only fall back to `_SECTION_SPLIT` on unanchored inputs.
     - Generalize `_RUNNING_HDR` inside `_normalize_verse_body` to strip any unanchored `#{1,6}` heading line inside a `manzum` chapter that repeats or appears after verse counters have already started (`prev > 0`) unless it is an initial subtitle before the first verse line.
     - Add `_relocate_right_margin_dumps(body: str, step: int, pdf_path: Path | str | None) -> str`:
       - Detect runs of `>= 3` consecutive ascending multiples of `step` separated only by whitespace (including OCR-split hundreds/thousands like `1 45 1 50 1 55 1 60 165 1 70` or `1 1 90 1 1 95 1200 1 205`, parsed via `_DIGIT_OCR`!) clustered together at the end/middle of a paragraph.
       - When `pdf_path` is provided, scan PDF pages once (cached by resolved path) to extract `(right_margin_counter_int, matched_verse_line_prefix)` pairs where `x0 > 0.72 * W` and `|y_line - y_num| <= 5.0 pt`. For each counter `c` in the dumped cluster, locate `matched_verse_line_prefix` inside the paragraph via fuzzy normalized substring matching and insert ` {c} ` right before that line's start, removing the dumped cluster!
       - For any cluster (or individual counter in a cluster) without a PDF match (`pdf_path is None` fallback), remove the cluster and insert the `k` counters evenly across `k` proportional word/clause positions in the paragraph preceding the dump.
4. **Wire `pdf_path` in `modules/mark2epub.py`:**
   - In `_prepare_markdown`: pass `pdf_path=pdf_path` to `link_contents(markdown_data, pdf_path=pdf_path)`, and return `pdf_path` (or resolve `pdf_path = resolve_pdf_path(Path(work_dir), md_filename)` in `get_chapter_XML` and `render_markdown_spines`) so `format_verse_line_numbers(seg_md, pdf_path=pdf_path)` receives `pdf_path`!

- [ ] **Step 4: Run test to verify it passes**

Run Step 1 test + test on `data/argonautika/argonautika.md` with `pdf_path='data/argonautika.pdf'` verifying `I. Kitap`..`IV. Kitap` have zero `|` tables, zero dumped clusters (`40 45 50 55 60 65`), and monotonic `5, 10, 15...` `<span class="verse-ln">` counters!

- [ ] **Step 5: Commit**

```bash
git add modules/structure_norm.py modules/verse_lineno.py modules/mark2epub.py
git commit -m "Unwrap verse tables, extract manzum footnotes, and relocate right-margin counters"
```

---

### Task 4: Register anchors, rebuild `Argonautika`, regression-verify all 4 EPUBs, and run full `SPEC.md` suite

**Files:**
- Modify: `anchor_map/anchors.jsonl`
- Modify: `project_specs/pdf_md/SPEC.md` (already updated in planning; commit with anchors/plan)
- Modify: `project_specs/md_epub/SPEC.md` (already updated in planning; commit with anchors/plan)
- Modify: `project_specs/PLAN.md`

**Interfaces:**
- Consumes: Tasks 1–3 implementations
- Produces: Updated `anchor_map/anchors.jsonl` (sorted JSONL with `PDF-MD-GLYPH` and updated descriptions for `PDF-MD-FOOT`, `MD-EPUB-TOC`, `MD-EPUB-HEAD`, `MD-EPUB-VERSE`, `MD-EPUB-CHAP`), regenerated local `data/argonautika/argonautika.md` + `data/argonautika/argonautika.epub` (untracked under `data/`), and verified `15/15` `SPEC.md` checks.

- [ ] **Step 1: Update `anchor_map/anchors.jsonl` and verify anchor boundaries**

Verify every `@start ID` / `@end ID` pair across `modules/`, `main.py`, and `anchor_map/anchors.jsonl` matches 1-to-1 and is sorted by `id`.

- [ ] **Step 2: Refresh `data/argonautika/argonautika.md` & rebuild `data/argonautika/argonautika.epub`, plus regression-verify `Odysseia`, `Kahramanlar`, and `Troya`**

Run post-marker repair + normalization on `data/argonautika/argonautika.md` against `data/argonautika.pdf` and rebuild `data/argonautika/argonautika.epub` via `mark2epub.main(..., interactive=False)`:
- Assert `argonautika.epub` has `>= 6` chapter spines (`Altın Post ve Argonotlar Efsanesi`, `I. Kitap`, `II. Kitap`, `III. Kitap`, `IV. Kitap`, `Hasan Âli Yücel Klasikler Dizisi`), populated `TOC.xhtml`, `0` `<table>` elements inside `I.–IV. Kitap`, `>= 85` `<aside epub:type="footnote">` footnotes, `'Ä'` not in EPUB text, `'taşıτken'` not in EPUB text, `'1.200-1.500'` preserved, continuous monotonic `verse-ln` sequences in all 4 books (`I. Kitap` reaching `>= 1355`, `II. Kitap` `>= 1280`, `III. Kitap` `>= 1400`, `IV. Kitap` `>= 1775`), and `0` XHTML errors.
- Assert `Odysseia`, `Kahramanlar`, and `Troya` pass `render_markdown_spines` + `xhtml_gate` with zero regressions (`Odysseia`: `24` verse books & `>= 14` footnotes; `Kahramanlar`: `>= 320` footnotes; `Troya`: `>= 165` footnotes).

- [ ] **Step 3: Run full `15/15` `SPEC.md` verification suite and static gates**

Run:
```bash
. .venv/bin/activate && ruff check --select E9,F modules/ main.py anchor_map/ && python -m compileall -q modules/ main.py anchor_map/ && python -c '
import re, subprocess
from pathlib import Path
blocks = []
for spec in sorted(Path("project_specs").glob("*/SPEC.md")):
    ver = spec.read_text().split("## 3. Verification", 1)[1]
    for m in re.finditer(r"```bash\n(.*?)\n```", ver, re.S):
        blocks.append((spec.as_posix(), m.group(1).strip()))
for spec_path, cmd in blocks:
    res = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True)
    assert res.returncode == 0 and "PASS" in res.stdout, (spec_path, cmd, res.stdout, res.stderr)
print(f"SUITE GREEN: {len(blocks)}/{len(blocks)}")
'
```
Expected: `SUITE GREEN: 15/15`.

- [ ] **Step 4: Commit specs, plan, and anchors**

```bash
git add anchor_map/anchors.jsonl project_specs/pdf_md/SPEC.md project_specs/md_epub/SPEC.md project_specs/PLAN.md
git commit -m "Update specs, plan, and anchors for glyph validation, TOC-less chapters, and manzum layout"
```
