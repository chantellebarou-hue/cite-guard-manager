# `cite-guard-manager` (v2.0) — Verifiable Academic Reference & Citation Management Skill

> **Topic**: `写作04｜参考文献与引用管理` (*学术写作：完成产物，也保留来源*)  
> **Repository**: https://github.com/chantellebarou-hue/cite-guard-manager  
> **Runtime**: Pure Python 3.9+ Standard Library (zero mandatory third-party dependencies; Harbor `/skills/weekly-skill` ready)

---

## 1. Overview & Key Innovations (v2.0)

`cite-guard-manager` solves the four high-frequency failure modes of both baseline LLM Agents and standalone reference managers across real scientific manuscripts and messy multi-database libraries:

| Core Pillar | Baseline LLM / Tool Failure Mode | `cite-guard-manager` v2.0 Solution |
|-|-|-|
| **挂得对** (Placement) | Dumps `[1-5]` lazily at paragraph end (even on author-own-result sentences); misses uncited quantitative claims; misplaces caption citations. | Sentence-level claim analyzer (`manuscript_io.py`) detects paragraph-end dumps, self-work citations, caption cites, and uncited claim candidates; executes atomic sentence/clause placements, `replace_refs`, `append_refs`, and 1-to-many dump splitting. |
| **编得顺** (Renumbering) | Drops/skips numbers after section reorder or deletion; misses tables/captions/footnotes; destroys Word bold/italic runs or breaks Word split runs (`<w:r>[</w:r><w:r>1,2]</w:r>`); breaks compilable LaTeX `\cite{}`. | Deterministic citation graph (`citation_sync.py`) supports `[1]`, `［1］`, `¹⁻³`, bare Word superscript numbers, `\cite{}`/`\citep{}`/`\citet{}`, CN/EN author-year with 2nd-author disambiguation, **in-place OOXML `.docx` span surgery** preserving untouched bold/italic/math runs + native superscripts, and **compilable LaTeX `\cite{key}` + `\bibitem{key}`** preservation. |
| **收得净** (Deduplication) | Misses arXiv-vs-published upgrades and CN/EN bilingual duplicates across BibTeX/RIS/EndNote/CNKI; or over-merges distinct same-author same-year papers (`Zhang 2023a/b`). | 3-tier explainable deduplication (`dedup_engine.py`) with 150+ CN single/compound-surname Pinyin alignment, bilingual journal mapping, preprint-to-published precedence, zero-hallucination local full-text metadata enrichment, and hard conflicting-DOI / transitive anti-overmerge barriers. |
| **对得上** (Verification) | Fabricates missing DOIs/pages; overlooks year/DOI mismatches vs PDFs; rubber-stamps contradicted numerical claims or hallucinates quotes. | `--online auto` fast 2s Crossref probe (instant honest offline fallback when air-gapped) + local PDF/XML/JSON concordance + numeric contradiction detection + **programmatic verbatim-quote guard** + 14-point Harbor validation gate + end-to-end `citation_traceability_matrix.md`. |

### Three First-Class Execution Modes & 2-Command Fast Path
- **`manuscript_and_library`**: Full sync of Markdown / `.docx` / `.tex` / `.txt` / `.pdf` manuscripts with heterogeneous libraries + embedded references.
- **`library_only`**: Standalone deduplication, enrichment, style formatting, 4-format export, and verification when no manuscript is supplied.
- **`draft_from_sources`**: Draft cited academic prose using `[REF_0001]` anchors -> `apply --draft /app/work/draft.md` auto-numbers, formats, verifies, and audits every claim sentence.
- **Efficiency**: `prepare` -> 1-turn semantic review of compact `<3k`-token `/app/work/agent_review_brief.md` -> `apply` completes the full workflow in **3–5 tool calls** (vs 12–20 fragmented steps).

---

## 2. Package Structure (`22` Pure UTF-8 Text Files, Zero Binaries)

