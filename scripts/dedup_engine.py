#!/usr/bin/env python3
"""Explainable multi-tier bibliographic deduplication & canonical merging engine.

Handles:
- Tier 1: Exact identifier merges (DOI, arXiv ID, PMID/PMCID)
- Tier 2: Strong bibliographic fingerprints (normalized title + authors + year)
- Tier 3A: Preprint-to-published upgrades (arXiv/bioRxiv/medRxiv/SSRN -> Journal/Conf)
- Tier 3B: Bilingual CN/EN duplicate detection (via DOI, volume/pages, or Pinyin author + venue)
- Hard Anti-Overmerge Guardrails: blocks conflicting non-preprint DOIs and same-author-same-year distinct works
- Field-level provenance & conflict tracking on canonical synthesis
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

from common import (
    author_overlap,
    is_preprint_record,
    load_resource,
    normalize_title,
    title_similarity,
    validate_doi_syntax,
    venues_match_bilingual,
)


def _is_preprint_doi(doi: Optional[str]) -> bool:
    if not doi:
        return False
    rules = load_resource("dedup_rules.json")
    prefixes = rules.get("preprint_indicators", {}).get("doi_prefixes", [])
    low = doi.lower()
    return any(low.startswith(p.lower()) for p in prefixes)


def _record_priority_score(rec: Dict[str, Any], preferred_language: Optional[str] = None) -> Tuple[int, int, int, str]:
    """Compute canonical precedence score (published+DOI > journal > conf > preprint > plain text)."""
    rules = load_resource("dedup_rules.json")
    weights = rules.get("canonical_precedence_weights", {})
    fmt_bonus = rules.get("source_format_trust_bonus", {})
    dtype = rec.get("doc_type", "misc")
    doi_ok, _ = validate_doi_syntax(rec.get("doi"))
    preprint = bool(rec.get("is_preprint"))

    if preprint:
        base = weights.get("preprint", 45)
    elif dtype == "article":
        base = weights.get("published_journal_with_doi", 100) if doi_ok else weights.get("published_journal_no_doi", 85)
    elif dtype in ("inproceedings", "proceedings"):
        base = weights.get("published_conference_with_doi", 92) if doi_ok else weights.get("published_conference_no_doi", 78)
    elif dtype in ("book", "incollection", "inbook"):
        base = weights.get("book_or_chapter", 82)
    elif dtype in ("thesis", "report", "standard", "patent"):
        base = weights.get("thesis_or_report", 72)
    else:
        base = weights.get("online_or_misc", 35)

    if rec.get("source_format") == "plain_text":
        base = min(base, weights.get("unstructured_text_parse", 25) + (15 if doi_ok else 0))

    bonus = fmt_bonus.get(rec.get("source_format", ""), 0)
    lang_match = 1 if (preferred_language and rec.get("language") == preferred_language and base >= 70) else 0
    # Completeness tie-breaker
    completeness = sum(
        1
        for f in ("title", "authors", "year", "venue", "volume", "issue", "pages", "doi", "abstract", "publisher")
        if rec.get(f)
    )
    return (base + bonus + lang_match * 4, lang_match, completeness, rec.get("raw_id", ""))


def _evaluate_pair(r1: Dict[str, Any], r2: Dict[str, Any], rules: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Evaluate a candidate pair and return an explainable merge/non-merge/ambiguous decision."""
    th = rules.get("thresholds", {})
    id1, id2 = r1["raw_id"], r2["raw_id"]

    doi1, doi2 = r1.get("doi"), r2.get("doi")
    doi1_ok, _ = validate_doi_syntax(doi1)
    doi2_ok, _ = validate_doi_syntax(doi2)
    arx1, arx2 = r1.get("arxiv_id"), r2.get("arxiv_id")
    pm1, pm2 = r1.get("pmid"), r2.get("pmid")
    pmc1, pmc2 = r1.get("pmcid"), r2.get("pmcid")

    t_sim = title_similarity(r1.get("title", ""), r2.get("title", ""))
    a_ov, first_match = author_overlap(r1.get("authors") or [], r2.get("authors") or [])
    y1, y2 = r1.get("year"), r2.get("year")
    y_delta = abs(y1 - y2) if (y1 is not None and y2 is not None) else None

    l1, l2 = r1.get("language", "en"), r2.get("language", "en")
    cross_script = (l1 == "zh" and l2 == "en") or (l1 == "en" and l2 == "zh")
    pre1, pre2 = bool(r1.get("is_preprint")), bool(r2.get("is_preprint"))
    one_preprint = pre1 != pre2

    signals = {
        "title_similarity": t_sim,
        "author_overlap": a_ov,
        "first_author_match": first_match,
        "year_delta": y_delta,
        "cross_script_cn_en": cross_script,
        "one_preprint_one_published": one_preprint,
        "doi_pair": [doi1, doi2],
        "arxiv_pair": [arx1, arx2],
    }

    # --- TIER 1: Exact Identifier Matches ---
    if doi1_ok and doi2_ok and doi1 == doi2:
        decision = "merge_bilingual_exact_doi" if cross_script else "merge_exact_doi"
        return {
            "decision": decision,
            "tier": "tier_1_exact_id",
            "confidence": 0.99,
            "pair": [id1, id2],
            "signals": signals,
            "rationale": f"Exact canonical DOI match ({doi1})" + (" across CN/EN bilingual records." if cross_script else "."),
        }

    # --- HARD ANTI-OVERMERGE BARRIER 1: Conflicting non-preprint DOIs ---
    if doi1_ok and doi2_ok and doi1 != doi2:
        if not (_is_preprint_doi(doi1) or _is_preprint_doi(doi2)):
            # Only report explicit non-merge if they share author/title signal (otherwise unrelated)
            if t_sim >= 0.45 or (first_match and (y_delta is None or y_delta <= 1)):
                return {
                    "decision": "do_not_merge_conflicting_doi",
                    "tier": "barrier_hard_non_merge",
                    "confidence": 0.99,
                    "pair": [id1, id2],
                    "signals": signals,
                    "rationale": f"Hard guardrail blocked merge: distinct non-preprint DOIs ({doi1} vs {doi2}) despite surface similarity (title_sim={t_sim}, author_ov={a_ov}).",
                }
            return None

    if arx1 and arx2 and arx1 == arx2:
        return {
            "decision": "merge_preprint_to_published" if one_preprint else "merge_exact_arxiv",
            "tier": "tier_1_exact_id",
            "confidence": 0.98,
            "pair": [id1, id2],
            "signals": signals,
            "rationale": f"Exact canonical arXiv ID match ({arx1}).",
        }
    if pm1 and pm2 and pm1 == pm2:
        return {
            "decision": "merge_exact_pmid",
            "tier": "tier_1_exact_id",
            "confidence": 0.99,
            "pair": [id1, id2],
            "signals": signals,
            "rationale": f"Exact PMID match ({pm1}).",
        }
    if pmc1 and pmc2 and pmc1 == pmc2:
        return {
            "decision": "merge_exact_pmcid",
            "tier": "tier_1_exact_id",
            "confidence": 0.99,
            "pair": [id1, id2],
            "signals": signals,
            "rationale": f"Exact PMCID match ({pmc1}).",
        }

    # --- TIER 3B: Bilingual CN/EN Duplicate Resolution ---
    if cross_script and (a_ov >= th.get("author_overlap_bilingual", 0.50) or first_match):
        same_year = (y_delta == 0)
        same_vol_pages = bool(
            r1.get("volume") and r2.get("volume") and r1["volume"] == r2["volume"]
            and r1.get("pages") and r2.get("pages") and r1["pages"] == r2["pages"]
        )
        same_venue = venues_match_bilingual(r1.get("venue") or "", r2.get("venue") or "")
        if same_year and same_vol_pages and (same_venue or a_ov >= 0.5):
            return {
                "decision": "merge_bilingual_cn_en",
                "tier": "tier_3_bilingual",
                "confidence": 0.94,
                "pair": [id1, id2],
                "signals": signals,
                "rationale": (
                    f"CN/EN bilingual duplicate verified by cross-script author Pinyin overlap ({a_ov}), "
                    f"identical year ({y1}), volume ({r1.get('volume')}), and pages ({r1.get('pages')})"
                    + (f", and mapped bilingual venue ('{r1.get('venue')}' <-> '{r2.get('venue')}')." if same_venue else ".")
                ),
            }
        if same_year and same_venue and a_ov >= 0.5:
            return {
                "decision": "ambiguous_bilingual_candidate",
                "tier": "tier_3_bilingual_review",
                "confidence": 0.72,
                "pair": [id1, id2],
                "signals": signals,
                "rationale": (
                    f"Potential CN/EN bilingual pair (author Pinyin overlap={a_ov}, same year={y1}, bilingual venue match), "
                    f"but lacks identical DOI or page range; requires semantic title equivalence review."
                ),
            }

    # --- TIER 3A: Preprint -> Published Upgrade ---
    if one_preprint:
        pub, pre = (r1, r2) if pre2 else (r2, r1)
        year_ok = True
        if pub.get("year") is not None and pre.get("year") is not None:
            diff = pub["year"] - pre["year"]
            year_ok = (-1 <= diff <= th.get("max_year_delta_preprint_to_published", 3))
        if t_sim >= th.get("title_preprint_merge", 0.72) and (a_ov >= th.get("author_overlap_strong", 0.50) or first_match) and year_ok:
            return {
                "decision": "merge_preprint_to_published",
                "tier": "tier_3_preprint_upgrade",
                "confidence": round(min(0.96, 0.55 + 0.35 * t_sim + 0.1 * a_ov), 3),
                "pair": [id1, id2],
                "signals": signals,
                "rationale": (
                    f"Preprint ({pre['raw_id']}, {pre.get('venue') or pre.get('arxiv_id')}) upgraded to published version "
                    f"({pub['raw_id']}, {pub.get('venue')}); title_sim={t_sim}, author_overlap={a_ov}, year_delta={y_delta}."
                ),
            }

    # --- TIER 2: Strong Bibliographic Fingerprint ---
    year_close = (y_delta is None or y_delta <= th.get("max_year_delta_same_edition", 1))
    # Detect Conference vs Journal extension when both non-preprint and different doc_types
    conf_vs_journal = (
        {r1.get("doc_type"), r2.get("doc_type")} == {"article", "inproceedings"}
        and not one_preprint
    )

    if t_sim >= th.get("title_strong_merge", 0.88) and year_close:
        authors_compatible = (
            a_ov >= th.get("author_overlap_strong", 0.50)
            or first_match
            or (not r1.get("authors") or not r2.get("authors"))
        )
        if authors_compatible:
            if conf_vs_journal and rules.get("anti_overmerge_policies", {}).get("flag_conference_vs_journal_extension_as_ambiguous", True):
                if t_sim < 0.98 or (y_delta is not None and y_delta >= 1):
                    return {
                        "decision": "ambiguous_conference_vs_journal_extension",
                        "tier": "tier_3_ambiguous",
                        "confidence": 0.70,
                        "pair": [id1, id2],
                        "signals": signals,
                        "rationale": (
                            f"Possible conference-to-journal extended edition ({r1.get('venue')} vs {r2.get('venue')}; "
                            f"title_sim={t_sim}, year_delta={y_delta}); held for human/agent confirmation."
                        ),
                    }
            return {
                "decision": "merge_bibliographic_fingerprint",
                "tier": "tier_2_fingerprint",
                "confidence": round(min(0.97, 0.5 + 0.4 * t_sim + 0.1 * a_ov), 3),
                "pair": [id1, id2],
                "signals": signals,
                "rationale": (
                    f"Strong bibliographic fingerprint match: title_sim={t_sim}, author_overlap={a_ov}, "
                    f"first_author_match={first_match}, year_delta={y_delta}."
                ),
            }

    # --- HARD ANTI-OVERMERGE BARRIER 2: Same author + same year + distinct titles ---
    if (
        not cross_script
        and first_match
        and (y_delta == 0)
        and t_sim < th.get("title_distinct_barrier", 0.55)
    ):
        return {
            "decision": "do_not_merge_distinct_work",
            "tier": "barrier_hard_non_merge",
            "confidence": 0.95,
            "pair": [id1, id2],
            "signals": signals,
            "rationale": (
                f"Anti-overmerge boundary: same first author & publication year ({y1}), "
                f"but distinct titles (title_sim={t_sim} < {th.get('title_distinct_barrier', 0.55)}); kept separate (e.g. {y1}a/{y1}b)."
            ),
        }

    # --- AMBIGUOUS NEAR-DUPLICATE ---
    if t_sim >= th.get("title_ambiguous_review", 0.65) and (first_match or a_ov >= 0.40) and (y_delta is None or y_delta <= 2):
        return {
            "decision": "ambiguous_near_duplicate",
            "tier": "tier_3_ambiguous",
            "confidence": round(0.5 * t_sim + 0.3 * a_ov, 3),
            "pair": [id1, id2],
            "signals": signals,
            "rationale": (
                f"Moderate similarity (title_sim={t_sim}, author_overlap={a_ov}, year_delta={y_delta}) "
                f"without exact identifier match; flagged for confirmation."
            ),
        }

    return None


