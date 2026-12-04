---
name: cite-guard-manager
description: High-efficiency, verifiable academic reference and citation management Skill (v2.0) supporting manuscript+library sync, standalone library cleaning, and source-grounded drafting. Provides 2-command prepare/apply execution, claim-level placement & paragraph-dump splitting, pure-stdlib OOXML .docx in-place span surgery, compilable LaTeX preservation, 10-format bibliography ingestion with 3-tier explainable deduplication & anti-overmerge guardrails, 7 citation styles (GB/T 7714-2015, APA7, IEEE, Vancouver, Nature, Chicago), auto-probed Crossref/local full-text verification, verbatim-quote claim auditing, and a 14-point Harbor validation gate.
---

# Verifiable Academic Reference & Citation Manager (`cite-guard-manager` v2.0)

First read `/input/case.json` and `/input/task.md` verbatim to confirm `case_id`, target citation style, requested actions, and every exact `output_contract` key. **Actual input files, raw library snapshots, and provided source papers are the sole source of truth — NEVER invent DOIs, page numbers, volume/issue fields, authors, online checks, or verbatim quotes.**

---

## High-Efficiency 3-Step Workflow (Designed for DeepSeek Harness: 3–5 Tool Calls Total)

Resolve the Skill path once:
```bash
SKILL_DIR="$( [ -d /skills/weekly-skill ] && echo /skills/weekly-skill || echo /app/submission )"
CLI="$SKILL_DIR/scripts/citeguard.py"
```

### Step 1 — One-Shot Preparation (`prepare`, 1 command)

Runs `inspect` + early honest `partial` checkpoint (`/app/output/result.json`) + 10-format `ingest` (including inline `case.json`/`corpus-manifest.json` materials and embedded manuscript refs) + 3-tier explainable `dedup` + zero-hallucination local full-text metadata enrichment + claim-placement analysis + `--online auto` source verification (2-second Crossref probe with instant offline fallback), and generates a compact `<3k`-token decision brief at `/app/work/agent_review_brief.md`:

```bash
python3 -B "$CLI" prepare --input /input --work /app/work --output /app/output --online auto
```

- **Auto-detected Execution Modes**:
  1. `manuscript_and_library`: Manuscript (`.md`, `.docx`, `.tex`, `.txt`, `.pdf`) + library/embedded references.
  2. `library_only`: Standalone bibliography deduplication, format conversion, enrichment, and verification (NO manuscript required — completes with `status: "complete"`!).
  3. `draft_from_sources`: Source materials/library provided and `task.md` asks to draft/revise cited academic text -> write your grounded draft in `/app/work/draft.md` using canonical `[REF_0001]` anchors, then pass `--draft /app/work/draft.md` to `apply`!
- **Abort / Missing-Material Path**: If `prepare` exits with code `2` (no readable manuscript, library, or evidence materials exist in `/input/`), an honest `status: "failed"` report (`category: "material_missing"`) is already written to `/app/output/result.json`. Do NOT fabricate missing files.

### Step 2 — Semantic Adjudication & Unified Decision File (Read 1 Brief -> Write 1 JSON)

Read `/app/work/agent_review_brief.md` (plus `/input/task.md` & `/input/case.json` if not yet read) and write `/app/work/agent_decisions.json` resolving ALL semantic tasks in ONE turn:

1. **`dedup_overrides`** (only if Section 2 lists ambiguous CN/EN bilingual or conference-vs-journal pairs):
   - Merge ONLY when titles, authors, and venues prove identity (`merge_bilingual_semantic_confirmed`); otherwise explicitly block (`do_not_merge_distinct_edition`). NEVER merge distinct non-preprint DOIs or same-author same-year distinct papers (`Zhang 2023a` vs `2023b`).
