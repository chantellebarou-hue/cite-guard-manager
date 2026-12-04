#!/usr/bin/env python3
"""Atomic citation resolution, placement execution, cascading renumbering,
cross-zone synchronization, editable manuscript writing, and diff/change-record generation."""

from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bib_io import _make_bibtex_key, export_bibtex, export_csl_json, export_enw, export_ris
from common import (
    atomic_write_json,
    atomic_write_text,
    author_overlap,
    extract_year,
    has_cjk,
    normalize_title,
    split_author_list,
)
from manuscript_io import (
    render_deliverable_previews,
    split_academic_sentences,
    write_markdown_to_docx,
    write_updated_docx,
    write_updated_text_manuscript,
)
from style_formatter import (
    compute_author_year_labels,
    format_bibliography_entry,
    format_in_text_citation,
    get_style_spec,
    normalize_style_name,
    sort_bibliography_records,
)


def _match_author_year_key_to_ref(
    key: str,
    canonical_refs: List[Dict[str, Any]],
) -> Tuple[Optional[str], List[str]]:
    """Resolve an author-year key like 'Vaswani et al., 2017' or 'Zhang & Wang, 2023' with multi-author tie-breaking."""
    yr = extract_year(key)
    auth_part = re.sub(r"[,，]?\s*(?:19|20)\d{2}[a-z]?$", "", key).strip()
    has_et_al = bool(re.search(r"\bet\s+al\.?|等", auth_part, re.I))
    auth_part_clean = re.sub(r"\b(?:et\s+al\.?)\b|等", "", auth_part, flags=re.I).strip()
    auth_part_clean = re.sub(r"\s*(?:&|\band\b|和|与)\s*", "; ", auth_part_clean, flags=re.I).strip(" ;,")
    parsed_query_authors = split_author_list(auth_part_clean)
    if not parsed_query_authors:
        return None, []

    scored: List[Tuple[float, str]] = []
    for rec in canonical_refs:
        if yr is not None and rec.get("year") is not None and int(rec["year"]) != int(yr):
            continue
        rec_authors = rec.get("authors") or []
        if not rec_authors:
            continue
        ov, first_m = author_overlap(parsed_query_authors, rec_authors)
        if not (first_m or ov >= 0.5):
            continue
        # Score precision: when query names 2 specific authors (e.g. "Zhang & Wang"), require 2nd author match to rank top!
        score = ov + (1.0 if first_m else 0.0)
        if len(parsed_query_authors) == 2 and len(rec_authors) >= 2:
            ov2, _ = author_overlap([parsed_query_authors[1]], [rec_authors[1]])
            if ov2 > 0:
                score += 1.5
            else:
                score -= 0.8
        if not has_et_al and len(parsed_query_authors) == len(rec_authors):
            score += 0.3
        scored.append((round(score, 3), rec["ref_uid"]))

    if not scored:
        return None, []
    scored.sort(key=lambda x: x[0], reverse=True)
    top_score = scored[0][0]
    top_matches = [uid for sc, uid in scored if abs(sc - top_score) < 0.05]
    if len(top_matches) == 1:
        return top_matches[0], top_matches
    # Check disambiguation letter suffix like 2023a / 2023b
    sm = re.search(r"(?:19|20)\d{2}([a-z])$", key.strip())
    if sm:
        idx = ord(sm.group(1)) - ord("a")
        if 0 <= idx < len(top_matches):
            return top_matches[idx], top_matches
    return None, top_matches


