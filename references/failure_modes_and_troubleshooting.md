# Catalog of Real-World Failure Modes & Recovery Playbooks

Distilled from systematic failure analyses of baseline LLM Agents and general reference management tools on academic manuscripts.

---

## FM-01: Cascading Renumbering Drift After Insert / Delete / Section Reorder
- **Baseline Failure**: Editing a 30–80 reference manuscript directly in LLM text generation causes skipped numbers (`[14]` -> `[16]`), out-of-order first appearance (`[3]` before `[2]`), forgotten updates inside Markdown tables, figure captions, or footnotes, and broken range compression (`[2, 3, 4]` left uncompressed).
- **Mechanical Defense**: `citation_sync.py` maps every occurrence across ALL zones (`body`, `table`, `figure_caption`, `table_caption`, `footnote`, `appendix`) to immutable canonical `REF_XXXX` IDs, computes topological appearance order AFTER applying `section_reorder`, and rewrites text + bibliography atomically. Gate `G05` mathematically enforces `1..M` continuity and strict monotonic first appearance.

## FM-02: Silent Over-Merge of Homonymous Authors (`Zhang et al., 2023a` vs `2023b`)
- **Baseline Failure**: Naive deduplicators or LLM summaries collapse two distinct papers published by the same lab in the same year because author list, year, and domain keywords look similar.
- **Mechanical Defense**: `dedup_engine.py` enforces two hard barriers (`do_not_merge_conflicting_doi` and `do_not_merge_distinct_work` when `title_sim < 0.55` on same-author same-year papers), plus transitive barrier protection in Union-Find clustering. Author-year styles then assign deterministic `2023a`/`2023b` suffixes synced between text and bibliography.

## FM-03: Preprint & Bilingual Duplicate Fragmentation
- **Baseline Failure**: A manuscript cites an arXiv preprint `[2]` from one database and its published NeurIPS/Nature version `[15]` from another, or mixes a CNKI Chinese record with an English RIS export of the same journal paper — creating duplicate numbered bibliography items!
- **Mechanical Defense**: Tier 3A detects preprint-to-published pairs (`arXiv`/`bioRxiv`/`medRxiv`/`SSRN` vs published venue), promotes the published record as canonical while retaining `arxiv_id` in `alternate_ids`, and maps BOTH old citation keys onto ONE `ref_uid`. Tier 3B uses built-in Chinese-surname Pinyin alignment (`resources/doc_type_map.json`) + DOI/volume/page matching to unify CN/EN bilingual duplicates cleanly.

## FM-04: Mixed-Language GB/T 7714—2015 Formatting Drift
- **Baseline Failure**: LLMs omit `[J]`/`[C]//`/`[M]`/`[EB/OL]` type indicators, mix `et al.` onto Chinese authors or `等` onto English authors, forget ALL-CAPS Western surnames (`VASWANI A`), or leave broken `2023, 45(): .` punctuation when optional fields are missing.
- **Mechanical Defense**: `style_formatter.py` reads declarative rules from `resources/style_rules.json` and runs `lint_formatted_entry()` on every output entry; Gate `G07` requires zero lint defects while Gate `G08` ensures missing required fields are reported honestly in `material_gaps` rather than invented.

## FM-05: Word `.docx` Split-Run XML Corruption
- **Baseline Failure**: Microsoft Word routinely splits a single citation `[1,2]` across multiple XML `<w:r>` runs (e.g., `<w:r>[</w:r><w:r>1</w:r><w:r>,2]</w:r>`). Naive regex replacement over individual `<w:t>` nodes misses the citation completely or breaks XML structure.
- **Mechanical Defense**: `manuscript_io.py` coalesces full paragraph `<w:t>` text across runs for exact citation extraction, rewrites paragraphs preserving `<w:pPr>`, base `<w:rPr>`, tables, footnotes, and native `<w:vertAlign w:val="superscript"/>` superscript runs, and Gate `G11` validates ZIP + `word/document.xml` round-trip parsability.

## FM-06: Paragraph-End Citation Dumping & Misplaced Caption Citations
- **Baseline Failure**: Baseline agents append `[1-4]` at the end of a paragraph whose final sentence states `"In this paper, we propose..."`, leaving earlier benchmark claims uncited.
- **Mechanical Defense**: `analyze-manuscript` flags `paragraph_end_citation_dump`, `citation_on_self_work_sentence`, and `caption_citation_verify`, and `citation_sync.py` supports 1-to-many `relocations[].targets` to split clustered citations cleanly onto each exact claim-bearing sentence.

## FM-07: Fabricated DOIs, Metadata Mismatches & Hallucinated Claim Support
- **Baseline Failure**: Baseline agents "fill in" missing DOIs from memory, overlook a year mismatch between `.bib` and actual PDF, or declare a claim `supported` even when the manuscript states `98.5%` and the cited paper reports `84.2%`.
- **Mechanical Defense**: `verify_and_audit.py` validates DOI syntax & placeholder patterns, cross-checks metadata against local PDF/XML full texts, flags numeric discrepancies as `contradicted`, marks title-only entries `unverifiable_no_fulltext`, and mechanically blocks any Agent-supplied quote that is not a verbatim substring of the real source text.

## FM-08: Corrupted Export Files & Missing Inputs
- **Baseline Failure**: One unclosed brace in a 100-entry `.bib` file or a missing `ER  -` terminator in `.ris` crashes the entire workflow, or missing input causes an LLM to hallucinate a synthetic bibliography.
- **Mechanical Defense**: Every parser in `bib_io.py` catches malformed records per-entry with exact file + line numbers in `anomalies_and_failures` while preserving all valid records. Missing core inputs trigger the honest failure branch (`status: "failed"`, exit code `2`) with zero fabricated content.
