# Style Formatting & Multi-Tier Deduplication Reference Guide

## 1. Supported Academic Citation Styles

### 1.1 GB/T 7714—2015 顺序编码制 (`gbt7714_numeric`)
- **In-text numbering**: Order of first appearance across the entire manuscript (`[1]`, `[1,2]`, `[1-3]`, `[1-3,5]`), placed immediately **before** sentence-terminal punctuation (`.`, `。`, `?`, `!`). In `.docx`, numeric citations are formatted as native OOXML superscript runs (`<w:vertAlign w:val="superscript"/>`).
- **Document type indicators (mandatory)**:
  - Journal article: `[J]` (electronic-only without vol/pages: `[J/OL]`)
  - Conference paper: `[C]//Proceedings Title.`
  - Monograph / Book: `[M]`
  - Thesis / Dissertation: `[D]`
  - Report: `[R]` | Standard: `[S]` | Patent: `[P]` | Newspaper: `[N]`
  - Dataset: `[DS]` | Software: `[CP]` | Preprint / Online: `[EB/OL]` | Other: `[Z]`
- **Mixed-language author rules (critical LLM failure point!)**:
  - Up to **3 authors** listed in full; **4+ authors** truncate after the 3rd author.
  - **Chinese entries**: full names separated by `, ` + `, 等.` (e.g., `张三, 李四, 王五, 等.`). NEVER append `et al.` to a Chinese entry!
  - **English/Western entries**: ALL-CAPS surname + space + uppercase initials without dots + `, et al.` (e.g., `VASWANI A, SHAZEER N, PARMAR N, et al.`). NEVER append `等` to an English entry!
- **Missing field cleanliness**: If `issue` is absent, render `2023, 45: 112-120.` (never `45():`); if `pages` are absent, omit `: ` cleanly and record missing required/recommended fields in `material_gaps`.

### 1.2 APA 7th Edition (`apa7`)
- **In-text**: Parenthetical uses `&` (`(Smith & Jones, 2020; Zhang et al., 2023a)`); narrative uses `and` (`Smith and Jones (2020)`). Three or more authors always use `et al.` from the first citation.
- **Disambiguation**: Distinct references with identical in-text `(Author, Year)` receive deterministic `a`, `b`, `c` suffixes matching bibliography alphabetical order (`2023a`, `2023b`).
- **Bibliography**: Alphabetical by first author surname; up to 20 authors listed (`Surname, A. B., & Surname, C. D.`); for 21+ authors, list first 19, `...`, and the final author. Italicize journal title and volume; format DOIs strictly as `https://doi.org/10.xxxx/...`.

### 1.3 IEEE Numeric (`ieee`)
- **In-text**: Individual brackets per citation (`[1]`, `[1], [2]`, `[1]–[3], [5]`), before punctuation, non-superscript.
- **Bibliography**: `A. B. Surname and C. D. Surname, "Article Title," *Journal Name*, vol. X, no. Y, pp. Z–W, Year, doi: 10.xxxx.` Up to 6 authors before `et al.`.

### 1.4 Vancouver (`vancouver`), Nature (`nature`), Chicago (`chicago_author_date`)
- **Vancouver**: `1. Surname AB, Surname CD. Title. Journal. Year;Vol(Issue):Pages. doi:...` (up to 6 authors + `et al.`).
- **Nature**: Superscript `^1–3^` placed **after** terminal punctuation; `1. Surname, A. B. et al. Title. *Journal* **Vol**, pages (Year).` (up to 5 authors).
- **Chicago Author-Date**: `(Smith 2020)` / `(Smith and Jones 2020)` / `(Smith et al. 2020)`; bibliography `Surname, Given. Year. "Title." *Journal* Vol (Issue): Pages.`

---

## 2. Explainable 3-Tier Deduplication & Anti-Overmerge Decision Tree

All deduplication thresholds and registries are stored declaratively in `resources/dedup_rules.json` and `resources/doc_type_map.json`.

### Tier 1 — Deterministic Exact Identifier Match (Auto-Merge, confidence `0.98–0.99`)
- Exact canonical DOI match (`merge_exact_doi` or `merge_bilingual_exact_doi` across CN/EN records).
- Exact version-stripped arXiv ID (`merge_exact_arxiv` / `merge_preprint_to_published`).
- Exact PMID (`merge_exact_pmid`) or PMCID (`merge_exact_pmcid`).

### Hard Anti-Overmerge Guardrails (Block Merge BEFORE Fingerprinting)
1. **`do_not_merge_conflicting_doi`**: Two records carry distinct valid non-preprint DOIs (excluding known preprint DOI prefixes `10.48550/arXiv`, `10.1101/`, `10.2139/ssrn`, `10.26434/chemrxiv`, `10.21203/rs.3.rs`). Enforced BOTH pairwise AND during Union-Find clustering (`do_not_merge_transitive_barrier`) so no transitive chain can collapse two distinct published papers!
2. **`do_not_merge_distinct_work`**: Same first author + identical publication year + low normalized title similarity (`< 0.55`) on same-script titles. Preserves distinct papers (`Zhang et al., 2023a` vs `Zhang et al., 2023b`).

### Tier 2 — Strong Bibliographic Fingerprint (`merge_bibliographic_fingerprint`)
- Normalized title similarity `>= 0.88` (subtitle-aware, LaTeX/accent/Greek-normalized) + author surname Jaccard `>= 0.50` (or first-author match) + year delta `<= 1`.
- If one record is `inproceedings` and the other is `article` with `title_sim < 0.98` or `year_delta >= 1`, holds as `ambiguous_conference_vs_journal_extension` for Agent/human confirmation instead of silently merging!

### Tier 3A — Preprint-to-Published Upgrade (`merge_preprint_to_published`)
- Exactly one record is identified as a preprint (arXiv/bioRxiv/medRxiv/ChemRxiv/SSRN/Research Square/CoRR) and the other is a published journal/conference paper.
- `title_sim >= 0.72` + author overlap `>= 0.50` (or first-author match) + `-1 <= pub_year - pre_year <= 3`.
- **Canonical Precedence**: Published record wins primary fields (`venue`, `volume`, `issue`, `pages`, `doi`, `year`, `doc_type`), while the preprint's `arxiv_id` and preprint DOI are preserved under `alternate_ids` and its `raw_id` / `source_key` are mapped in `alias_map` so all manuscript citations to the preprint auto-upgrade cleanly!

### Tier 3B — Bilingual CN/EN Duplicate Resolution
- Cross-script pair (`zh` vs `en`) with Chinese-surname-to-Pinyin author alignment (`resources/doc_type_map.json`, supporting 150+ single and compound surnames like `欧阳 -> ouyang`, `曾 -> zeng/ceng`, `吕 -> lv/lu/lyu`):
  - **Auto-merge (`merge_bilingual_cn_en`)**: Cross-script author overlap `>= 0.50` + exact year + exact volume + exact pages (or exact DOI in Tier 1).
  - **Semantic review (`ambiguous_bilingual_candidate`)**: Cross-script author overlap `>= 0.50` + exact year + mapped bilingual journal (`计算机学报 <-> Chinese Journal of Computers`) without shared DOI/pages -> Agent inspects both titles and resolves via `citeguard.py resolve-dedup`.
- Both original language titles are preserved in `canonical_reference.alternate_ids.bilingual_titles`, and every merged field records its winning `raw_id` in `field_provenance` plus any substantive disagreements in `field_conflicts`.