def resolve_occurrence_keys(
    occ: Dict[str, Any],
    key_to_ref_uid: Dict[str, str],
    canonical_refs: List[Dict[str, Any]],
    explicit_bindings: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """Map every raw citation key in an occurrence to canonical ref_uid(s), tracking dangling or ambiguous keys."""
    oid = occ["occurrence_id"]
    if explicit_bindings and oid in explicit_bindings:
        return {
            "resolved_ref_uids": list(explicit_bindings[oid]),
            "unresolved_keys": [],
            "ambiguous_keys": [],
            "resolution_method": "explicit_binding",
        }

    resolved: List[str] = []
    unresolved: List[str] = []
    ambiguous: List[Dict[str, Any]] = []
    canonical_uid_set = {r["ref_uid"] for r in canonical_refs}

    for k in occ.get("keys") or []:
        ks = str(k).strip()
        if ks in canonical_uid_set:
            resolved.append(ks)
            continue
        if ks in key_to_ref_uid:
            resolved.append(key_to_ref_uid[ks])
            continue
        if ks.lower() in key_to_ref_uid:
            resolved.append(key_to_ref_uid[ks.lower()])
            continue
        # Author-year resolution
        if occ["kind"].startswith("author_year"):
            uid, cands = _match_author_year_key_to_ref(ks, canonical_refs)
            if uid:
                resolved.append(uid)
            elif len(cands) > 1:
                ambiguous.append({"key": ks, "candidate_ref_uids": cands})
            else:
                unresolved.append(ks)
        else:
            unresolved.append(ks)

    # Deduplicate resolved refs inside a single citation group preserving order
    dedup_resolved: List[str] = []
    for u in resolved:
        if u not in dedup_resolved:
            dedup_resolved.append(u)

    return {
        "resolved_ref_uids": dedup_resolved,
        "unresolved_keys": unresolved,
        "ambiguous_keys": ambiguous,
        "resolution_method": "deterministic_key_and_alias_map",
    }


def _insert_marker_in_sentence(
    block_text: str,
    sent_start: int,
    sent_end: int,
    marker: str,
    anchor_substring: Optional[str],
    punct_pos: str,
) -> Tuple[int, str, str]:
    """Compute insertion position inside block_text for a sentence and return (offset, new_block_text, placement_note)."""
    sent_slice = block_text[sent_start:sent_end]
    if anchor_substring and anchor_substring in sent_slice:
        rel = sent_slice.index(anchor_substring) + len(anchor_substring)
        ins_at = sent_start + rel
        prefix_space = "" if (ins_at == 0 or block_text[ins_at - 1].isspace() or has_cjk(block_text[ins_at - 1]) or marker.startswith("^") or marker.startswith("[")) else " "
        new_txt = block_text[:ins_at] + prefix_space + marker + block_text[ins_at:]
        return ins_at, new_txt, f"inserted_after_anchor:'{anchor_substring}'"

    # Locate sentence-terminal punctuation
    trimmed = sent_slice.rstrip()
    trail_idx = sent_start + len(trimmed)
    if punct_pos == "after_terminal_punct":
        ins_at = trail_idx
        new_txt = block_text[:ins_at] + marker + block_text[ins_at:]
        return ins_at, new_txt, "inserted_after_terminal_punctuation"

    # Default: before terminal punctuation (.?!。？！)
    if trimmed and trimmed[-1] in ".?!。？！":
        ins_at = trail_idx - 1
        # If preceding char is closing quote/paren, step inside only if not a citation itself
        needs_space = (
            marker.startswith("(")
            and ins_at > 0
            and not block_text[ins_at - 1].isspace()
            and not has_cjk(block_text[ins_at - 1])
        )
        sp = " " if needs_space else ""
        new_txt = block_text[:ins_at] + sp + marker + block_text[ins_at:]
        return ins_at, new_txt, "inserted_before_terminal_punctuation"

    ins_at = trail_idx
    sp = " " if (ins_at > 0 and not block_text[ins_at - 1].isspace() and not has_cjk(block_text[ins_at - 1]) and marker.startswith("(")) else ""
    new_txt = block_text[:ins_at] + sp + marker + block_text[ins_at:]
    return ins_at, new_txt, "inserted_at_sentence_end"


def execute_citation_sync(
    manuscript: Dict[str, Any],
    dedup_result: Dict[str, Any],
    target_style: str,
    output_dir: Path,
    edit_plan: Optional[Dict[str, Any]] = None,
    include_uncited_in_bib: bool = False,
    superscript_markdown: bool = False,
    render_previews: bool = True,
) -> Dict[str, Any]:
    """Execute full citation placement, relocation, deletion, section reorder, renumbering,
    style conversion, editable manuscript generation, and library exports atomically."""
    norm_style = normalize_style_name(target_style)
    style_spec = get_style_spec(norm_style)
    canonical_refs: List[Dict[str, Any]] = dedup_result["canonical_references"]
    key_to_ref_uid: Dict[str, str] = dict(dedup_result.get("key_to_ref_uid", {}))
    ref_by_uid = {r["ref_uid"]: r for r in canonical_refs}
    plan = edit_plan or {}

    # Parse edit plan operations
    explicit_bindings: Dict[str, List[str]] = dict(plan.get("explicit_bindings", {}))
    # First-class replace_refs (overrides an existing occurrence's target refs directly)
    for oid_k, r_list in (plan.get("replace_refs") or {}).items():
        if isinstance(r_list, list):
            explicit_bindings[str(oid_k)] = [str(x) for x in r_list]
    append_refs: Dict[str, List[str]] = plan.get("append_refs") or {}
    deletions: set = set(plan.get("delete_occurrences", []))
    relocations: Dict[str, Dict[str, Any]] = {
        r["occurrence_id"]: r for r in plan.get("relocations", []) if r.get("occurrence_id")
    }
    placements: List[Dict[str, Any]] = list(plan.get("placements", []))
    section_reorder: Optional[List[str]] = plan.get("section_reorder")
    keep_all_bib = bool(plan.get("include_uncited_in_bib", include_uncited_in_bib))
    preserve_latex_cite = bool(plan.get("preserve_latex_cite", False))
    if manuscript.get("format") == "latex" and not plan.get("flatten_latex_cite", False):
        raw_tex = manuscript.get("raw_text") or ""
        if any(tok in raw_tex for tok in (r"\bibliography{", r"\addbibresource{", r"\begin{thebibliography}")):
            preserve_latex_cite = True

    # Build effective block reading order (honoring section_reorder BEFORE numbering!)
    blocks = list(manuscript.get("blocks", []))
    block_order_index: Dict[str, int] = {b["block_id"]: idx for idx, b in enumerate(blocks)}
    if section_reorder:
        # Compute reading-order ranks under reordered sections
        sec_rank: Dict[str, int] = {}
        for idx, sname in enumerate(section_reorder):
            sec_rank[sname.lower()] = idx
        def blk_sort_key(item: Tuple[int, Dict[str, Any]]) -> Tuple[int, int]:
            orig_i, b = item
            sec = (b.get("section") or "").lower()
            for k, rk in sec_rank.items():
                if k in sec:
                    return (rk, orig_i)
            return (len(section_reorder) + 1, orig_i)
        ordered_blks = [b for _, b in sorted(enumerate(blocks), key=blk_sort_key)]
        block_order_index = {b["block_id"]: idx for idx, b in enumerate(ordered_blks)}

    sent_by_id = {s["sentence_id"]: s for s in manuscript.get("sentences", [])}

    # Resolve all active citation operations (existing occurrences + new placements + relocations)
    active_events: List[Dict[str, Any]] = []
    dangling_citations: List[Dict[str, Any]] = []
    ambiguous_citations: List[Dict[str, Any]] = []
    change_records: List[Dict[str, Any]] = []
    chg_seq = 1

    # 1. Existing occurrences
    for occ in manuscript.get("citation_occurrences", []):
        oid = occ["occurrence_id"]
        if oid in deletions:
            active_events.append({
                "event_type": "delete_existing",
                "occurrence_id": oid,
                "block_id": occ["block_id"],
                "sentence_id": occ["sentence_id"],
                "zone": occ["zone"],
                "char_start": occ["block_char_start"],
                "char_end": occ["block_char_end"],
                "raw": occ["raw"],
                "ref_uids": [],
                "reason": plan.get("deletion_reasons", {}).get(oid, "Deleted per edit plan (unsupported or redundant)."),
            })
            continue

        res = resolve_occurrence_keys(occ, key_to_ref_uid, canonical_refs, explicit_bindings)
        resolved_uids = [u for u in res["resolved_ref_uids"] if u in ref_by_uid]
        # Support first-class append_refs on existing occurrences
        if oid in append_refs:
            for extra in append_refs[oid]:
                eu = extra if extra in ref_by_uid else key_to_ref_uid.get(str(extra)) or key_to_ref_uid.get(str(extra).lower())
                if eu and eu in ref_by_uid and eu not in resolved_uids:
                    resolved_uids.append(eu)
        if res["unresolved_keys"]:
            dangling_citations.append({
                "occurrence_id": oid,
                "sentence_id": occ["sentence_id"],
                "zone": occ["zone"],
                "raw": occ["raw"],
                "unresolved_keys": res["unresolved_keys"],
                "reason": "Citation key/number does not match any record in the deduplicated bibliography library.",
            })
        if res["ambiguous_keys"]:
            ambiguous_citations.append({
                "occurrence_id": oid,
                "sentence_id": occ["sentence_id"],
                "zone": occ["zone"],
                "raw": occ["raw"],
                "ambiguous_keys": res["ambiguous_keys"],
                "reason": "Author-year citation matches multiple distinct canonical records.",
            })

        if oid in relocations:
            rel = relocations[oid]
            targets = rel.get("targets")
            if not targets and rel.get("target_sentence_id"):
                targets = [{
                    "sentence_id": rel["target_sentence_id"],
                    "ref_uids": rel.get("ref_uids") or resolved_uids,
                    "mode": rel.get("mode", occ.get("mode", "parenthetical")),
                    "anchor_substring": rel.get("anchor_substring"),
                    "reason": rel.get("reason", f"Relocated from {occ['sentence_id']} to {rel['target_sentence_id']}."),
                }]
            valid_targets = [t for t in (targets or []) if t.get("sentence_id") in sent_by_id]
            if valid_targets:
                # Delete from old location
                active_events.append({
                    "event_type": "delete_existing",
                    "occurrence_id": oid,
                    "block_id": occ["block_id"],
                    "sentence_id": occ["sentence_id"],
                    "zone": occ["zone"],
                    "char_start": occ["block_char_start"],
                    "char_end": occ["block_char_end"],
                    "raw": occ["raw"],
                    "ref_uids": [],
                    "reason": f"Relocated misplaced citation from {occ['sentence_id']} to {[t['sentence_id'] for t in valid_targets]}: {rel.get('reason', '')}",
                })
                # Insert at each target sentence (supports 1-to-many splitting of paragraph-end dumps!)
                for t_idx, tgt in enumerate(valid_targets, start=1):
                    target_sid = tgt["sentence_id"]
                    tgt_s = sent_by_id[target_sid]
                    rel_uids = tgt.get("ref_uids") or resolved_uids
                    active_events.append({
                        "event_type": "insert_new",
                        "occurrence_id": f"{oid}_MOVED_{t_idx}",
                        "block_id": tgt_s["block_id"],
                        "sentence_id": target_sid,
                        "zone": tgt_s["zone"],
                        "char_start": tgt_s["char_end"],
                        "char_end": tgt_s["char_end"],
                        "raw": "",
                        "mode": tgt.get("mode", occ.get("mode", "parenthetical")),
                        "anchor_substring": tgt.get("anchor_substring"),
                        "ref_uids": [u for u in rel_uids if u in ref_by_uid],
                        "unresolved_keys": res["unresolved_keys"],
                        "reason": tgt.get("reason", f"Relocated from {occ['sentence_id']} to claim-bearing sentence {target_sid}."),
                    })
                continue

        active_events.append({
            "event_type": "update_existing",
            "occurrence_id": oid,
            "block_id": occ["block_id"],
            "sentence_id": occ["sentence_id"],
            "zone": occ["zone"],
            "char_start": occ["block_char_start"],
            "char_end": occ["block_char_end"],
            "raw": occ["raw"],
            "mode": occ.get("mode", "parenthetical"),
            "ref_uids": resolved_uids,
            "unresolved_keys": res["unresolved_keys"],
            "ambiguous_keys": res["ambiguous_keys"],
            "reason": "Synchronized with canonical deduplicated bibliography and target style.",
        })

    # 2. Brand-new placements from edit_plan
    for p_idx, pl in enumerate(placements, start=1):
        sid = pl.get("sentence_id")
        if sid not in sent_by_id:
            continue
        ts = sent_by_id[sid]
        # Resolve any raw keys or ref_uids in placement
        raw_targets = pl.get("ref_uids") or pl.get("keys") or []
        uids: List[str] = []
        for t in raw_targets:
            if t in ref_by_uid:
                uids.append(t)
            elif str(t) in key_to_ref_uid:
                uids.append(key_to_ref_uid[str(t)])
            elif str(t).lower() in key_to_ref_uid:
                uids.append(key_to_ref_uid[str(t).lower()])
        if not uids:
            continue
        active_events.append({
            "event_type": "insert_new",
            "occurrence_id": f"CIT_NEW_{p_idx:04d}",
            "block_id": ts["block_id"],
            "sentence_id": sid,
            "zone": ts["zone"],
            "char_start": ts["char_end"],
            "char_end": ts["char_end"],
            "raw": "",
            "mode": pl.get("mode", "parenthetical"),
            "anchor_substring": pl.get("anchor_substring"),
            "ref_uids": uids,
            "unresolved_keys": [],
            "reason": pl.get("reason", f"Inserted claim-level citation at {sid}."),
        })

    # Compute strict reading-order first appearance across all zones
    def event_order_key(ev: Dict[str, Any]) -> Tuple[int, int]:
        return (block_order_index.get(ev["block_id"], 999999), ev["char_start"])

    ordered_events = sorted(active_events, key=event_order_key)
    appearance_order: List[str] = []
    cited_set: set = set()
    for ev in ordered_events:
        if ev["event_type"] == "delete_existing":
            continue
        for u in ev["ref_uids"]:
            if u not in cited_set:
                cited_set.add(u)
                appearance_order.append(u)

    # Determine bibliography set (cited refs + optionally uncited orphans)
    cited_records = [ref_by_uid[u] for u in appearance_order if u in ref_by_uid]
    uncited_orphans = [r for r in canonical_refs if r["ref_uid"] not in cited_set]
    bib_pool = list(cited_records) + (list(uncited_orphans) if keep_all_bib else [])
    sorted_bib = sort_bibliography_records(bib_pool, norm_style, appearance_order)

    # Assign final 1..M numbers, author-year disambiguation labels, and deterministic BibTeX keys
    number_map: Dict[str, int] = {rec["ref_uid"]: idx for idx, rec in enumerate(sorted_bib, start=1)}
    ay_labels = compute_author_year_labels(sorted_bib, norm_style)
    used_bibkeys: set = set()
    bibtex_key_map: Dict[str, str] = {rec["ref_uid"]: _make_bibtex_key(rec, used_bibkeys) for rec in sorted_bib}

    # Format final bibliography entries
    formatted_bib_entries: List[Dict[str, Any]] = []
    bibliography_lines: List[str] = []
    for rec in sorted_bib:
        ruid = rec["ref_uid"]
        num = number_map[ruid]
        yl = ay_labels[ruid]["year_label"] if style_spec["mode"] == "author_year" else (str(rec["year"]) if rec.get("year") else "")
        entry = format_bibliography_entry(rec, norm_style, number=num, year_label=yl)
        entry["cited_in_manuscript"] = ruid in cited_set
        entry["bibtex_key"] = bibtex_key_map[ruid]
        formatted_bib_entries.append(entry)
        if manuscript.get("format") == "latex" and preserve_latex_cite:
            clean_entry = re.sub(r"^\[?\d+\]?\.?\s+", "", entry["formatted"])
            bibliography_lines.append(f"\\bibitem{{{bibtex_key_map[ruid]}}} {clean_entry}")
        else:
            bibliography_lines.append(entry["formatted"])

    # Apply edits per block (from right-to-left character offset to keep offsets exact!)
    events_by_block: Dict[str, List[Dict[str, Any]]] = {}
    for ev in ordered_events:
        events_by_block.setdefault(ev["block_id"], []).append(ev)

    block_by_id = {b["block_id"]: b for b in manuscript.get("blocks", [])}
    updated_blocks: Dict[str, str] = {}
    docx_superscript_map: Dict[str, List[Tuple[int, int]]] = {}
    docx_span_edits_map: Dict[str, List[Tuple[int, int, str, bool]]] = {}
    citation_source_map: List[Dict[str, Any]] = []
    punct_pos = style_spec.get("in_text", {}).get("punctuation_position", "before_terminal_punct")
    is_latex = manuscript.get("format") == "latex"
    is_docx = manuscript.get("format") == "docx"
    want_docx_sup = bool(is_docx and style_spec["mode"] == "numeric" and style_spec.get("in_text", {}).get("superscript_preferred"))

    for blk_id, evs in events_by_block.items():
        blk = block_by_id[blk_id]
        text = blk["text"]
        span_edits_for_blk: List[Tuple[int, int, str, bool]] = []
        # First handle existing updates & deletions (right-to-left)
        existing_evs = [e for e in evs if e["event_type"] in ("update_existing", "delete_existing")]
        existing_evs.sort(key=lambda e: e["char_start"], reverse=True)
        new_evs = [e for e in evs if e["event_type"] == "insert_new"]

        for ev in existing_evs:
            s, e = ev["char_start"], ev["char_end"]
            if ev["event_type"] == "delete_existing":
                replacement = ""
                if s > 0 and e < len(text) and text[s - 1] == " " and text[e] in " .?!。？！,，;；":
                    s -= 1
                text = text[:s] + replacement + text[e:]
                span_edits_for_blk.append((s, e, replacement, False))
                change_records.append({
                    "change_id": f"CHG_{chg_seq:04d}",
                    "action": "delete_citation",
                    "locator": f"{blk_id}/{ev['sentence_id']} ({ev['zone']})",
                    "before": ev["raw"],
                    "after": "",
                    "reason": ev["reason"],
                })
                chg_seq += 1
                continue

            # Update existing occurrence
            if ev["ref_uids"]:
                if is_latex and preserve_latex_cite and ev["raw"].startswith("\\"):
                    cmd_m = re.match(r"(\\[A-Za-z]+\*?(?:\[[^\]]*\]){0,2})\{", ev["raw"])
                    cmd = cmd_m.group(1) if cmd_m else r"\cite"
                    keys_str = ", ".join(bibtex_key_map.get(u, u) for u in ev["ref_uids"])
                    marker = f"{cmd}{{{keys_str}}}"
                else:
                    marker = format_in_text_citation(
                        ev["ref_uids"], norm_style, number_map, ay_labels, mode=ev["mode"],
                        superscript_markdown=(superscript_markdown and not is_docx),
                    )
                if ev.get("unresolved_keys"):
                    marker += f" [UNRESOLVED_CITE:{','.join(ev['unresolved_keys'])}]"
            else:
                marker = f"[UNRESOLVED_CITE:{ev['raw'].strip('[]()')}]"

            text = text[:s] + marker + text[e:]
            span_edits_for_blk.append((s, e, marker, want_docx_sup and not marker.startswith("[UNRESOLVED")))
            if marker != ev["raw"]:
                change_records.append({
                    "change_id": f"CHG_{chg_seq:04d}",
                    "action": "update_citation",
                    "locator": f"{blk_id}/{ev['sentence_id']} ({ev['zone']})",
                    "before": ev["raw"],
                    "after": marker,
                    "reason": ev["reason"],
                })
                chg_seq += 1

            citation_source_map.append({
                "occurrence_id": ev["occurrence_id"],
                "zone": ev["zone"],
                "section": blk["section"],
                "sentence_id": ev["sentence_id"],
                "old_marker": ev["raw"],
                "new_marker": marker,
                "ref_uids": ev["ref_uids"],
                "assigned_numbers": [number_map[u] for u in ev["ref_uids"] if u in number_map],
                "raw_record_ids": [rid for u in ev["ref_uids"] for rid in ref_by_uid[u]["merged_raw_ids"]],
                "unresolved_keys": ev.get("unresolved_keys", []),
            })

        # Next handle new placements in this block (coalesce identical sentence+anchor targets, then right-to-left)
        coalesced_new: List[Dict[str, Any]] = []
        seen_slots: Dict[Tuple[str, Optional[str]], Dict[str, Any]] = {}
        for ev in new_evs:
            slot = (ev["sentence_id"], ev.get("anchor_substring"))
            if slot in seen_slots:
                prev = seen_slots[slot]
                for u in ev["ref_uids"]:
                    if u not in prev["ref_uids"]:
                        prev["ref_uids"].append(u)
                prev["reason"] += f"; {ev['reason']}"
            else:
                cp = dict(ev)
                cp["ref_uids"] = list(ev["ref_uids"])
                seen_slots[slot] = cp
                coalesced_new.append(cp)

        coalesced_new.sort(key=lambda e: sent_by_id[e["sentence_id"]]["char_start"], reverse=True)
        for ev in coalesced_new:
            ts = sent_by_id[ev["sentence_id"]]
            if is_latex and preserve_latex_cite:
                keys_str = ", ".join(bibtex_key_map.get(u, u) for u in ev["ref_uids"])
                marker = f"\\cite{{{keys_str}}}"
            else:
                marker = format_in_text_citation(
                    ev["ref_uids"], norm_style, number_map, ay_labels, mode=ev.get("mode", "parenthetical"),
                    superscript_markdown=(superscript_markdown and not is_docx),
                )
            sent_anchor_txt = ts["text"]
            pos = text.find(sent_anchor_txt[: min(24, len(sent_anchor_txt))])
            if pos != -1:
                sub_spans = split_academic_sentences(text[pos:])
                if sub_spans:
                    end_pos = pos + sub_spans[0][1]
                else:
                    end_pos = min(len(text), pos + len(sent_anchor_txt))
            else:
                pos = min(ts["char_start"], len(text))
                end_pos = min(ts["char_end"], len(text))

            ins_at, new_text_after, place_note = _insert_marker_in_sentence(
                text, pos, end_pos, marker, ev.get("anchor_substring"), punct_pos
            )
            inserted_str = new_text_after[ins_at : ins_at + (len(new_text_after) - len(text))]
            text = new_text_after
            # Note: if both existing_evs and new_evs hit the same DOCX paragraph, fallback to clean rebuild
            if not existing_evs:
                span_edits_for_blk.append((ins_at, ins_at, inserted_str, want_docx_sup))
            else:
                span_edits_for_blk = []
            change_records.append({
                "change_id": f"CHG_{chg_seq:04d}",
                "action": "insert_citation",
                "locator": f"{blk_id}/{ev['sentence_id']} ({ev['zone']})",
                "before": "",
                "after": marker,
                "reason": f"{ev['reason']} ({place_note})",
            })
            chg_seq += 1
            citation_source_map.append({
                "occurrence_id": ev["occurrence_id"],
                "zone": ev["zone"],
                "section": blk["section"],
                "sentence_id": ev["sentence_id"],
                "old_marker": None,
                "new_marker": marker,
                "ref_uids": ev["ref_uids"],
                "assigned_numbers": [number_map[u] for u in ev["ref_uids"] if u in number_map],
                "raw_record_ids": [rid for u in ev["ref_uids"] for rid in ref_by_uid[u]["merged_raw_ids"]],
                "unresolved_keys": [],
            })

        updated_blocks[blk_id] = text
        if is_docx and span_edits_for_blk:
            docx_span_edits_map[blk_id] = span_edits_for_blk

        # Compute Word superscript spans for fallback full-paragraph rebuild
        if want_docx_sup:
            sup_spans = [
                (m.start(), m.end())
                for m in re.finditer(r"\[\d+(?:[-–]\d+)?(?:,\d+(?:[-–]\d+)?)*\]", text)
            ]
            if sup_spans:
                docx_superscript_map[blk_id] = sup_spans

    # Write editable manuscript + synchronized bibliography + exported libraries
    output_dir.mkdir(parents=True, exist_ok=True)
    src_path = Path(manuscript["path"])
    fmt = manuscript.get("format", "markdown")
    if fmt == "docx":
        out_ms = output_dir / f"{src_path.stem}_synced.docx"
        write_updated_docx(
            src_path, manuscript, updated_blocks, docx_superscript_map, bibliography_lines, out_ms,
            span_edits_map=docx_span_edits_map,
        )
        old_lines = [b["text"] for b in manuscript.get("blocks", []) if b["zone"] != "references_entry"]
        new_lines = [updated_blocks.get(b["block_id"], b["text"]) for b in manuscript.get("blocks", []) if b["zone"] != "references_entry"] + bibliography_lines
    elif fmt == "pdf":
        out_ms = output_dir / f"{src_path.stem}_editable_synced.md"
        final_txt = write_updated_text_manuscript(manuscript, updated_blocks, bibliography_lines, out_ms, section_reorder=section_reorder)
        old_lines = [b["text"] for b in manuscript.get("blocks", [])]
        new_lines = final_txt.splitlines()
    else:
        ext = src_path.suffix or ".md"
        out_ms = output_dir / f"{src_path.stem}_synced{ext}"
        final_txt = write_updated_text_manuscript(manuscript, updated_blocks, bibliography_lines, out_ms, section_reorder=section_reorder)
        old_lines = (manuscript.get("raw_text") or "").splitlines()
        new_lines = final_txt.splitlines()

    # Optional companion editable .docx when explicitly requested on Markdown/text manuscript
    companion_docx: Optional[str] = None
    if plan.get("also_export_docx") and fmt != "docx":
        docx_out = output_dir / f"{src_path.stem}_synced.docx"
        write_markdown_to_docx(Path(out_ms).read_text(encoding="utf-8"), docx_out, superscript_numeric=(style_spec["mode"] == "numeric"))
        companion_docx = str(docx_out)

    # Unified diff patch
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"original/{src_path.name}",
            tofile=f"synced/{out_ms.name}",
            lineterm="",
        )
    )
    diff_path = output_dir / "manuscript_diff.patch"
    atomic_write_text(diff_path, "\n".join(diff_lines) + ("\n" if diff_lines else ""))

    # Synchronized standalone bibliography & multi-format exports
    bib_md_path = output_dir / f"bibliography_{norm_style}.md"
    bib_title = f"# 参考文献（{style_spec['display_name']}）" if any(r.get("language") == "zh" for r in sorted_bib) else f"# References ({style_spec['display_name']})"
    atomic_write_text(bib_md_path, bib_title + "\n\n" + "\n\n".join(bibliography_lines) + "\n")

    bib_export_path = output_dir / "synchronized_library.bib"
    ris_export_path = output_dir / "synchronized_library.ris"
    enw_export_path = output_dir / "synchronized_library.enw"
    csl_export_path = output_dir / "synchronized_library.csl.json"
    atomic_write_text(bib_export_path, export_bibtex(sorted_bib))
    atomic_write_text(ris_export_path, export_ris(sorted_bib))
    atomic_write_text(enw_export_path, export_enw(sorted_bib))
    atomic_write_json(csl_export_path, export_csl_json(sorted_bib))

    # Render previews if Office/LaTeX deliverable (or companion DOCX)
    preview_target = Path(companion_docx) if companion_docx else out_ms
    preview_info = (
        render_deliverable_previews(preview_target, output_dir / "previews")
        if render_previews
        else {"preview_status": "skipped_by_flag", "pdf_preview": None, "png_previews": [], "notes": []}
    )

    # Sort citation_source_map in reading order
    order_lookup = {ev["occurrence_id"]: idx for idx, ev in enumerate(ordered_events)}
    citation_source_map.sort(key=lambda c: order_lookup.get(c["occurrence_id"], 999999))

    return {
        "mode": "manuscript_and_library",
        "target_style": norm_style,
        "style_display_name": style_spec["display_name"],
        "deliverables": {
            "editable_manuscript": str(out_ms),
            "companion_docx": companion_docx,
            "synchronized_bibliography": str(bib_md_path),
            "exported_libraries": [
                str(bib_export_path),
                str(ris_export_path),
                str(enw_export_path),
                str(csl_export_path),
            ],
            "diff_patch": str(diff_path),
            "previews": ([preview_info["pdf_preview"]] if preview_info.get("pdf_preview") else []) + list(preview_info.get("png_previews") or []),
            "preview_status": preview_info.get("preview_status", "unknown"),
            "preview_notes": preview_info.get("notes", []),
        },
        "summary": {
            "cited_canonical_references": len(cited_records),
            "uncited_orphan_references": len(uncited_orphans),
            "bibliography_entries_output": len(formatted_bib_entries),
            "in_text_occurrences_synced": len(citation_source_map),
            "dangling_citations_count": len(dangling_citations),
            "ambiguous_citations_count": len(ambiguous_citations),
            "change_records_count": len(change_records),
            "latex_cite_preserved": preserve_latex_cite,
        },
        "number_map": number_map,
        "author_year_labels": ay_labels,
        "bibtex_key_map": bibtex_key_map,
        "formatted_bibliography": formatted_bib_entries,
        "citation_source_map": citation_source_map,
        "dangling_citations": dangling_citations,
        "ambiguous_citations": ambiguous_citations,
        "uncited_orphan_ref_uids": [r["ref_uid"] for r in uncited_orphans],
        "change_records": change_records,
    }