2. **`edit_plan`** (for `manuscript_and_library` or `draft_from_sources`):
   - **Fix `挂得对` placement defects**: Split every `paragraph_end_citation_dump` onto the exact earlier claim-bearing sentences via `relocations[].targets`; move citations off author-own-work sentences (`"In this paper, we propose..."` / `"本文提出..."`); insert citations (`placements[]`) onto uncited external/quantitative claims using exact `sentence_id` and optional `anchor_substring`; replace mis-cited refs via `replace_refs` or add refs via `append_refs`.
   - **Handle `编得顺` structural ops**: Pass `section_reorder` if `task.md` requests reordering sections; pass `also_export_docx: true` if `task.md` requests an editable Word `.docx` deliverable from Markdown.
   - **LaTeX & DOCX preservation**: `.docx` uses **in-place OOXML run surgery** (preserving untouched bold/italic/math runs and native `<w:vertAlign w:val="superscript"/>` across body, tables, captions, and footnotes, even on split runs or bare superscript numbers). `.tex` with `\bibliography{}` or `\begin{thebibliography}` preserves compilable `\cite{key}` + synchronized `.bib` / `\bibitem` automatically (set `"flatten_latex_cite": true` only if literal text numbering is explicitly requested).
3. **`claim_judgments`** (for `对得上` — CRITICAL for cross-lingual CN-claim -> EN-paper pairs & paraphrased conclusions!):
   - For every cited sentence, compare the claim & its numbers against the real abstract/fulltext excerpt in `/app/work/agent_review_brief.md` (or `/app/work/evidence_docs.json`).
   - Assign an honest verdict: `supported`, `partially_supported`, `contradicted`, `irrelevant_mismatch`, `insufficient_evidence`, `unverifiable_no_fulltext`, or `suspected_hallucinated_reference`.
   - **Anti-Hallucination Quote Guard**: Every `verbatim_evidence_quote` MUST be an exact substring from the actual source text/abstract; fabricated quotes are automatically rejected by `apply`!
4. **`contract_overrides`**:
   - Inspect `Required output_contract Fields` in the brief. Standard semantic aliases (`deliverable_files`, `formatted_references`, `deduplication_report`, `source_verification`, `uncertainty`, `sources`, etc.) are populated automatically; put any case-specific extra keys from `case.json` in `contract_overrides` so zero required keys are empty!

Compact template for `/app/work/agent_decisions.json`:
```json
{
  "target_style": "gbt7714_numeric",
  "draft_path": null,
  "dedup_overrides": [
    {"pair": ["RAW_0003", "RAW_0008"], "decision": "merge_bilingual_semantic_confirmed", "rationale": "Exact CN/EN pair of the same 2023 journal article."}
  ],
  "edit_plan": {
    "section_reorder": null,
    "also_export_docx": false,
    "include_uncited_in_bib": false,
    "replace_refs": {"CIT_0004": ["REF_0006"]},
    "append_refs": {"CIT_0002": ["REF_0005"]},
    "delete_occurrences": [],
    "relocations": [
      {
        "occurrence_id": "CIT_0003",
        "reason": "Split paragraph-end dump off self-work sentence onto exact claim sentences.",
        "targets": [
          {"sentence_id": "S0002", "ref_uids": ["REF_0001"], "reason": "Benchmark metric from REF_0001."},
          {"sentence_id": "S0003", "ref_uids": ["REF_0004"], "reason": "Baseline method from REF_0004."}
        ]
      }
    ],
    "placements": [
      {"sentence_id": "S0006", "ref_uids": ["REF_0003"], "anchor_substring": null, "reason": "Uncited quantitative benchmark claim."}
    ]
  },
  "claim_judgments": [
    {
      "occurrence_id": "CIT_0001",
      "ref_uid": "REF_0001",
      "verdict": "supported",
      "evidence_locator": "library_abstract:RAW_0001",
      "verbatim_evidence_quote": "<exact verbatim substring from source>",
      "rationale": "Exact task and numeric match."
    }
  ],
  "contract_overrides": {}
}
```

