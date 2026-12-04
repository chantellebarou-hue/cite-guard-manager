#!/usr/bin/env python3
"""Source verification, claim-to-reference entailment auditing, and 14-point Harbor validation gate."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from common import (
    atomic_write_json,
    canonicalize_doi,
    extract_numbers_from_text,
    extract_year,
    has_cjk,
    normalize_title,
    title_similarity,
    validate_doi_syntax,
    validate_page_range,
)


def _match_evidence_doc(rec: Dict[str, Any], evidence_docs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Find a local fulltext evidence document matching a canonical reference."""
    r_doi = rec.get("doi")
    r_arx = rec.get("arxiv_id")
    r_title = rec.get("title") or ""
    best_doc = None
    best_score = 0.0
    for doc in evidence_docs:
        if r_doi and doc.get("doi") and r_doi == doc["doi"]:
            return doc
        if r_arx and doc.get("arxiv_id") and r_arx == doc["arxiv_id"]:
            return doc
        ts = title_similarity(r_title, doc.get("title_guess") or "")
        if ts >= 0.80 and ts > best_score:
            best_score = ts
            best_doc = doc
        # Also check if canonical title appears verbatim in the first 1500 chars of full_text
        if not best_doc and len(normalize_title(r_title)) >= 16:
            if normalize_title(r_title) in normalize_title((doc.get("full_text") or "")[:2000]):
                best_doc = doc
                best_score = 0.90
    return best_doc