def _synthesize_cluster(
    cluster_records: List[Dict[str, Any]],
    ref_uid: str,
    preferred_language: Optional[str] = None,
) -> Dict[str, Any]:
    """Merge a cluster of raw duplicate records into one canonical record with field provenance."""
    ranked = sorted(cluster_records, key=lambda r: _record_priority_score(r, preferred_language), reverse=True)
    primary = ranked[0]

    canonical: Dict[str, Any] = {
        "ref_uid": ref_uid,
        "primary_raw_id": primary["raw_id"],
        "merged_raw_ids": [r["raw_id"] for r in ranked],
        "source_keys": [],
        "source_files": sorted({r["source_file"] for r in ranked}),
        "doc_type": primary["doc_type"],
        "gbt_type_code": primary["gbt_type_code"],
        "language": primary["language"],
        "is_preprint": primary["is_preprint"],
        "alternate_ids": {
            "dois": [],
            "arxiv_ids": [],
            "pmids": [],
            "pmcids": [],
            "bilingual_titles": [],
        },
        "field_provenance": {},
        "field_conflicts": [],
    }

    seen_keys: List[str] = []
    for r in ranked:
        if r.get("source_key") and r["source_key"] not in seen_keys:
            seen_keys.append(r["source_key"])
        if r.get("doi") and r["doi"] not in canonical["alternate_ids"]["dois"]:
            canonical["alternate_ids"]["dois"].append(r["doi"])
        if r.get("arxiv_id") and r["arxiv_id"] not in canonical["alternate_ids"]["arxiv_ids"]:
            canonical["alternate_ids"]["arxiv_ids"].append(r["arxiv_id"])
        if r.get("pmid") and r["pmid"] not in canonical["alternate_ids"]["pmids"]:
            canonical["alternate_ids"]["pmids"].append(r["pmid"])
        if r.get("pmcid") and r["pmcid"] not in canonical["alternate_ids"]["pmcids"]:
            canonical["alternate_ids"]["pmcids"].append(r["pmcid"])
        if r.get("title"):
            t_entry = {"lang": r.get("language", "en"), "title": r["title"], "raw_id": r["raw_id"]}
            if not any(normalize_title(x["title"]) == normalize_title(r["title"]) for x in canonical["alternate_ids"]["bilingual_titles"]):
                canonical["alternate_ids"]["bilingual_titles"].append(t_entry)
    canonical["source_keys"] = seen_keys

    scalar_fields = [
        "title", "year", "venue", "volume", "issue", "pages", "publisher",
        "address", "editor", "doi", "arxiv_id", "pmid", "pmcid",
        "isbn_issn", "url", "access_date", "abstract",
    ]

    for field in scalar_fields:
        chosen_val = None
        chosen_src = None
        distinct_vals: Dict[str, Any] = {}
        for r in ranked:
            v = r.get(field)
            if v is not None and str(v).strip() != "":
                # For DOI on a published canonical record, prefer non-preprint DOI over preprint DOI
                if field == "doi" and not primary["is_preprint"] and _is_preprint_doi(str(v)):
                    distinct_vals[r["raw_id"]] = v
                    continue
                if chosen_val is None:
                    chosen_val = v
                    chosen_src = r["raw_id"]
                distinct_vals[r["raw_id"]] = v
        # Fallback if all DOIs were preprint DOIs
        if chosen_val is None and field == "doi":
            for r in ranked:
                if r.get("doi"):
                    chosen_val = r["doi"]
                    chosen_src = r["raw_id"]
                    break
        # For abstract, pick the longest verified abstract
        if field == "abstract" and len(distinct_vals) > 1:
            best_rid, best_abs = max(distinct_vals.items(), key=lambda kv: len(str(kv[1])))
            chosen_val, chosen_src = best_abs, best_rid

        canonical[field] = chosen_val
        if chosen_src:
            canonical["field_provenance"][field] = chosen_src

        # Record substantive field conflicts
        if len(distinct_vals) > 1 and field in ("title", "year", "venue", "volume", "issue", "pages", "doi"):
            norm_set = {normalize_title(str(v)) if field in ("title", "venue") else str(v).strip().lower() for v in distinct_vals.values()}
            if len(norm_set) > 1:
                canonical["field_conflicts"].append({
                    "field": field,
                    "values_by_raw_id": distinct_vals,
                    "chosen_value": chosen_val,
                    "chosen_raw_id": chosen_src,
                    "resolution": "higher_canonical_precedence_record",
                })

    # Choose richest author list (most authors, preferring fuller given names on primary script)
    best_auth_rec = max(
        ranked,
        key=lambda r: (
            len(r.get("authors") or []),
            sum(len(a.get("given") or "") for a in (r.get("authors") or [])),
            _record_priority_score(r)[0],
        ),
    )
    canonical["authors"] = best_auth_rec.get("authors") or []
    canonical["field_provenance"]["authors"] = best_auth_rec["raw_id"]

    # Union keywords
    kw_seen: List[str] = []
    for r in ranked:
        for kw in r.get("keywords") or []:
            if kw.lower() not in {x.lower() for x in kw_seen}:
                kw_seen.append(kw)
    canonical["keywords"] = kw_seen
    canonical["parse_warnings"] = sorted({w for r in ranked for w in (r.get("parse_warnings") or [])})
    return canonical


