# Claim-Level Placement & Source Verification Rubric

## 1. Claim-Level Citation Placement Rules (`挂得对`)

Every sentence in the manuscript falls into one of four epistemic categories:

| Sentence Type | Example Cue | Citation Action |
|-|-|-|
| **External empirical / quantitative claim** | `"Transformers achieve 28.4 BLEU on WMT14."` / `"研究表明该方法将误差降低了15%。"` | **MUST cite** immediately at the specific claim clause or before the sentence-terminal period. |
| **Prior method / dataset / baseline attribution** | `"Following the AdamW optimizer..."` / `"采用ResNet-50作为骨干网络..."` | **MUST cite** right after the named method/dataset (`anchor_substring`) when multiple entities appear in one sentence. |
| **Authors' own contribution / current study results** | `"In this paper, we propose..."` / `"本文实验结果表明，模型准确率达到94.2%。"` | **DO NOT attach external citations** to the authors' own novel claim (unless explicitly contrasting against a cited baseline in a comparative sub-clause). |
| **Structural transitions / textbook common knowledge** | `"Section 3 describes the dataset."` / `"Water boils at 100 °C at 1 atm."` | **No citation needed**. |

### Placement Anti-Patterns Automatically Detected by `analyze-manuscript`
1. **Paragraph-End Citation Dump (`paragraph_end_citation_dump`)**: Two or more citations clustered on the final sentence of a multi-sentence paragraph while earlier sentences state uncited external claims or numbers. **Fix**: Use `relocations[].targets` in `edit_plan.json` to split the cluster onto each exact claim-bearing sentence.
2. **Self-Work Citation Attachment (`citation_on_self_work_sentence`)**: Citations attached to `"In this study, we..."` / `"本文提出..."`. **Fix**: Relocate the citation onto the exact prior-work clause or preceding background sentence.
3. **Unattributed Caption Citation (`caption_citation_verify`)**: Citation sitting inside a figure/table caption without `"adapted from"` / `"source:"` / `"数据来源"`. **Fix**: Confirm whether the figure truly reproduces external data or whether the citation drifted out of the body paragraph.
4. **Punctuation-Relative Attachment**:
   - GB/T 7714—2015, APA 7, IEEE, Vancouver, Chicago: attach **before** `.` / `。` (`...task[1].` / `...任务[1]。` / `...task (Vaswani et al., 2017).`).
   - Nature superscript style: attach **after** `.` (`...task.^1^`).

---

## 2. Source Verification Tiers (`对得上` — Reference Validity)

Every canonical reference receives one explicit `verification_status` — never inflated beyond available evidence:

1. **`verified_local_fulltext`**: Matched to an actual full-text PDF/XML/MD paper in `/input/` via DOI, arXiv ID, or high title concordance, with zero metadata conflicts.
2. **`verified_online_crossref`**: Live Crossref API lookup (when `--allow-online` is active and reachable) confirmed DOI existence, title, and year.
3. **`verified_library_snapshot_only`**: Present in SHA-256 hashed raw input library snapshot with valid syntax (DOI/year/pages plausible), while no local full text was provided and live API verification was offline/disabled.
4. **`metadata_mismatch`**: Library metadata (e.g., year, DOI, title) conflicts with a matched local source paper or live Crossref record. Always surfaced in `anomalies_and_failures` and `needs_human_confirmation`.
5. **`suspected_hallucination`**: Invalid DOI syntax, placeholder DOI (`10.1234/...`, `10.0000/...`), 404 on Crossref, or impossible publication year. Never silently kept as valid!
6. **`incomplete_metadata`**: Missing title, authors, or inverted page range (`210-105`).

---

## 3. Sentence-Level Claim-to-Evidence Audit Rubric

For every `(occurrence_id, sentence_id, ref_uid)` pair in `citation_source_map`:

| Verdict | Criteria | Grounding Requirement |
|-|-|-|
| `supported` | Source full text or abstract explicitly supports the claim's theme, direction, and all quantitative values. | Verbatim excerpt from real source text verified by substring check. |
| `partially_supported` | Source matches topic/method, but specific secondary details, conditions, or numbers are unconfirmed in the available excerpt. | Verbatim excerpt + explicit list of `unmatched_in_source` numbers/conditions. |
| `contradicted` | Source full text or abstract directly contradicts the manuscript claim or reports a conflicting numeric value for the same metric. | Verbatim source quote showing the conflicting value/conclusion + flagged in `needs_human_confirmation`. |
| `irrelevant_mismatch` | Cited paper discusses an unrelated topic/task/entity (classic mis-numbered or hallucinated citation). | Source title/abstract excerpt proving mismatch + flagged in `needs_human_confirmation`. |
| `insufficient_evidence` | Available abstract/excerpt is related but too vague to verify the specific quantitative or causal claim. | Explicit note of what evidence is missing. |
| `unverifiable_no_fulltext` | Only title/metadata is available (no abstract and no local full text). | Logged in `material_gaps` — NEVER mark `supported` from title alone! |
| `dangling_unverifiable` | In-text citation key/number does not exist in the deduplicated library. | Isolated as `[UNRESOLVED_CITE:...]` + logged in `anomalies_and_failures`. |

### Anti-Hallucination Quote Guard
Whenever the Agent supplies `claim_judgments.json`, `verify_and_audit.py` checks `_quote_exists_verbatim(quote, source_chunks)`. Any supplied quote that does not appear verbatim in the actual local file or raw library record is **automatically rejected**, `hallucinated_quotes_blocked` increments, and Gate `G10` fails until repaired!