```text
cite-guard-manager/
├── SKILL.md                                   # DeepSeek Harness v2.0 entrypoint (3-step prepare/apply workflow)
├── README.md                                  # Architecture, formats, quickstart & limitations
├── LICENSE                                    # MIT License
├── GITHUB_URL.txt                             # Public repository URL
├── metadata.json                              # Machine-readable Skill manifest
├── requirements.txt                           # Zero core deps + optional LibreOffice/pdftoppm/xelatex/pypdf
├── scripts/
│   ├── citeguard.py                           # Unified CLI (prepare, apply, granular commands & selftest)
│   ├── common.py                              # Normalization, DOI/arXiv/author/header extractors, PDF helper
│   ├── bib_io.py                              # 10-format ingestor + local evidence loader + 4-format exporter
│   ├── dedup_engine.py                        # 3-tier explainable dedup + transitive anti-overmerge barriers
│   ├── style_formatter.py                     # 7 citation styles + GB/T 7714 full doc types + mixed-lang linter
│   ├── manuscript_io.py                       # .md/.txt/.tex/.docx/.pdf parser, OOXML in-place surgery & previews
│   ├── citation_sync.py                       # Atomic placement, renumbering, LaTeX/DOCX/library_only sync & diff
│   └── verify_and_audit.py                    # --online auto Crossref + local enrichment + quote guard + 14-pt gate
├── resources/
│   ├── style_rules.json                       # Declarative formatting rules for 7 academic styles
│   ├── doc_type_map.json                      # Cross-format type codes, 150+ CN surname Pinyin & bilingual journals
│   └── dedup_rules.json                       # Dedup thresholds, preprint registries & precedence weights
├── schemas/
│   └── result_schema.json                     # Formal JSON Schema for result.json
├── references/
│   ├── style_and_dedup_guide.md               # GB/T 7714 / APA 7 / IEEE & dedup decision spec
│   ├── placement_and_verification_guide.md    # Claim placement & source/entailment verification rubric
│   └── failure_modes_and_troubleshooting.md   # Real baseline failure catalog & recovery playbooks
└── examples/
    └── minimal_example.md                     # Illustrative runnable walkthrough (explicitly labeled example)
```

---

## 3. Supported Formats & Academic Standards

- **Input Bibliography Formats (10)**: BibTeX (`.bib`, brace/quote parser + `@string` macros), RIS (`.ris`), EndNote Tagged (`.enw`), CNKI RefWorks & NoteExpress (`.txt`), PubMed NBIB (`.nbib` / `.medline`), CSL-JSON & generic JSON (`.json`), CSV / TSV (`.csv` / `.tsv`), JATS & EndNote XML (`.xml`), inline `case.json` / `corpus-manifest.json` records, and embedded manuscript reference lists.
- **Export Formats (4 + Markdown + Optional `.docx`)**: `.bib`, `.ris`, `.enw`, `.csl.json`, standalone formatted `.md`, and optional pure-stdlib `.docx`.
- **Manuscript Formats (5)**: Markdown (`.md`), Word OOXML (`.docx`, pure stdlib with in-place run surgery), LaTeX (`.tex`, compilable `\cite{}` preservation), Plain Text (`.txt`), and read-only PDF (`.pdf` -> editable Markdown companion).
- **Citation Styles (7)**: `gbt7714_numeric`, `gbt7714_author_year`, `apa7`, `ieee`, `vancouver`, `nature`, `chicago_author_date`.

---

## 4. Quickstart & Self-Verification

```bash
# 1. Built-in zero-dependency self-test (tests prepare/apply AND library_only modes)
python3 -B scripts/citeguard.py selftest

# 2. Fast 2-command execution on any case directory
python3 -B scripts/citeguard.py prepare --input /input --work /app/work --output /app/output --online auto
# -> Review /app/work/agent_review_brief.md & write /app/work/agent_decisions.json
python3 -B scripts/citeguard.py apply --work /app/work --output /app/output --decisions /app/work/agent_decisions.json
```

---

## 5. Honest Boundaries & Reusability

1. **Air-Gapped Containers**: `--online auto` runs a single 2s probe; when blocked, it immediately switches to offline verification and records `offline_network_blocked` in `material_gaps` — never faking online checks.
2. **Zero Fabrication**: Missing required fields are enriched ONLY from verified duplicate records or matched local full-text files in `/input/`; otherwise explicitly listed in `material_gaps`. Title-only references are marked `unverifiable_no_fulltext`.
3. **3-Way Boundary Reporting**: `verification_report.md` and `result.json` cleanly separate `material_missing` (`材料缺失`), `unable_to_judge` (`无法判断与人工确认`), and `runtime_failure` (`运行与解析异常`).
4. **Decoupled Declarative Rules**: Researchers can extend citation styles (`resources/style_rules.json`), bilingual journals / Pinyin surnames (`resources/doc_type_map.json`), or deduplication thresholds (`resources/dedup_rules.json`) without touching Python code.