def deduplicate_records(
    raw_records: List[Dict[str, Any]],
    manual_overrides: Optional[List[Dict[str, Any]]] = None,
    preferred_language: Optional[str] = None,
) -> Dict[str, Any]:
    """Run explainable multi-tier deduplication over raw records."""
    rules = load_resource("dedup_rules.json")
    rec_by_id = {r["raw_id"]: r for r in raw_records}

    # Build candidate pairs using multi-key blocking + full scan for small libraries (<= 400 records)
    candidate_pairs: Set[Tuple[str, str]] = set()
    if len(raw_records) <= 400:
        for i in range(len(raw_records)):
            for j in range(i + 1, len(raw_records)):
                candidate_pairs.add((raw_records[i]["raw_id"], raw_records[j]["raw_id"]))
    else:
        buckets: Dict[str, List[str]] = defaultdict(list)
        for r in raw_records:
            rid = r["raw_id"]
            if r.get("doi"):
                buckets[f"doi:{r['doi']}"].append(rid)
            if r.get("arxiv_id"):
                buckets[f"arx:{r['arxiv_id']}"].append(rid)
            if r.get("pmid"):
                buckets[f"pmid:{r['pmid']}"].append(rid)
            if r.get("year"):
                buckets[f"yr:{r['year']}"].append(rid)
            for a in (r.get("authors") or [])[:2]:
                if a.get("family_norm"):
                    buckets[f"au:{a['family_norm']}"].append(rid)
                for py in a.get("pinyin_candidates") or []:
                    buckets[f"au:{py}"].append(rid)
            nt = normalize_title(r.get("title", ""))
            for tok in sorted(set(nt.split()), key=len, reverse=True)[:3]:
                if len(tok) >= 4:
                    buckets[f"tw:{tok}"].append(rid)
        for members in buckets.values():
            if len(members) > 150:
                continue
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    a, b = sorted((members[i], members[j]))
                    candidate_pairs.add((a, b))

    # Index manual overrides from Agent / user adjudication
    override_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for ov in manual_overrides or []:
        pair = ov.get("pair") or ov.get("raw_record_ids")
        if isinstance(pair, list) and len(pair) == 2:
            key = tuple(sorted((str(pair[0]), str(pair[1]))))
            override_map[key] = ov

    decisions: List[Dict[str, Any]] = []
    ambiguous_pairs: List[Dict[str, Any]] = []
    merge_edges: List[Tuple[str, str, Dict[str, Any]]] = []
    blocked_pairs: Set[Tuple[str, str]] = set()
    dec_seq = 1

    for a, b in sorted(candidate_pairs):
        r1, r2 = rec_by_id[a], rec_by_id[b]
        key = tuple(sorted((a, b)))
        if key in override_map:
            ov = override_map[key]
            act = str(ov.get("decision") or ov.get("action") or "").lower()
            entry = {
                "decision_id": f"DEDUP_{dec_seq:04d}",
                "decision": act if act else "do_not_merge_manual_override",
                "tier": "agent_or_human_override",
                "confidence": 1.0,
                "raw_record_ids": [a, b],
                "rationale": str(ov.get("rationale") or "Resolved via explicit semantic adjudication."),
                "signals": {"override": True},
            }
            dec_seq += 1
            decisions.append(entry)
            if act.startswith("merge"):
                merge_edges.append((a, b, entry))
            else:
                blocked_pairs.add(key)
            continue

        ev = _evaluate_pair(r1, r2, rules)
        if not ev:
            continue
        entry = {
            "decision_id": f"DEDUP_{dec_seq:04d}",
            "decision": ev["decision"],
            "tier": ev["tier"],
            "confidence": ev["confidence"],
            "raw_record_ids": [a, b],
            "signals": ev["signals"],
            "rationale": ev["rationale"],
        }
        dec_seq += 1
        decisions.append(entry)

        if ev["decision"].startswith("merge"):
            merge_edges.append((a, b, entry))
        elif ev["decision"].startswith("do_not_merge"):
            blocked_pairs.add(key)
        elif ev["decision"].startswith("ambiguous"):
            ambiguous_pairs.append({
                "decision_id": entry["decision_id"],
                "decision": ev["decision"],
                "raw_record_ids": [a, b],
                "record_a_summary": {
                    "raw_id": a,
                    "title": r1.get("title"),
                    "authors": [x.get("raw") for x in (r1.get("authors") or [])[:4]],
                    "year": r1.get("year"),
                    "venue": r1.get("venue"),
                    "doi": r1.get("doi"),
                },
                "record_b_summary": {
                    "raw_id": b,
                    "title": r2.get("title"),
                    "authors": [x.get("raw") for x in (r2.get("authors") or [])[:4]],
                    "year": r2.get("year"),
                    "venue": r2.get("venue"),
                    "doi": r2.get("doi"),
                },
                "rationale": ev["rationale"],
            })

    # Union-Find with transitivity barrier protection (never transitively merge a blocked pair!)
    parent = {r["raw_id"]: r["raw_id"] for r in raw_records}
    members_map: Dict[str, Set[str]] = {r["raw_id"]: {r["raw_id"]} for r in raw_records}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    # Sort merge edges by highest confidence first
    merge_edges.sort(key=lambda t: t[2]["confidence"], reverse=True)
    for a, b, dec_entry in merge_edges:
        ra, rb = find(a), find(b)
        if ra == rb:
            continue
        # Check if uniting ra and rb violates any blocked pair or introduces conflicting non-preprint DOIs
        conflict = False
        for m1 in members_map[ra]:
            for m2 in members_map[rb]:
                pair_key = tuple(sorted((m1, m2)))
                if pair_key in blocked_pairs:
                    conflict = True
                    break
                d1, d2 = rec_by_id[m1].get("doi"), rec_by_id[m2].get("doi")
                ok1, _ = validate_doi_syntax(d1)
                ok2, _ = validate_doi_syntax(d2)
                if ok1 and ok2 and d1 != d2 and not (_is_preprint_doi(d1) or _is_preprint_doi(d2)):
                    conflict = True
                    break
            if conflict:
                break
        if conflict:
            dec_entry["decision"] = "do_not_merge_transitive_barrier"
            dec_entry["rationale"] += " [Blocked during clustering to prevent transitive conflicting-DOI merge.]"
            continue
        parent[rb] = ra
        members_map[ra] |= members_map[rb]
        del members_map[rb]

    # Build canonical records in stable raw appearance order
    clusters: List[List[Dict[str, Any]]] = []
    seen_roots: Set[str] = set()
    for r in raw_records:
        rt = find(r["raw_id"])
        if rt not in seen_roots:
            seen_roots.add(rt)
            cl = [rec_by_id[mid] for mid in sorted(members_map[rt])]
            clusters.append(cl)

    canonical_references: List[Dict[str, Any]] = []
    alias_map: Dict[str, str] = {}
    key_to_ref_uid: Dict[str, str] = {}
    for idx, cl in enumerate(clusters, start=1):
        ref_uid = f"REF_{idx:04d}"
        canon = _synthesize_cluster(cl, ref_uid, preferred_language=preferred_language)
        canonical_references.append(canon)
        for rid in canon["merged_raw_ids"]:
            alias_map[rid] = ref_uid
        for sk in canon["source_keys"]:
            key_to_ref_uid.setdefault(sk, ref_uid)
            key_to_ref_uid.setdefault(sk.lower(), ref_uid)
        if canon.get("doi"):
            key_to_ref_uid.setdefault(canon["doi"].lower(), ref_uid)
        for adoi in canon["alternate_ids"]["dois"]:
            key_to_ref_uid.setdefault(adoi.lower(), ref_uid)
        for aarx in canon["alternate_ids"]["arxiv_ids"]:
            key_to_ref_uid.setdefault(f"arxiv:{aarx}", ref_uid)

    merged_count = len(raw_records) - len(canonical_references)
    return {
        "summary": {
            "raw_record_count": len(raw_records),
            "canonical_record_count": len(canonical_references),
            "duplicates_merged": merged_count,
            "merge_decisions": sum(1 for d in decisions if d["decision"].startswith("merge")),
            "explicit_non_merge_decisions": sum(1 for d in decisions if d["decision"].startswith("do_not_merge")),
            "ambiguous_pairs_pending_review": len(ambiguous_pairs),
        },
        "canonical_references": canonical_references,
        "dedup_decisions": decisions,
        "ambiguous_pairs": ambiguous_pairs,
        "raw_to_canonical_map": alias_map,
        "key_to_ref_uid": key_to_ref_uid,
    }