### Step 3 — One-Shot Atomic Execution, Verification & Assembly (`apply`, 1 command)

```bash
python3 -B "$CLI" apply \
  --work /app/work \
  --output /app/output \
  --decisions /app/work/agent_decisions.json
```

Supported `--style` values (or `target_style` in JSON): `gbt7714_numeric`, `gbt7714_author_year`, `apa7`, `ieee`, `vancouver`, `nature`, `chicago_author_date`.

`apply` atomically writes to `/app/output/`:
- Editable synchronized manuscript (`<stem>_synced.md` / `.docx` / `.tex` / `.txt`) + optional companion `.docx`
- Real rendered PDF & PNG visual previews under `/app/output/previews/` when Office/LaTeX output exists and `soffice`/`xelatex`/`pdftoppm` are installed
- Standalone synchronized bibliography (`bibliography_<style>.md`) + lossless exports (`synchronized_library.bib`, `.ris`, `.enw`, `.csl.json`)
- Unified diff (`manuscript_diff.patch`) + end-to-end reviewer table (`citation_traceability_matrix.md`) + `verification_report.md` (with explicit 3-way boundary disclosure: `材料缺失` / `无法判断` / `运行异常`) + `citation_audit_table.csv`
- Complete `result.json` passing all **14 Harbor verification gates (`G01`–`G14`)**.

If `gate_passed` is `false`, inspect `failed_check_ids` (e.g., a rejected non-verbatim quote in `G10` or missing custom contract key in `G14`), patch `/app/work/agent_decisions.json`, and re-run `apply` once. If PDF/PNG previews were generated under `/app/output/previews/`, inspect them visually before finishing.

---

## Core Guarantees & Exception Matrix

| Condition | Category | Guaranteed Behavior (Zero Fabrication) |
|-|-|-|
| No manuscript, only library files | `library_only` mode | Cleanly deduplicates, verifies, formats, exports 4 formats & passes 14/14 gate (`complete`) |
| No draft, only source papers + writing prompt | `draft_from_sources` mode | Draft using `[REF_XXXX]` anchors -> `apply --draft /app/work/draft.md` auto-numbers & audits |
| Missing/empty `/input/` | `material_missing` | Honest `status: "failed"` (`exit 2`), zero invented records |
| Broken `.bib`/`.ris`/`.enw`/`.xml` entry | `runtime_failure` | Fault-isolated per entry with file + line number; valid records preserved |
| Dangling citation `[99]` / `\cite{ghost}` | `material_missing` | Isolated as `[UNRESOLVED_CITE:99]` + surfaced in `needs_human_confirmation` |
| Missing mandatory style fields (vol/pages/DOI) | `material_missing` | Enriched strictly from local fulltext/duplicates if present; else rendered cleanly & logged in `material_gaps` |
| Air-gapped container (`--online auto`) | `material_missing` | Single 2s probe short-circuits cleanly; logs `offline_network_blocked` |
| Fabricated / 404 DOI or metadata mismatch | `unable_to_judge` | Flagged `suspected_hallucination` / `metadata_mismatch` with exact evidence |
| Title-only reference (no abstract/fulltext) | `unable_to_judge` | Marked `unverifiable_no_fulltext` — never marked `supported` from title alone |

---

## Bundled Resources & Reference Guides

- `scripts/citeguard.py` — Unified CLI (`prepare`, `apply`, plus granular subcommands & `selftest`)
- `resources/style_rules.json`, `resources/doc_type_map.json`, `resources/dedup_rules.json` — Reusable declarative rule tables
- `schemas/result_schema.json` — Output contract JSON Schema
- `references/style_and_dedup_guide.md`, `references/placement_and_verification_guide.md`, `references/failure_modes_and_troubleshooting.md` — Deep specifications & recovery playbooks
- `examples/minimal_example.md` — Illustrative walkthrough (labeled example, not a formal test case)