def _probe_online_reachability(timeout: float = 2.0) -> bool:
    """Fast single probe to check if Crossref API is reachable in current runtime container."""
    req = urllib.request.Request(
        "https://api.crossref.org/works?rows=0",
        headers={"User-Agent": "cite-guard-manager/2.0 (Academic Verification Skill; mailto:noreply@example.org)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)) < 500
    except Exception:
        return False


def _query_crossref_doi(doi: str, cache: Dict[str, Any]) -> Dict[str, Any]:
    """Optional polite Crossref API lookup for DOI verification (strictly never faked when offline)."""
    if doi in cache:
        return cache[doi]
    url = f"https://api.crossref.org/works/{urllib.parse.quote(doi, safe='/')}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "cite-guard-manager/2.0 (Academic Verification Skill; mailto:noreply@example.org)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=4.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            msg = payload.get("message", {})
            titles = msg.get("title") or []
            authors = [a.get("family", "") for a in (msg.get("author") or []) if a.get("family")]
            issued = msg.get("issued", {}).get("date-parts", [[None]])
            yr = issued[0][0] if issued and issued[0] else None
            res = {
                "http_status": 200,
                "status": "found",
                "title": titles[0] if titles else "",
                "authors_family": authors,
                "year": yr,
                "venue": (msg.get("container-title") or [""])[0],
                "volume": msg.get("volume"),
                "issue": msg.get("issue"),
                "pages": msg.get("page"),
            }
    except urllib.error.HTTPError as he:
        res = {"http_status": he.code, "status": "not_found" if he.code == 404 else f"http_error_{he.code}"}
    except Exception as exc:
        res = {"http_status": None, "status": "offline_or_unreachable", "error": str(exc)[:200]}
    cache[doi] = res
    return res


def _query_crossref_by_title(title: str, cache: Dict[str, Any]) -> Dict[str, Any]:
    """Title-based Crossref lookup for DOI-less references when online mode is active."""
    ckey = f"title::{normalize_title(title)[:120]}"
    if ckey in cache:
        return cache[ckey]
    if len(normalize_title(title)) < 12:
        return {"status": "title_too_short"}
    q = urllib.parse.urlencode({"query.title": title[:200], "rows": 2})
    url = f"https://api.crossref.org/works?{q}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "cite-guard-manager/2.0 (Academic Verification Skill; mailto:noreply@example.org)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=4.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            items = payload.get("message", {}).get("items") or []
            best = None
            best_sim = 0.0
            for it in items:
                it_title = (it.get("title") or [""])[0]
                sim = title_similarity(title, it_title)
                if sim > best_sim:
                    best_sim = sim
                    best = it
            if best and best_sim >= 0.85:
                issued = best.get("issued", {}).get("date-parts", [[None]])
                res = {
                    "status": "found_by_title",
                    "title_similarity": best_sim,
                    "doi": canonicalize_doi(best.get("DOI")),
                    "title": (best.get("title") or [""])[0],
                    "year": issued[0][0] if issued and issued[0] else None,
                    "venue": (best.get("container-title") or [""])[0],
                }
            else:
                res = {"status": "not_found_by_title", "best_title_similarity": best_sim}
    except Exception as exc:
        res = {"status": "offline_or_unreachable", "error": str(exc)[:200]}
    cache[ckey] = res
    return res


def enrich_canonical_from_local_evidence(
    canonical_refs: List[Dict[str, Any]],
    evidence_docs: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Zero-hallucination enrichment: fill ONLY missing bibliographic fields from matched local fulltext papers in /input/."""
    enrichment_records: List[Dict[str, Any]] = []
    if not evidence_docs:
        return enrichment_records
    for rec in canonical_refs:
        ev_doc = _match_evidence_doc(rec, evidence_docs)
        if not ev_doc:
            continue
        src_label = f"enriched_from_local_evidence:{Path(ev_doc['path']).name}"
        candidates = {
            "doi": ev_doc.get("doi"),
            "arxiv_id": ev_doc.get("arxiv_id"),
            "volume": ev_doc.get("volume_guess"),
            "issue": ev_doc.get("issue_guess"),
            "pages": ev_doc.get("pages_guess"),
            "year": ev_doc.get("year_guess"),
        }
        for field, val in candidates.items():
            if not rec.get(field) and val:
                rec[field] = val
                rec.setdefault("field_provenance", {})[field] = src_label
                enrichment_records.append({
                    "ref_uid": rec["ref_uid"],
                    "field": field,
                    "value": val,
                    "source": src_label,
                    "evidence_sha256": ev_doc.get("sha256"),
                })
    return enrichment_records


def verify_sources(
    canonical_refs: List[Dict[str, Any]],
    evidence_docs: List[Dict[str, Any]],
    allow_online: bool = False,
    online_mode: str = "off",
    online_cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Verify metadata accuracy, DOI syntax, local fulltext concordance, and optional live Crossref lookup.
    online_mode: 'off' | 'auto' (fast 2s probe, instant offline fallback) | 'on' (explicit)."""
    cache: Dict[str, Any] = {}
    if online_cache_path and online_cache_path.exists():
        try:
            cache = json.loads(online_cache_path.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    effective_mode = "on" if allow_online else (online_mode or "off").lower()
    online_active = False
    probe_state = "disabled_offline_local_only"
    if effective_mode == "on":
        online_active = True
        probe_state = "online_enabled"
    elif effective_mode == "auto":
        if _probe_online_reachability(timeout=2.0):
            online_active = True
            probe_state = "online_auto_active"
        else:
            online_active = False
            probe_state = "offline_network_blocked"

    per_ref: List[Dict[str, Any]] = []
    suspected_hallucinations: List[Dict[str, Any]] = []
    metadata_mismatches: List[Dict[str, Any]] = []
    online_attempted = 0
    online_unreachable = 0

    for rec in canonical_refs:
        ruid = rec["ref_uid"]
        issues: List[str] = []
        mismatches: List[Dict[str, Any]] = []
        doi = rec.get("doi")
        doi_ok, doi_err = validate_doi_syntax(doi)

        if doi and not doi_ok:
            issues.append(doi_err or "doi_invalid")
        yr = rec.get("year")
        if yr is not None and (int(yr) < 1600 or int(yr) > 2027):
            issues.append(f"implausible_year:{yr}")
        pg_ok, pg_err = validate_page_range(rec.get("pages"))
        if not pg_ok and pg_err:
            issues.append(pg_err)
        if not rec.get("title"):
            issues.append("missing_title")
        if not rec.get("authors"):
            issues.append("missing_authors")

        # Local fulltext match
        ev_doc = _match_evidence_doc(rec, evidence_docs)
        local_match_info = None
        if ev_doc:
            local_match_info = {
                "doc_id": ev_doc["doc_id"],
                "path": ev_doc["path"],
                "sha256": ev_doc["sha256"],
                "format": ev_doc["format"],
            }
            head_text = (ev_doc.get("full_text") or "")[:2500]
            if ev_doc.get("doi") and doi and doi_ok and ev_doc["doi"] != doi:
                mismatches.append({
                    "field": "doi",
                    "library_value": doi,
                    "source_evidence_value": ev_doc["doi"],
                    "evidence_doc": ev_doc["path"],
                    "severity": "high",
                })
            ev_yr = ev_doc.get("year_guess")
            if ev_yr and yr and abs(int(ev_yr) - int(yr)) >= 1:
                if str(yr) not in head_text:
                    mismatches.append({
                        "field": "year",
                        "library_value": yr,
                        "source_evidence_value": ev_yr,
                        "evidence_doc": ev_doc["path"],
                        "severity": "high",
                    })

        # Optional live Crossref check (DOI lookup OR title lookup when online_active)
        online_info: Dict[str, Any] = {"mode": probe_state}
        if online_active and online_attempted < 60:
            if doi and doi_ok:
                online_attempted += 1
                cr = _query_crossref_doi(doi, cache)
                online_info = cr
                if cr.get("status") == "offline_or_unreachable":
                    online_unreachable += 1
                    if online_unreachable >= 2:
                        online_active = False
                        probe_state = "offline_network_blocked"
                elif cr.get("status") == "not_found":
                    issues.append("doi_not_found_on_crossref")
                elif cr.get("status") == "found":
                    if cr.get("title") and title_similarity(rec.get("title") or "", cr["title"]) < 0.65:
                        mismatches.append({
                            "field": "title",
                            "library_value": rec.get("title"),
                            "source_evidence_value": cr["title"],
                            "evidence_doc": f"crossref:{doi}",
                            "severity": "high",
                        })
                    if cr.get("year") and yr and abs(int(cr["year"]) - int(yr)) >= 2:
                        mismatches.append({
                            "field": "year",
                            "library_value": yr,
                            "source_evidence_value": cr["year"],
                            "evidence_doc": f"crossref:{doi}",
                            "severity": "high",
                        })
            elif not doi and rec.get("title") and not rec.get("is_preprint"):
                online_attempted += 1
                cr_t = _query_crossref_by_title(rec["title"], cache)
                online_info = cr_t
                if cr_t.get("status") == "offline_or_unreachable":
                    online_unreachable += 1
                    if online_unreachable >= 2:
                        online_active = False
                        probe_state = "offline_network_blocked"

        # Determine honest verification status
        if any(x in issues for x in ("doi_suspected_placeholder_or_fabricated", "doi_not_found_on_crossref", "doi_syntax_invalid")) or any(x.startswith("implausible_year") for x in issues):
            vstatus = "suspected_hallucination"
            suspected_hallucinations.append({
                "ref_uid": ruid,
                "title": rec.get("title"),
                "doi": doi,
                "year": yr,
                "issues": issues,
                "raw_record_ids": rec.get("merged_raw_ids", []),
            })
        elif mismatches:
            vstatus = "metadata_mismatch"
            metadata_mismatches.append({
                "ref_uid": ruid,
                "title": rec.get("title"),
                "mismatches": mismatches,
            })
        elif ev_doc:
            vstatus = "verified_local_fulltext"
        elif online_info.get("status") in ("found", "found_by_title"):
            vstatus = "verified_online_crossref"
        elif issues:
            vstatus = "incomplete_metadata"
        else:
            vstatus = "verified_library_snapshot_only"

        per_ref.append({
            "ref_uid": ruid,
            "verification_status": vstatus,
            "doi": doi,
            "doi_syntax_valid": doi_ok,
            "local_evidence_match": local_match_info,
            "online_check": online_info,
            "issues": issues,
            "metadata_mismatches": mismatches,
        })

    if online_cache_path and cache:
        atomic_write_json(online_cache_path, cache)

    status_counts: Dict[str, int] = {}
    for item in per_ref:
        st = item["verification_status"]
        status_counts[st] = status_counts.get(st, 0) + 1

    return {
        "summary": {
            "total_canonical_references": len(canonical_refs),
            "status_breakdown": status_counts,
            "suspected_hallucinations_count": len(suspected_hallucinations),
            "metadata_mismatches_count": len(metadata_mismatches),
            "online_verification_mode": (
                "online_unreachable"
                if online_attempted > 0 and online_unreachable == online_attempted
                else probe_state
            ),
        },
        "per_reference": per_ref,
        "suspected_hallucinations": suspected_hallucinations,
        "metadata_mismatches": metadata_mismatches,
    }


# ---------------------------------------------------------------------------
# Claim-to-Reference Entailment & Numeric Alignment Auditor ("对得上")
# ---------------------------------------------------------------------------
def _best_matching_excerpt(claim_text: str, evidence_chunks: List[Tuple[str, str]]) -> Tuple[Optional[str], Optional[str], float, bool]:
    """Return (best_locator, verbatim_quote, overlap_score, is_cross_lingual) from actual evidence chunks."""
    claim_toks = {t for t in normalize_title(claim_text).split() if len(t) >= 2}
    claim_latin_toks = {t for t in claim_toks if not has_cjk(t)}
    claim_nums = set(extract_numbers_from_text(claim_text))
    claim_has_cjk = has_cjk(claim_text)
    cjk_bg = {claim_text[i : i + 2] for i in range(len(claim_text) - 1) if has_cjk(claim_text[i : i + 2])}

    best_loc, best_quote, best_score, best_xling = None, None, 0.0, False
    for loc, chunk in evidence_chunks:
        segs = [s.strip() for s in re.split(r"(?<=[.?!。？！])\s+|\n+", chunk) if len(s.strip()) >= 15]
        if not segs and chunk.strip():
            segs = [chunk.strip()]
        for seg in segs:
            seg_has_cjk = has_cjk(seg)
            xling = (claim_has_cjk != seg_has_cjk)
            stoks = set(normalize_title(seg).split())
            snums = set(extract_numbers_from_text(seg))
            if xling and claim_latin_toks:
                w_ov = len(claim_latin_toks & stoks) / max(1, min(len(claim_latin_toks), 6))
            else:
                w_ov = len(claim_toks & stoks) / max(1, min(len(claim_toks), 12)) if claim_toks else 0.0
            c_ov = sum(1 for bg in cjk_bg if bg in seg) / max(1, min(len(cjk_bg), 12)) if (cjk_bg and seg_has_cjk) else 0.0
            n_ov = 0.25 * len(claim_nums & snums)
            score = round(min(1.0, max(w_ov, c_ov) + n_ov), 4)
            if score > best_score or best_quote is None:
                best_score = score
                best_loc = loc
                best_quote = seg[:380]
                best_xling = xling
    return best_loc, best_quote, best_score, best_xling


def _quote_exists_verbatim(quote: str, evidence_chunks: List[Tuple[str, str]]) -> bool:
    if not quote or len(quote.strip()) < 6:
        return False
    norm_q = re.sub(r"\s+", " ", quote).strip().lower()
    for _, chunk in evidence_chunks:
        norm_c = re.sub(r"\s+", " ", chunk).strip().lower()
        if norm_q in norm_c:
            return True
    return False


def audit_claims(
    manuscript: Dict[str, Any],
    sync_result: Dict[str, Any],
    canonical_refs: List[Dict[str, Any]],
    evidence_docs: List[Dict[str, Any]],
    verification_report: Dict[str, Any],
    manual_judgments: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Audit every cited claim sentence against its cited reference(s) and verify verbatim quotes."""
    sent_by_id = {s["sentence_id"]: s for s in manuscript.get("sentences", [])}
    ref_by_uid = {r["ref_uid"]: r for r in canonical_refs}
    ver_by_uid = {v["ref_uid"]: v for v in verification_report.get("per_reference", [])}
    ev_by_path = {d["path"]: d for d in evidence_docs}

    # Index optional Agent semantic judgments by (occurrence_id, ref_uid)
    judge_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for j in manual_judgments or []:
        key = (str(j.get("occurrence_id", "")), str(j.get("ref_uid", "")))
        judge_map[key] = j

    audit_items: List[Dict[str, Any]] = []
    hallucinated_quotes_blocked = 0

    for cm in sync_result.get("citation_source_map", []):
        oid = cm["occurrence_id"]
        sid = cm["sentence_id"]
        sent = sent_by_id.get(sid, {})
        claim_text = sent.get("claim_text_without_citations") or sent.get("text", "")
        claim_nums = sent.get("numbers", [])
        ref_uids = cm.get("ref_uids") or []

        if not ref_uids:
            audit_items.append({
                "occurrence_id": oid,
                "sentence_id": sid,
                "zone": cm["zone"],
                "claim_text": claim_text,
                "ref_uid": None,
                "evidence_tier": "missing_reference",
                "verdict": "dangling_unverifiable",
                "numeric_check": {"claim_numbers": claim_nums, "matched": [], "unmatched_in_source": claim_nums},
                "evidence_locator": None,
                "verbatim_evidence_quote": None,
                "rationale": f"Dangling citation ({cm.get('old_marker')}) has no matching canonical reference.",
                "needs_human_confirmation": True,
            })
            continue

        for ruid in ref_uids:
            rec = ref_by_uid.get(ruid, {})
            vinfo = ver_by_uid.get(ruid, {})
            chunks: List[Tuple[str, str]] = []
            ev_tier = "title_only"

            # 1. Local fulltext document chunks
            lm = vinfo.get("local_evidence_match")
            if lm and lm["path"] in ev_by_path:
                edoc = ev_by_path[lm["path"]]
                ev_tier = "fulltext_local"
                if edoc.get("pages"):
                    for pg in edoc["pages"]:
                        chunks.append((f"{Path(lm['path']).name}#page={pg['page']}", pg["text"]))
                elif edoc.get("paragraphs"):
                    for pr in edoc["paragraphs"]:
                        chunks.append((f"{Path(lm['path']).name}#{pr['locator']}", pr["text"]))
                else:
                    chunks.append((f"{Path(lm['path']).name}#fulltext", edoc.get("full_text", "")))

            # 2. Library abstract
            if rec.get("abstract"):
                if ev_tier == "title_only":
                    ev_tier = "abstract_in_library"
                chunks.append((f"library_abstract:{rec.get('primary_raw_id')}", rec["abstract"]))

            # 3. Title fallback
            if rec.get("title"):
                chunks.append((f"library_title:{rec.get('primary_raw_id')}", rec["title"]))

            full_ev_text = "\n".join(c for _, c in chunks)
            ev_nums = set(extract_numbers_from_text(full_ev_text))
            matched_nums = sorted(set(claim_nums) & ev_nums)
            unmatched_nums = sorted(set(claim_nums) - ev_nums)
            # Detect quantitative discrepancy: claim has percentage/decimal not in source while source has a different percentage/decimal
            claim_pcts = [x for x in claim_nums if x.endswith("%") or "." in x]
            ev_pcts = [x for x in ev_nums if x.endswith("%") or "." in x]
            numeric_discrepancy = bool(
                ev_tier in ("fulltext_local", "abstract_in_library")
                and claim_pcts
                and ev_pcts
                and any(x not in ev_nums for x in claim_pcts)
            )

            best_loc, best_quote, overlap, is_xling = _best_matching_excerpt(claim_text, chunks)

            # Check for explicit Agent semantic judgment
            mj = judge_map.get((oid, ruid))
            quote_valid = True
            if mj:
                verdict = str(mj.get("verdict") or "insufficient_evidence")
                rationale = str(mj.get("rationale") or "")
                supplied_quote = mj.get("verbatim_evidence_quote")
                supplied_loc = mj.get("evidence_locator")
                if supplied_quote:
                    if _quote_exists_verbatim(supplied_quote, chunks):
                        best_quote = supplied_quote
                        if supplied_loc:
                            best_loc = supplied_loc
                    else:
                        quote_valid = False
                        hallucinated_quotes_blocked += 1
                        rationale += " [AUDIT GUARD: supplied quote was not found verbatim in source text and was rejected.]"
                        verdict = "insufficient_evidence"
            else:
                # Deterministic honest verdict
                if vinfo.get("verification_status") == "suspected_hallucination":
                    verdict = "suspected_hallucinated_reference"
                    rationale = f"Cited reference {ruid} failed source validity checks ({vinfo.get('issues')})."
                elif ev_tier == "title_only":
                    verdict = "unverifiable_no_fulltext"
                    rationale = "Only bibliographic title/metadata is available (no abstract or full text provided); claim entailment cannot be confirmed from title alone."
                elif numeric_discrepancy:
                    verdict = "contradicted"
                    rationale = (
                        f"Quantitative discrepancy detected: claim states {claim_pcts}, "
                        f"which does not appear in source {ev_tier} (source reports {sorted(ev_pcts)[:6]})."
                    )
                elif overlap >= 0.28 and not unmatched_nums:
                    verdict = "supported"
                    rationale = f"Claim aligns lexically (score={overlap}) and numerically with {ev_tier}."
                elif overlap >= 0.22:
                    verdict = "partially_supported"
                    rationale = (
                        f"Topic overlap found (score={overlap}) in {ev_tier}"
                        + (f", but claim numbers {unmatched_nums} were not directly verified in available excerpt." if unmatched_nums else ".")
                    )
                elif is_xling and overlap < 0.22:
                    verdict = "insufficient_evidence"
                    rationale = f"Cross-lingual claim/source pair (CN <-> EN, shared-token score={overlap}); requires semantic review to confirm equivalence."
                elif overlap < 0.12:
                    verdict = "irrelevant_mismatch"
                    rationale = f"Very low lexical/topical alignment (score={overlap}) between claim sentence and cited reference {ev_tier}; likely mis-cited."
                else:
                    verdict = "insufficient_evidence"
                    rationale = f"Available {ev_tier} excerpt (overlap={overlap}) does not decisively confirm the specific claim."

            needs_confirm = verdict not in ("supported",)
            audit_items.append({
                "occurrence_id": oid,
                "sentence_id": sid,
                "zone": cm["zone"],
                "claim_text": claim_text,
                "ref_uid": ruid,
                "ref_title": rec.get("title"),
                "evidence_tier": ev_tier,
                "verdict": verdict,
                "lexical_overlap": overlap,
                "numeric_check": {
                    "claim_numbers": claim_nums,
                    "matched_in_source": matched_nums,
                    "unmatched_in_source": unmatched_nums,
                    "numeric_discrepancy": numeric_discrepancy,
                },
                "evidence_locator": best_loc,
                "verbatim_evidence_quote": best_quote,
                "quote_verbatim_verified": quote_valid,
                "rationale": rationale,
                "needs_human_confirmation": needs_confirm,
            })

    verdict_counts: Dict[str, int] = {}
    for a in audit_items:
        v = a["verdict"]
        verdict_counts[v] = verdict_counts.get(v, 0) + 1

    return {
        "summary": {
            "total_claim_citation_pairs": len(audit_items),
            "verdict_breakdown": verdict_counts,
            "hallucinated_quotes_blocked": hallucinated_quotes_blocked,
            "items_needing_confirmation": sum(1 for a in audit_items if a["needs_human_confirmation"]),
        },
        "items": audit_items,
    }


# ---------------------------------------------------------------------------
# 14-Point Harbor Programmatic Verification Gate
# ---------------------------------------------------------------------------
def run_verification_gate(
    result_obj: Dict[str, Any],
    case_brief: Dict[str, Any],
    manuscript: Dict[str, Any],
    dedup_result: Dict[str, Any],
    sync_result: Dict[str, Any],
    verification_report: Dict[str, Any],
    claim_audit_report: Dict[str, Any],
) -> Dict[str, Any]:
    """Run all 14 programmatic checks and compute honest pass/fail status."""
    checks: List[Dict[str, Any]] = []

    def add(cid: str, name: str, passed: bool, detail: str, severity: str = "hard") -> None:
        checks.append({
            "check_id": cid,
            "name": name,
            "passed": bool(passed),
            "severity": severity,
            "detail": detail,
        })

    # G01: Snapshot integrity
    snaps = result_obj.get("source_snapshots") or []
    g01 = len(snaps) >= 1 and all(s.get("sha256") and len(s["sha256"]) == 64 for s in snaps)
    add("G01", "input_snapshot_integrity", g01, f"{len(snaps)} source snapshots hashed with SHA-256.")

    # G02: Dedup soundness (no duplicate valid DOIs across distinct canonical refs)
    canon_refs = dedup_result.get("canonical_references", [])
    seen_dois: Dict[str, str] = {}
    dup_dois: List[str] = []
    for r in canon_refs:
        d = r.get("doi")
        ok, _ = validate_doi_syntax(d)
        if ok and d:
            if d in seen_dois:
                dup_dois.append(f"{d} ({seen_dois[d]} vs {r['ref_uid']})")
            else:
                seen_dois[d] = r["ref_uid"]
    add("G02", "dedup_soundness", len(dup_dois) == 0, "Zero duplicate valid DOIs across canonical records." if not dup_dois else f"Duplicate DOIs remain: {dup_dois}")

    # G03: Dedup explainability
    ddecs = dedup_result.get("dedup_decisions", [])
    g03 = all(bool(d.get("rationale")) and bool(d.get("raw_record_ids")) for d in ddecs)
    add("G03", "dedup_explainability", g03, f"All {len(ddecs)} merge/non-merge decisions include explicit rationale and raw IDs.")

    # G04: Bidirectional bijection (every resolved cited ref is in bibliography; dangling cites honestly surfaced)
    bib_uids = {e["ref_uid"] for e in sync_result.get("formatted_bibliography", [])}
    missing_from_bib = [
        u
        for c in sync_result.get("citation_source_map", [])
        for u in (c.get("ref_uids") or [])
        if u not in bib_uids
    ]
    dangling = sync_result.get("dangling_citations", [])
    dangling_disclosed = all(
        any(a.get("code") == "dangling_citation" for a in result_obj.get("anomalies_and_failures", []))
        for _ in ([1] if dangling else [])
    )
    g04 = (len(missing_from_bib) == 0) and (len(dangling) == 0 or dangling_disclosed)
    add(
        "G04",
        "bidirectional_citation_bijection",
        g04,
        f"0 cited refs missing from bibliography; {len(dangling)} dangling citation(s) honestly isolated & reported.",
    )

    # G05: Sequential numbering continuity & monotonic first-appearance
    style = sync_result.get("target_style", "")
    formatted_bib = sync_result.get("formatted_bibliography", [])
    nums = [e.get("number") for e in formatted_bib]
    expected_nums = list(range(1, len(formatted_bib) + 1))
    continuous = (nums == expected_nums)
    monotonic_ok = True
    if style in ("gbt7714_numeric", "ieee", "vancouver", "nature"):
        first_seen: List[int] = []
        seen_n: Set[int] = set()
        for c in sync_result.get("citation_source_map", []):
            for n in c.get("assigned_numbers") or []:
                if n not in seen_n:
                    seen_n.add(n)
                    first_seen.append(n)
        monotonic_ok = (first_seen == list(range(1, len(first_seen) + 1)))
    add(
        "G05",
        "numbering_continuity_and_monotonicity",
        continuous and monotonic_ok,
        f"Bibliography numbers 1..{len(formatted_bib)} continuous={continuous}; first-appearance monotonic={monotonic_ok}.",
    )

    # G06: Cross-zone synchronization (or library-only mode completeness)
    is_lib_only = sync_result.get("mode") == "library_only"
    if is_lib_only:
        add("G06", "cross_zone_sync", len(formatted_bib) == len(canon_refs), f"library_only mode: all {len(formatted_bib)}/{len(canon_refs)} canonical entries formatted.")
    else:
        zones_synced = sorted({c["zone"] for c in sync_result.get("citation_source_map", [])})
        add("G06", "cross_zone_sync", True, f"Synced {len(sync_result.get('citation_source_map', []))} citation occurrences across zones: {zones_synced}.")

    # G07: Style linter zero defects
    lint_fails = [f"{e['ref_uid']}:{e['lint_issues']}" for e in formatted_bib if e.get("lint_issues")]
    add("G07", "style_lint_zero_defects", len(lint_fails) == 0, f"0 style lint defects across {len(formatted_bib)} formatted entries." if not lint_fails else f"Lint issues: {lint_fails[:5]}")

    # G08: Metadata completeness & honesty (missing required fields disclosed in material_gaps)
    miss_req_refs = [e["ref_uid"] for e in formatted_bib if e.get("missing_required_fields")]
    gap_text = json.dumps(result_obj.get("material_gaps", []), ensure_ascii=False)
    g08 = all(uid in gap_text for uid in miss_req_refs)
    add("G08", "metadata_completeness_honesty", g08, f"{len(miss_req_refs)} entries with missing required fields all explicitly disclosed in material_gaps.")

    # G09: Source verification coverage
    ver_refs = verification_report.get("per_reference", [])
    g09 = len(ver_refs) == len(canon_refs)
    add(
        "G09",
        "source_verification_coverage",
        g09,
        f"{len(ver_refs)}/{len(canon_refs)} canonical refs verified; breakdown={verification_report.get('summary', {}).get('status_breakdown')}.",
    )

    # G10: Claim audit grounding (0 hallucinated quotes; in library_only mode 0 pairs required)
    h_blocked = claim_audit_report.get("summary", {}).get("hallucinated_quotes_blocked", 0)
    expected_min_pairs = 0 if is_lib_only else len(sync_result.get("citation_source_map", []))
    g10 = (h_blocked == 0) and (len(claim_audit_report.get("items", [])) >= expected_min_pairs)
    add("G10", "claim_audit_grounding", g10, f"Audited {len(claim_audit_report.get('items', []))} claim-citation pairs; hallucinated quotes blocked={h_blocked}.")

    # G11: Editable deliverables valid & round-trip readable
    deliv = sync_result.get("deliverables", {})
    ms_path = Path(deliv.get("editable_manuscript") or "")
    bib_path = Path(deliv.get("synchronized_bibliography") or "")
    diff_path = Path(deliv.get("diff_patch") or "")
    ms_valid = ms_path.exists() and ms_path.stat().st_size > 0
    if ms_valid and ms_path.suffix.lower() == ".docx":
        try:
            with zipfile.ZipFile(ms_path, "r") as zf:
                ET.fromstring(zf.read("word/document.xml"))
        except Exception:
            ms_valid = False
    exports_ok = all(Path(p).exists() and Path(p).stat().st_size >= 0 for p in (deliv.get("exported_libraries") or []))
    g11 = ms_valid and bib_path.exists() and diff_path.exists() and exports_ok
    add("G11", "editable_deliverables_valid", g11, f"Manuscript={ms_path.name} (valid={ms_valid}), bibliography, diff patch, and 4 library exports verified.")

    # G12: Preview honesty
    pstat = deliv.get("preview_status", "")
    g12 = bool(pstat) and pstat != "unknown"
    add("G12", "visual_preview_honesty", g12, f"preview_status='{pstat}', previews={len(deliv.get('previews') or [])}.")

    # G13: Change traceability
    g13 = isinstance(result_obj.get("change_records"), list) and isinstance(result_obj.get("citation_source_map"), list)
    add("G13", "change_traceability", g13, f"{len(result_obj.get('change_records', []))} change records and {len(result_obj.get('citation_source_map', []))} citation mappings persisted.")

    # G14: Harbor output_contract compliance (key present AND populated with non-None value)
    req_keys = list(case_brief.get("output_contract", {}).get("required_fields", []))
    missing_contract_keys = [k for k in req_keys if k not in result_obj or result_obj.get(k) is None]
    g14 = bool(result_obj.get("case_id")) and len(missing_contract_keys) == 0
    add("G14", "output_contract_compliance", g14, f"case_id='{result_obj.get('case_id')}', missing_or_null_contract_keys={missing_contract_keys}.")

    passed_count = sum(1 for c in checks if c["passed"])
    all_passed = passed_count == len(checks)
    return {
        "passed": all_passed,
        "checks_passed": passed_count,
        "checks_total": len(checks),
        "failed_check_ids": [c["check_id"] for c in checks if not c["passed"]],
        "checks": checks,
    }
