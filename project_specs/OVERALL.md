# PDF2EPUB

Converts PDF books (born-digital and ClearScan/scanned literary & verse texts such as *Iliad*, *Odyssey*, *Divine Comedy*) into full-fledged, device-profiled EPUB 3 + EPUB 2 archives via a structured page-level Document IR.

## Flow

1. **PDF-IR** classifies each PDF's text-layer fidelity, extracts 2D PDF geometry (physical lines, margin verse counters, superscript charboxes, footnote rules, running headers, TOC, figures), runs hardware-aware `MoganOCR-TR` page OCR when needed (MLX on Apple Silicon, CUDA, or `llama.cpp` GGUF on CPU with per-page resumable caching), aligns clean text onto 2D structure to build `book_ir.json`, and verifies OCR/verse/footnote integrity.
2. **EPUB** compiles `book_ir.json` into per-chapter XHTML spines, nested EPUB 3 + EPUB 2 TOCs, clickable in-book `İçindekiler`, block-anchored footnotes with backlinks, and hanging-indent small verse numbers tailored to a target device profile (`xteink-x4` or `standard`).
3. **XHT** validates and repairs every XHTML document (and strictly validates package XML) before writing the `.epub` archive.

## Namespaces

- `pdf_ir` — PDF classification, 2D layout, hardware-aware `MoganOCR-TR` OCR, geometry-aligned `BookIR` builder, and quality verification
- `epub_build` — Device-profiled (`xteink-x4` / `standard`) `BookIR`-to-EPUB 3 + EPUB 2 compiler, integrity gate, and CLI
- `xhtml_gate` — XHTML syntax detection and repair
- *(Legacy, retired upon cutover)* `pdf_md`, `md_epub` — previous `marker-pdf` + Markdown regex-patching pipeline