def execute_library_only_sync(
    dedup_result: Dict[str, Any],
    target_style: str,
    output_dir: Path,
    also_export_docx: bool = False,
    render_previews: bool = True,
) -> Dict[str, Any]:
    """Execute full deduplication, style formatting, and multi-format export when no manuscript is supplied (library_only mode)."""
    norm_style = normalize_style_name(target_style)
    style_spec = get_style_spec(norm_style)
    canonical_refs: List[Dict[str, Any]] = dedup_result["canonical_references"]
    appearance = [r["ref_uid"] for r in canonical_refs]
    sorted_bib = sort_bibliography_records(canonical_refs, norm_style, appearance)

    number_map: Dict[str, int] = {rec["ref_uid"]: idx for idx, rec in enumerate(sorted_bib, start=1)}
    ay_labels = compute_author_year_labels(sorted_bib, norm_style)
    used_bibkeys: set = set()
    bibtex_key_map: Dict[str, str] = {rec["ref_uid"]: _make_bibtex_key(rec, used_bibkeys) for rec in sorted_bib}

    formatted_bib_entries: List[Dict[str, Any]] = []
    bibliography_lines: List[str] = []
    change_records: List[Dict[str, Any]] = []
    chg_seq = 1

    for rec in sorted_bib:
        ruid = rec["ref_uid"]
        num = number_map[ruid]
        yl = ay_labels[ruid]["year_label"] if style_spec["mode"] == "author_year" else (str(rec["year"]) if rec.get("year") else "")
        entry = format_bibliography_entry(rec, norm_style, number=num, year_label=yl)
        entry["cited_in_manuscript"] = False
        entry["bibtex_key"] = bibtex_key_map[ruid]
        formatted_bib_entries.append(entry)
        bibliography_lines.append(entry["formatted"])
        if len(rec.get("merged_raw_ids", [])) > 1:
            change_records.append({
                "change_id": f"CHG_{chg_seq:04d}",
                "action": "dedup_merge_canonical",
                "locator": ruid,
                "before": ",".join(rec["merged_raw_ids"]),
                "after": ruid,
                "reason": f"Merged {len(rec['merged_raw_ids'])} duplicate raw entries into canonical {ruid} and formatted to {norm_style}.",
            })
            chg_seq += 1

    output_dir.mkdir(parents=True, exist_ok=True)
    bib_md_path = output_dir / f"bibliography_{norm_style}.md"
    bib_title = f"# 参考文献（{style_spec['display_name']}）" if any(r.get("language") == "zh" for r in sorted_bib) else f"# References ({style_spec['display_name']})"
    bib_md_text = bib_title + "\n\n" + "\n\n".join(bibliography_lines) + "\n"
    atomic_write_text(bib_md_path, bib_md_text)

    bib_export_path = output_dir / "synchronized_library.bib"
    ris_export_path = output_dir / "synchronized_library.ris"
    enw_export_path = output_dir / "synchronized_library.enw"
    csl_export_path = output_dir / "synchronized_library.csl.json"
    atomic_write_text(bib_export_path, export_bibtex(sorted_bib))
    atomic_write_text(ris_export_path, export_ris(sorted_bib))
    atomic_write_text(enw_export_path, export_enw(sorted_bib))
    atomic_write_json(csl_export_path, export_csl_json(sorted_bib))

    diff_path = output_dir / "manuscript_diff.patch"
    atomic_write_text(diff_path, "# library_only mode: no input manuscript diff; see change_records & dedup_decisions.\n")

    companion_docx: Optional[str] = None
    preview_info: Dict[str, Any] = {"preview_status": "not_required_for_plain_text_or_markdown", "pdf_preview": None, "png_previews": [], "notes": []}
    if also_export_docx:
        docx_out = output_dir / f"bibliography_{norm_style}.docx"
        write_markdown_to_docx(bib_md_text, docx_out, superscript_numeric=False)
        companion_docx = str(docx_out)
        if render_previews:
            preview_info = render_deliverable_previews(docx_out, output_dir / "previews")

    return {
        "mode": "library_only",
        "target_style": norm_style,
        "style_display_name": style_spec["display_name"],
        "deliverables": {
            "editable_manuscript": str(bib_md_path),
            "companion_docx": companion_docx,
            "synchronized_bibliography": str(bib_md_path),
            "exported_libraries": [
                str(bib_export_path),
                str(ris_export_path),
                str(enw_export_path),
                str(csl_export_path),
            ],
            "diff_patch": str(diff_path),
            "previews": ([preview_info["pdf_preview"]] if preview_info.get("pdf_preview") else []) + list(preview_info.get("png_previews") or []),
            "preview_status": preview_info.get("preview_status", "unknown"),
            "preview_notes": preview_info.get("notes", []),
        },
        "summary": {
            "cited_canonical_references": 0,
            "uncited_orphan_references": 0,
            "bibliography_entries_output": len(formatted_bib_entries),
            "in_text_occurrences_synced": 0,
            "dangling_citations_count": 0,
            "ambiguous_citations_count": 0,
            "change_records_count": len(change_records),
        },
        "number_map": number_map,
        "author_year_labels": ay_labels,
        "bibtex_key_map": bibtex_key_map,
        "formatted_bibliography": formatted_bib_entries,
        "citation_source_map": [],
        "dangling_citations": [],
        "ambiguous_citations": [],
        "uncited_orphan_ref_uids": [],
        "change_records": change_records,
    }
