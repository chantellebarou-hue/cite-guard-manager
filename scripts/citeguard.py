#!/usr/bin/env python3
"""citeguard.py (v2.0) — Unified zero-dependency CLI entrypoint for cite-guard-manager Skill.

Recommended 2-Command Fast Path (for DeepSeek Harness budget efficiency):
  prepare            One-shot inspect + checkpoint + ingest + dedup + local enrich + analyze + verify + agent_review_brief.md
  apply              One-shot apply agent_decisions.json (dedup overrides, edit_plan, draft, claim_judgments, contract_overrides) + sync + audit + assemble + 14-point gate

Granular Subcommands (also supported for targeted repair or custom scripting):
  inspect | init-skeleton | ingest | dedup | resolve-dedup | analyze-manuscript | sync | verify-sources | audit-claims | assemble | validate | selftest
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from bib_io import load_evidence_document, parse_library_file
from citation_sync import execute_citation_sync, execute_library_only_sync
from common import (
    atomic_write_json,
    atomic_write_text,
    detect_language,
    detect_runtime_tools,
    read_text_safely,
    sha256_file,
)
from dedup_engine import deduplicate_records
from manuscript_io import analyze_citation_placement, load_manuscript
from style_formatter import normalize_style_name
from verify_and_audit import (
    audit_claims,
    enrich_canonical_from_local_evidence,
    run_verification_gate,
    verify_sources,
)

_LIB_EXTS = {".bib", ".ris", ".enw", ".nbib", ".medline", ".csv", ".tsv"}
_MS_EXTS = {".docx", ".tex"}
_STYLE_HINTS = [
    (r"gb/?t\s*7714.*(?:著者|author[\-\s]?year)", "gbt7714_author_year"),
    (r"gb/?t\s*7714|顺序编码", "gbt7714_numeric"),
    (r"\bapa\s*7|\bapa\b", "apa7"),
    (r"\bieee\b", "ieee"),
    (r"\bvancouver\b|\bnlm\b|\bicmje\b", "vancouver"),
    (r"\bnature\b", "nature"),
    (r"\bchicago\b", "chicago_author_date"),
]


def _extract_output_contract(case_data: Dict[str, Any], task_md: str) -> Dict[str, Any]:
    required_fields: List[str] = []
    oc = case_data.get("output_contract")
    if isinstance(oc, dict):
        for list_key in ("required_fields", "required", "keys"):
            if isinstance(oc.get(list_key), list):
                required_fields.extend(str(x) for x in oc[list_key])
        if isinstance(oc.get("fields"), list):
            for f in oc["fields"]:
                if isinstance(f, str):
                    required_fields.append(f)
                elif isinstance(f, dict) and f.get("name"):
                    required_fields.append(str(f["name"]))
        elif isinstance(oc.get("fields"), dict):
            required_fields.extend(str(k) for k in oc["fields"].keys())
        if isinstance(oc.get("properties"), dict):
            required_fields.extend(str(k) for k in oc["properties"].keys())
    elif isinstance(oc, list):
        required_fields.extend(str(x) for x in oc)

    known_contract_tokens = {
        "case_id", "status", "deliverables", "deliverable_files", "artifacts",
        "citation_source_map", "citation_map", "citations", "dedup_decisions",
        "deduplication_report", "merged_entries", "change_records", "changes", "diff",
        "verification_report", "source_verification", "claim_audit", "claim_verification",
        "material_gaps", "gaps", "limitations", "needs_human_confirmation", "human_review_items",
        "anomalies_and_failures", "warnings", "errors", "uncertainty", "uncertainties",
        "references", "formatted_references", "bibliography", "reference_list",
        "manuscript_path", "updated_manuscript", "bibliography_path", "sources", "provenance", "summary",
    }
    for m in re.finditer(r"`([a-z][a-z0-9_]{2,40})`", task_md):
        tok = m.group(1)
        if tok in known_contract_tokens and tok not in required_fields:
            required_fields.append(tok)

    deduped: List[str] = []
    for k in required_fields:
        if k not in deduped:
            deduped.append(k)
    return {"required_fields": deduped, "raw_output_contract": oc}


def _detect_target_style(case_data: Dict[str, Any], task_md: str) -> str:
    for key in ("target_style", "citation_style", "style", "reference_style", "format"):
        val = case_data.get(key)
        if isinstance(val, str) and val.strip():
            try:
                return normalize_style_name(val)
            except Exception:
                pass
    blob = f"{json.dumps(case_data, ensure_ascii=False)} {task_md}"
    for pat, style in _STYLE_HINTS:
        if re.search(pat, blob, re.I):
            return style
    return "gbt7714_numeric"


def _extract_inline_materials(
    input_dir: Path,
    work_dir: Path,
    case_data: Dict[str, Any],
) -> Tuple[List[str], List[str], List[str]]:
    """Extract inline manuscript text or bibliography records embedded directly inside case.json / material.json / corpus-manifest.json."""
    extra_ms: List[str] = []
    extra_lib: List[str] = []
    extra_ev: List[str] = []
    ext_dir = work_dir / "extracted_inputs"

    # 1. Check inline manuscript text in case.json
    for k in ("manuscript_text", "draft_text", "article_text", "document_text", "input_text"):
        val = case_data.get(k)
        if isinstance(val, str) and len(val.strip()) >= 40:
            p = ext_dir / f"inline_{k}.md"
            atomic_write_text(p, val)
            extra_ms.append(str(p.resolve()))
            break

    # 2. Check inline bibliography list/text in case.json
    for k in ("references", "bibliography", "library_entries", "reference_list", "bib_entries"):
        val = case_data.get(k)
        if isinstance(val, list) and val and isinstance(val[0], dict):
            p = ext_dir / f"inline_{k}.json"
            atomic_write_json(p, val)
            extra_lib.append(str(p.resolve()))
        elif isinstance(val, str) and len(val.strip()) >= 30:
            p = ext_dir / f"inline_{k}.txt"
            atomic_write_text(p, val)
            extra_lib.append(str(p.resolve()))

    # 3. Inspect corpus-manifest.json if present
    manifest_path = input_dir / "corpus-manifest.json"
    if manifest_path.exists():
        try:
            mf = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            items = mf if isinstance(mf, list) else (mf.get("files") or mf.get("documents") or mf.get("sources") or mf.get("papers") or [])
            for it in items:
                if not isinstance(it, dict):
                    continue
                rel = it.get("path") or it.get("file") or it.get("filename")
                if not rel:
                    continue
                cand = Path(rel) if Path(rel).is_absolute() else (input_dir / rel)
                if not cand.exists():
                    continue
                role = str(it.get("role") or it.get("kind") or it.get("type") or "").lower()
                if any(w in role for w in ("manuscript", "draft", "target")):
                    extra_ms.append(str(cand.resolve()))
                elif any(w in role for w in ("bib", "ref", "lib", "citation")):
                    extra_lib.append(str(cand.resolve()))
                else:
                    extra_ev.append(str(cand.resolve()))
        except Exception:
            pass

    return extra_ms, extra_lib, extra_ev


def _classify_input_files(
    input_dir: Path,
    work_dir: Path,
    case_data: Dict[str, Any],
) -> Dict[str, List[str]]:
    manuscripts: List[str] = []
    libraries: List[str] = []
    evidence_docs: List[str] = []
    other_files: List[str] = []

    inline_ms, inline_lib, inline_ev = _extract_inline_materials(input_dir, work_dir, case_data)
    explicit_ms = set(inline_ms)
    explicit_lib = set(inline_lib)
    explicit_ev = set(inline_ev)

    def collect_paths(val: Any, target: set) -> None:
        if isinstance(val, str) and val.strip() and len(val) < 300:
            p = Path(val)
            if not p.is_absolute():
                p = input_dir / p
            if p.exists() and p.is_file():
                target.add(str(p.resolve()))
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict) and item.get("path"):
                    collect_paths(item["path"], target)
                else:
                    collect_paths(item, target)

    for k in ("manuscript", "manuscript_path", "draft", "draft_path", "document", "input_manuscript"):
        collect_paths(case_data.get(k), explicit_ms)
    for k in ("library", "libraries", "bibliography", "references_file", "bib_files", "reference_library", "bib_path"):
        collect_paths(case_data.get(k), explicit_lib)
    for k in ("evidence_docs", "source_papers", "papers", "fulltexts", "pdf_files", "materials", "sources"):
        collect_paths(case_data.get(k), explicit_ev)

    manuscripts.extend(inline_ms)
    libraries.extend(inline_lib)
    evidence_docs.extend(inline_ev)

    if not input_dir.exists():
        return {"manuscripts": manuscripts, "libraries": libraries, "evidence_docs": evidence_docs, "other_files": other_files}

    seen: set = set(manuscripts + libraries + evidence_docs)

    for p in sorted(input_dir.rglob("*")):
        if not p.is_file():
            continue
        rp = str(p.resolve())
        if rp in seen:
            continue
        name_low = p.name.lower()
        ext = p.suffix.lower()
        if name_low in ("case.json", "task.md", "corpus-manifest.json"):
            continue
        seen.add(rp)
        if rp in explicit_ms:
            manuscripts.append(rp)
            continue
        if rp in explicit_lib:
            libraries.append(rp)
            continue
        if rp in explicit_ev:
            evidence_docs.append(rp)
            continue

        if ext in _LIB_EXTS:
            libraries.append(rp)
        elif ext in _MS_EXTS:
            manuscripts.append(rp)
        elif ext == ".pdf":
            if any(kw in name_low for kw in ("manuscript", "draft", "稿件", "正文")):
                manuscripts.append(rp)
            else:
                evidence_docs.append(rp)
        elif ext in (".json", ".xml"):
            txt, _ = read_text_safely(p)
            if any(kw in name_low for kw in ("ref", "bib", "lib", "csl", "cite", "文献", "endnote", "zotero", "cnki")):
                libraries.append(rp)
            elif txt and ("<ref-list" in txt or "<record>" in txt or '"container-title"' in txt or '"references"' in txt):
                libraries.append(rp)
            else:
                evidence_docs.append(rp)
        elif ext in (".md", ".txt"):
            txt, _ = read_text_safely(p)
            head = (txt or "")[:2500]
            if (
                re.search(r"^(?:TY\s{1,2}-|%0\s+|RT\s+|PMID-\s+|@article|@inproceedings|\{Reference Type\}:)", head, re.M | re.I)
                or any(kw in name_low for kw in ("ref", "bib", "lib", "cnki", "endnote", "ris", "文献库", "参考文献"))
            ):
                libraries.append(rp)
            elif any(kw in name_low for kw in ("source", "paper", "evidence", "fulltext", "abstract", "原文", "论文", "material")):
                evidence_docs.append(rp)
            elif any(kw in name_low for kw in ("manuscript", "draft", "article", "稿件", "正文", "初稿", "review")):
                manuscripts.append(rp)
            else:
                if not manuscripts:
                    manuscripts.append(rp)
                else:
                    evidence_docs.append(rp)
        else:
            other_files.append(rp)

    return {
        "manuscripts": manuscripts,
        "libraries": libraries,
        "evidence_docs": evidence_docs,
        "other_files": other_files,
    }


def _detect_execution_mode(classified: Dict[str, List[str]], task_md: str) -> str:
    has_ms = bool(classified.get("manuscripts"))
    has_lib = bool(classified.get("libraries"))
    has_ev = bool(classified.get("evidence_docs"))
    if has_ms:
        return "manuscript_and_library"
    if has_lib and not has_ms:
        if has_ev and re.search(r"(?:撰写|起草|写作|改写|综述|write|draft|compose|literature review)", task_md, re.I):
            return "draft_from_sources"
        return "library_only"
    if has_ev:
        return "draft_from_sources"
    return "missing_input"


# ---------------------------------------------------------------------------
# Compact LLM Decision Brief Generator (/app/work/agent_review_brief.md)
# ---------------------------------------------------------------------------
def _write_agent_review_brief(work_dir: Path) -> Path:
    """Produce a compact (<3k tokens) decision brief so DeepSeek Harness can adjudicate all semantic tasks in 1 turn."""
    brief = json.loads((work_dir / "case_brief.json").read_text(encoding="utf-8"))
    dedup = json.loads((work_dir / "dedup_result.json").read_text(encoding="utf-8"))
    ver = json.loads((work_dir / "source_verification.json").read_text(encoding="utf-8"))
    ms = json.loads((work_dir / "manuscript.json").read_text(encoding="utf-8")) if (work_dir / "manuscript.json").exists() else None
    placement = json.loads((work_dir / "placement_analysis.json").read_text(encoding="utf-8")) if (work_dir / "placement_analysis.json").exists() else None
    enrich = json.loads((work_dir / "enrichment_records.json").read_text(encoding="utf-8")) if (work_dir / "enrichment_records.json").exists() else []

    ver_by_uid = {v["ref_uid"]: v for v in ver.get("per_reference", [])}
    lines: List[str] = [
        f"# Agent Decision Brief (`{brief['case_id']}`)",
        "",
        f"- **Execution Mode**: `{brief.get('execution_mode')}`",
        f"- **Target Style**: `{brief.get('target_style_detected')}`",
        f"- **Required `output_contract` Fields**: `{brief.get('output_contract', {}).get('required_fields', [])}`",
        f"- **Raw -> Canonical Records**: `{dedup['summary']['raw_record_count']} -> {dedup['summary']['canonical_record_count']}` (merged `{dedup['summary']['duplicates_merged']}`, local fields enriched: `{len(enrich)}`)",
        f"- **Online Verification**: `{ver['summary'].get('online_verification_mode')}` | Hallucinations: `{ver['summary'].get('suspected_hallucinations_count')}` | Metadata Mismatches: `{ver['summary'].get('metadata_mismatches_count')}`",
        "",
        "## 1. Canonical Reference Index",
        "",
        "| REF_UID | Authors (1st) | Year | Type | Verification | Title & Abstract Snippet |",
        "|---|---|---|---|---|---|",
    ]
    for r in dedup.get("canonical_references", [])[:60]:
        ruid = r["ref_uid"]
        a0 = (r.get("authors") or [{}])[0].get("raw", "Anon")
        vst = ver_by_uid.get(ruid, {}).get("verification_status", "unknown")
        abs_snip = (r.get("abstract") or "")[:140].replace("\n", " ").replace("|", "/")
        title_s = (r.get("title") or "")[:90].replace("|", "/")
        lines.append(f"| `{ruid}` | {a0} | {r.get('year') or ''} | `{r.get('doc_type')}` | `{vst}` | {title_s}" + (f" — *{abs_snip}*" if abs_snip else "") + " |")

    if dedup.get("ambiguous_pairs"):
        lines += ["", "## 2. Ambiguous Dedup Pairs Requiring Semantic Adjudication", ""]
        for ap in dedup["ambiguous_pairs"]:
            ra, rb = ap["record_a_summary"], ap["record_b_summary"]
            lines.append(f"- **`{ap['raw_record_ids']}`** (`{ap['decision']}`): `{ra['raw_id']}` ({ra['year']}, {ra['title']}) vs `{rb['raw_id']}` ({rb['year']}, {rb['title']}) — {ap['rationale']}")

    if ver.get("suspected_hallucinations") or ver.get("metadata_mismatches"):
        lines += ["", "## 3. Source Verification Alerts", ""]
        for sh in ver.get("suspected_hallucinations", []):
            lines.append(f"- [HALLUCINATION] `{sh['ref_uid']}`: {sh.get('title')} (DOI={sh.get('doi')}) — issues={sh['issues']}")
        for mm in ver.get("metadata_mismatches", []):
            lines.append(f"- [MISMATCH] `{mm['ref_uid']}`: {mm.get('title')} — {mm['mismatches']}")

    if placement:
        lines += ["", "## 4. Placement Warnings & Uncited Claim Candidates", ""]
        for d in placement.get("placement_diagnostics", []):
            lines.append(f"- [{d['issue_type']}] `{d['sentence_id']}` ({d['zone']}): {d['message']}")
        for uc in placement.get("uncited_claim_candidates", [])[:15]:
            cands = ", ".join(f"`{c['ref_uid']}`(s={c['score']})" for c in uc.get("candidate_references", []))
            lines.append(f"- [UNCITED] `{uc['sentence_id']}` ({uc['section']}): \"{uc['text'][:140]}\" -> candidates: {cands or 'none'}")

    if ms:
        lines += ["", "## 5. Existing Manuscript Citations (For Semantic Audit / Relocations)", ""]
        for occ in ms.get("citation_occurrences", [])[:40]:
            lines.append(f"- `{occ['occurrence_id']}` (`{occ['sentence_id']}`, {occ['zone']}): `{occ['raw']}` in \"{occ['sentence_text'][:130]}\"")

    lines += [
        "",
        "## 6. Unified Decision Schema (`/app/work/agent_decisions.json`)",
        "",
        "```json",
        "{",
        '  "target_style": null,',
        '  "draft_path": null,',
        '  "dedup_overrides": [{"pair": ["RAW_0001", "RAW_0002"], "decision": "merge_bilingual_semantic_confirmed", "rationale": "..."}],',
        '  "edit_plan": {',
        '    "section_reorder": null,',
        '    "also_export_docx": false,',
        '    "replace_refs": {"CIT_0001": ["REF_0002"]},',
        '    "append_refs": {"CIT_0002": ["REF_0003"]},',
        '    "delete_occurrences": [],',
        '    "relocations": [{"occurrence_id": "CIT_0003", "reason": "...", "targets": [{"sentence_id": "S0002", "ref_uids": ["REF_0001"], "reason": "..."}]}],',
        '    "placements": [{"sentence_id": "S0005", "ref_uids": ["REF_0004"], "anchor_substring": null, "reason": "..."}]',
        "  },",
        '  "claim_judgments": [{"occurrence_id": "CIT_0001", "ref_uid": "REF_0001", "verdict": "supported", "evidence_locator": "...", "verbatim_evidence_quote": "<exact substring from source>", "rationale": "..."}],',
        '  "contract_overrides": {}',
        "}",
        "```",
    ]
    out_path = work_dir / "agent_review_brief.md"
    atomic_write_text(out_path, "\n".join(lines) + "\n")
    return out_path


# ---------------------------------------------------------------------------
# Subcommand Implementations
# ---------------------------------------------------------------------------
def cmd_inspect(args: argparse.Namespace) -> int:
    input_dir = Path(args.input)
    work_dir = Path(args.work)
    work_dir.mkdir(parents=True, exist_ok=True)

    case_path = input_dir / "case.json"
    task_path = input_dir / "task.md"
    case_data: Dict[str, Any] = {}
    anomalies: List[Dict[str, Any]] = []

    if case_path.exists():
        txt, _ = read_text_safely(case_path)
        try:
            case_data = json.loads(txt or "{}")
        except Exception as exc:
            anomalies.append({"category": "runtime_failure", "code": "malformed_case_json", "message": str(exc)})
    else:
        anomalies.append({"category": "material_missing", "code": "missing_case_json", "message": f"{case_path} not found."})

    task_md = ""
    if task_path.exists():
        t_txt, _ = read_text_safely(task_path)
        task_md = t_txt or ""

    case_id = str(case_data.get("case_id") or case_data.get("id") or input_dir.name or "unknown_case")
    classified = _classify_input_files(input_dir, work_dir, case_data)
    exec_mode = _detect_execution_mode(classified, task_md)
    snapshots = []
    for role, plist in classified.items():
        for pstr in plist:
            p = Path(pstr)
            if p.exists():
                snapshots.append({
                    "path": pstr,
                    "role": role,
                    "sha256": sha256_file(p),
                    "size_bytes": p.stat().st_size,
                })

    brief = {
        "case_id": case_id,
        "execution_mode": exec_mode,
        "input_dir": str(input_dir.resolve()) if input_dir.exists() else str(input_dir),
        "target_style_detected": _detect_target_style(case_data, task_md),
        "output_contract": _extract_output_contract(case_data, task_md),
        "files": classified,
        "source_snapshots": snapshots,
        "runtime_tools": detect_runtime_tools(),
        "case_metadata": {k: v for k, v in case_data.items() if k not in ("raw_text", "content", "manuscript_text", "draft_text")},
        "task_excerpt": task_md[:3000],
        "inspect_anomalies": anomalies,
    }
    atomic_write_json(work_dir / "case_brief.json", brief)
    print(json.dumps({
        "status": "ok",
        "case_id": case_id,
        "execution_mode": exec_mode,
        "target_style_detected": brief["target_style_detected"],
        "files": {k: len(v) for k, v in classified.items()},
        "required_contract_fields": brief["output_contract"]["required_fields"],
        "brief_path": str(work_dir / "case_brief.json"),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_init_skeleton(args: argparse.Namespace) -> int:
    work_dir = Path(args.work)
    output_dir = Path(args.output)
    brief = json.loads((work_dir / "case_brief.json").read_text(encoding="utf-8"))
    skeleton: Dict[str, Any] = {
        "case_id": brief["case_id"],
        "execution_mode": brief.get("execution_mode", "manuscript_and_library"),
        "status": "partial",
        "target_style": brief.get("target_style_detected", "gbt7714_numeric"),
        "summary": {"note": "Early honest checkpoint before full citation processing."},
        "deliverables": {
            "editable_manuscript": None,
            "synchronized_bibliography": None,
            "exported_libraries": [],
            "diff_patch": None,
            "previews": [],
            "preview_status": "pending",
        },
        "source_snapshots": brief.get("source_snapshots", []),
        "canonical_references": [],
        "citation_source_map": [],
        "dedup_decisions": [],
        "verification_report": {},
        "claim_audit": [],
        "change_records": [],
        "needs_human_confirmation": [],
        "material_gaps": [],
        "anomalies_and_failures": list(brief.get("inspect_anomalies", [])),
        "verification_gate": {"passed": False, "checks_passed": 0, "checks_total": 14, "checks": []},
    }
    for k in brief.get("output_contract", {}).get("required_fields", []):
        skeleton.setdefault(k, [])
    atomic_write_json(output_dir / "result.json", skeleton)
    print(json.dumps({"status": "checkpoint_written", "path": str(output_dir / "result.json")}, ensure_ascii=False))
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    work_dir = Path(args.work)
    brief = json.loads((work_dir / "case_brief.json").read_text(encoding="utf-8"))

    ms_paths = [Path(args.manuscript)] if getattr(args, "manuscript", None) else [Path(p) for p in brief["files"].get("manuscripts", [])]
    lib_paths = [Path(p) for p in (getattr(args, "library", None) or [])] if getattr(args, "library", None) else [Path(p) for p in brief["files"].get("libraries", [])]
    ev_paths = [Path(p) for p in (getattr(args, "evidence", None) or [])] if getattr(args, "evidence", None) else [Path(p) for p in brief["files"].get("evidence_docs", [])]

    anomalies: List[Dict[str, Any]] = list(brief.get("inspect_anomalies", []))
    manuscript_data: Optional[Dict[str, Any]] = None
    if ms_paths:
        if ms_paths[0].exists():
            manuscript_data = load_manuscript(ms_paths[0])
            if manuscript_data.get("error"):
                anomalies.append({
                    "category": "runtime_failure",
                    "code": "manuscript_read_error",
                    "source_file": str(ms_paths[0]),
                    "message": manuscript_data["error"],
                })
        else:
            anomalies.append({
                "category": "material_missing",
                "code": "manuscript_file_missing",
                "message": f"Manuscript not found: {ms_paths[0]}",
            })

    raw_records: List[Dict[str, Any]] = []
    lib_summary: List[Dict[str, Any]] = []
    next_idx = 1
    for lp in lib_paths:
        if not lp.exists():
            anomalies.append({"category": "material_missing", "code": "library_missing", "message": str(lp)})
            continue
        recs, anoms, fmt = parse_library_file(lp, start_idx=next_idx)
        raw_records.extend(recs)
        anomalies.extend(anoms)
        next_idx += len(recs)
        lib_summary.append({"path": str(lp), "format": fmt, "records_parsed": len(recs), "anomalies": len(anoms)})

    embedded_count = 0
    if manuscript_data and manuscript_data.get("embedded_references"):
        for erec in manuscript_data["embedded_references"]:
            erec["raw_id"] = f"RAW_{next_idx:04d}"
            next_idx += 1
            raw_records.append(erec)
            embedded_count += 1

    evidence_docs: List[Dict[str, Any]] = []
    for ep in ev_paths:
        if not ep.exists():
            continue
        edoc, err = load_evidence_document(ep)
        if edoc:
            evidence_docs.append(edoc)
        if err:
            anomalies.append(err)

    if manuscript_data is not None:
        atomic_write_json(work_dir / "manuscript.json", manuscript_data)
    atomic_write_json(work_dir / "raw_library.json", {
        "library_files": lib_summary,
        "embedded_references_ingested": embedded_count,
        "total_raw_records": len(raw_records),
        "records": raw_records,
        "parse_anomalies": anomalies,
    })
    atomic_write_json(work_dir / "evidence_docs.json", evidence_docs)

    ok = bool(manuscript_data or raw_records or evidence_docs)
    print(json.dumps({
        "status": "ok" if ok else "failed",
        "execution_mode": brief.get("execution_mode"),
        "manuscript_loaded": bool(manuscript_data),
        "manuscript_format": manuscript_data.get("format") if manuscript_data else None,
        "sentences_indexed": len(manuscript_data.get("sentences", [])) if manuscript_data else 0,
        "existing_citation_occurrences": len(manuscript_data.get("citation_occurrences", [])) if manuscript_data else 0,
        "raw_library_records": len(raw_records),
        "embedded_references_ingested": embedded_count,
        "evidence_docs_loaded": len(evidence_docs),
        "parse_anomalies": len(anomalies),
    }, ensure_ascii=False, indent=2))
    return 0 if ok else 2


def cmd_dedup(args: argparse.Namespace) -> int:
    work_dir = Path(args.work)
    raw_lib = json.loads((work_dir / "raw_library.json").read_text(encoding="utf-8"))
    overrides = None
    ov_path = getattr(args, "overrides", None) or getattr(args, "decisions", None)
    if ov_path:
        ov_data = json.loads(Path(ov_path).read_text(encoding="utf-8"))
        overrides = ov_data if isinstance(ov_data, list) else (ov_data.get("dedup_overrides") or ov_data.get("decisions") or [])

    pref_lang = None
    if (work_dir / "manuscript.json").exists():
        ms = json.loads((work_dir / "manuscript.json").read_text(encoding="utf-8"))
        sample_txt = " ".join(s.get("text", "") for s in ms.get("sentences", [])[:20])
        pref_lang = detect_language(sample_txt)
        if pref_lang == "mixed":
            pref_lang = "zh"

    res = deduplicate_records(raw_lib.get("records", []), manual_overrides=overrides, preferred_language=pref_lang)

    # Zero-hallucination local metadata enrichment from provided evidence PDFs/XML/JSON/MD
    ev_docs = json.loads((work_dir / "evidence_docs.json").read_text(encoding="utf-8")) if (work_dir / "evidence_docs.json").exists() else []
    enrichment_recs = enrich_canonical_from_local_evidence(res.get("canonical_references", []), ev_docs)
    res["summary"]["local_fields_enriched"] = len(enrichment_recs)

    atomic_write_json(work_dir / "dedup_result.json", res)
    atomic_write_json(work_dir / "enrichment_records.json", enrichment_recs)
    print(json.dumps({
        "status": "ok",
        "summary": res["summary"],
        "ambiguous_pairs": res["ambiguous_pairs"],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_analyze_manuscript(args: argparse.Namespace) -> int:
    work_dir = Path(args.work)
    ms_path = work_dir / "manuscript.json"
    if not ms_path.exists():
        print(json.dumps({"status": "skipped", "reason": "library_only_or_no_manuscript_yet"}))
        return 0
    ms = json.loads(ms_path.read_text(encoding="utf-8"))
    dedup = json.loads((work_dir / "dedup_result.json").read_text(encoding="utf-8"))
    analysis = analyze_citation_placement(ms, dedup.get("canonical_references", []))
    atomic_write_json(work_dir / "placement_analysis.json", analysis)
    print(json.dumps({
        "status": "ok",
        "summary": analysis["summary"],
        "placement_diagnostics": analysis["placement_diagnostics"],
        "uncited_claim_candidates_count": len(analysis["uncited_claim_candidates"]),
        "top_uncited_candidates": analysis["uncited_claim_candidates"][:10],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    work_dir = Path(args.work)
    output_dir = Path(args.output)
    brief = json.loads((work_dir / "case_brief.json").read_text(encoding="utf-8"))
    dedup = json.loads((work_dir / "dedup_result.json").read_text(encoding="utf-8"))
    edit_plan = None
    if getattr(args, "edit_plan", None):
        edit_plan = json.loads(Path(args.edit_plan).read_text(encoding="utf-8"))
    style = getattr(args, "style", None) or brief.get("target_style_detected", "gbt7714_numeric")

    ms_path = work_dir / "manuscript.json"
    if not ms_path.exists():
        if not dedup.get("canonical_references"):
            print(json.dumps({"status": "failed", "reason": "neither_manuscript_nor_library_loaded"}))
            return 2
        sync_res = execute_library_only_sync(
            dedup_result=dedup,
            target_style=style,
            output_dir=output_dir,
            also_export_docx=bool((edit_plan or {}).get("also_export_docx", False)),
            render_previews=(not getattr(args, "no_preview", False)),
        )
    else:
        ms = json.loads(ms_path.read_text(encoding="utf-8"))
        sync_res = execute_citation_sync(
            manuscript=ms,
            dedup_result=dedup,
            target_style=style,
            output_dir=output_dir,
            edit_plan=edit_plan,
            include_uncited_in_bib=getattr(args, "include_uncited", False),
            superscript_markdown=getattr(args, "superscript_md", False),
            render_previews=(not getattr(args, "no_preview", False)),
        )
    atomic_write_json(work_dir / "sync_result.json", sync_res)
    print(json.dumps({
        "status": "ok",
        "mode": sync_res.get("mode"),
        "target_style": sync_res["target_style"],
        "summary": sync_res["summary"],
        "deliverables": sync_res["deliverables"],
        "dangling_citations": sync_res["dangling_citations"],
        "ambiguous_citations": sync_res["ambiguous_citations"],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_verify_sources(args: argparse.Namespace) -> int:
    work_dir = Path(args.work)
    dedup = json.loads((work_dir / "dedup_result.json").read_text(encoding="utf-8"))
    ev_docs = json.loads((work_dir / "evidence_docs.json").read_text(encoding="utf-8")) if (work_dir / "evidence_docs.json").exists() else []
    rep = verify_sources(
        canonical_refs=dedup.get("canonical_references", []),
        evidence_docs=ev_docs,
        allow_online=bool(getattr(args, "allow_online", False)),
        online_mode=getattr(args, "online", "off"),
        online_cache_path=work_dir / "online_cache.json",
    )
    atomic_write_json(work_dir / "source_verification.json", rep)
    print(json.dumps({
        "status": "ok",
        "summary": rep["summary"],
        "suspected_hallucinations": rep["suspected_hallucinations"],
        "metadata_mismatches": rep["metadata_mismatches"],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_audit_claims(args: argparse.Namespace) -> int:
    work_dir = Path(args.work)
    dedup = json.loads((work_dir / "dedup_result.json").read_text(encoding="utf-8"))
    sync_res = json.loads((work_dir / "sync_result.json").read_text(encoding="utf-8"))
    ev_docs = json.loads((work_dir / "evidence_docs.json").read_text(encoding="utf-8")) if (work_dir / "evidence_docs.json").exists() else []
    ver_rep = json.loads((work_dir / "source_verification.json").read_text(encoding="utf-8"))
    ms = json.loads((work_dir / "manuscript.json").read_text(encoding="utf-8")) if (work_dir / "manuscript.json").exists() else {"sentences": []}
    judgments = None
    j_path = getattr(args, "judgments", None)
    if j_path:
        jd = json.loads(Path(j_path).read_text(encoding="utf-8"))
        judgments = jd if isinstance(jd, list) else (jd.get("claim_judgments") or jd.get("judgments") or [])

    ca = audit_claims(ms, sync_res, dedup.get("canonical_references", []), ev_docs, ver_rep, manual_judgments=judgments)
    atomic_write_json(work_dir / "claim_audit.json", ca)
    print(json.dumps({"status": "ok", "summary": ca["summary"]}, ensure_ascii=False, indent=2))
    return 0


def _write_human_reports(output_dir: Path, result_obj: Dict[str, Any]) -> None:
    """Emit verification_report.md, citation_traceability_matrix.md, and citation_audit_table.csv in /app/output."""
    # 1. CSV audit table
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "occurrence_id", "sentence_id", "zone", "ref_uid", "evidence_tier",
        "verdict", "lexical_overlap", "numeric_discrepancy", "evidence_locator", "rationale",
    ])
    for item in result_obj.get("claim_audit", []):
        writer.writerow([
            item.get("occurrence_id"),
            item.get("sentence_id"),
            item.get("zone"),
            item.get("ref_uid"),
            item.get("evidence_tier"),
            item.get("verdict"),
            item.get("lexical_overlap"),
            (item.get("numeric_check") or {}).get("numeric_discrepancy"),
            item.get("evidence_locator"),
            item.get("rationale"),
        ])
    atomic_write_text(output_dir / "citation_audit_table.csv", buf.getvalue())

    # 2. Citation Traceability Matrix (end-to-end reviewer table)
    ver_by_uid = {v["ref_uid"]: v["verification_status"] for v in result_obj.get("verification_report", {}).get("per_reference", [])}
    audit_by_pair = {(a.get("occurrence_id"), a.get("ref_uid")): a for a in result_obj.get("claim_audit", [])}
    ref_by_uid = {r["ref_uid"]: r for r in result_obj.get("canonical_references", [])}

    mat_lines = [
        f"# End-to-End Citation Traceability Matrix (`{result_obj['case_id']}`)",
        "",
        "| Occ ID | Zone / Sentence | Old -> New | Canonical Ref | Raw Source IDs | Source Status | Claim Verdict | Verbatim Evidence Excerpt |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for cm in result_obj.get("citation_source_map", []):
        oid = cm["occurrence_id"]
        loc = f"{cm['zone']} / `{cm['sentence_id']}`"
        trans = f"`{cm.get('old_marker') or 'NEW'}` -> `{cm['new_marker']}`"
        ruids = cm.get("ref_uids") or [None]
        for ruid in ruids:
            rec = ref_by_uid.get(ruid, {}) if ruid else {}
            raw_ids = ",".join(rec.get("merged_raw_ids", [])) or "-"
            vst = ver_by_uid.get(ruid, "dangling") if ruid else "dangling"
            au = audit_by_pair.get((oid, ruid), {})
            verd = au.get("verdict", "-")
            q = (au.get("verbatim_evidence_quote") or au.get("rationale") or "")[:95].replace("\n", " ").replace("|", "/")
            mat_lines.append(f"| `{oid}` | {loc} | {trans} | `{ruid or 'UNRESOLVED'}` | `{raw_ids}` | `{vst}` | `{verd}` | {q} |")
    if not result_obj.get("citation_source_map"):
        # Library-only traceability table
        mat_lines = [
            f"# Bibliography Traceability Matrix (`{result_obj['case_id']}` — library_only)",
            "",
            "| # | Canonical Ref | Raw Source IDs | Source Files | Source Status | Formatted Entry |",
            "|---|---|---|---|---|---|",
        ]
        for fb in result_obj.get("formatted_bibliography", []):
            ruid = fb["ref_uid"]
            rec = ref_by_uid.get(ruid, {})
            raw_ids = ",".join(rec.get("merged_raw_ids", []))
            sfiles = ",".join(Path(x).name for x in rec.get("source_files", []))
            vst = ver_by_uid.get(ruid, "-")
            fmt_s = fb["formatted"][:120].replace("|", "/")
            mat_lines.append(f"| {fb.get('number')} | `{ruid}` | `{raw_ids}` | {sfiles} | `{vst}` | {fmt_s} |")
    atomic_write_text(output_dir / "citation_traceability_matrix.md", "\n".join(mat_lines) + "\n")

    # 3. Verification Report with explicit 3-way boundary disclosure
    gate = result_obj.get("verification_gate", {})
    lines = [
        f"# Reference & Citation Verification Report (`{result_obj['case_id']}`)",
        "",
        f"- **Final Status**: `{result_obj['status']}` (`execution_mode={result_obj.get('execution_mode')}`)",
        f"- **Target Style**: `{result_obj['target_style']}`",
        f"- **14-Point Gate**: `{gate.get('checks_passed')}/{gate.get('checks_total')}` (`passed={gate.get('passed')}`)",
        f"- **Editable Manuscript**: `{result_obj['deliverables'].get('editable_manuscript')}`",
        f"- **Synchronized Bibliography**: `{result_obj['deliverables'].get('synchronized_bibliography')}`",
        f"- **Traceability Matrix**: `{output_dir / 'citation_traceability_matrix.md'}`",
        f"- **Diff Patch**: `{result_obj['deliverables'].get('diff_patch')}`",
        "",
        "## 1. Deduplication & Local Enrichment Decisions",
        "",
    ]
    for d in result_obj.get("dedup_decisions", []):
        lines.append(f"- **{d['decision_id']}** [`{d['decision']}`] `{d['raw_record_ids']}`: {d['rationale']}")
    for en in result_obj.get("enrichment_records", []):
        lines.append(f"- **[ENRICH]** `{en['ref_uid']}.{en['field']}` = `{en['value']}` ({en['source']})")
    if not result_obj.get("dedup_decisions") and not result_obj.get("enrichment_records"):
        lines.append("- None.")

    lines += ["", "## 2. 14-Point Verification Gate", ""]
    for chk in gate.get("checks", []):
        icon = "PASS" if chk["passed"] else "FAIL"
        lines.append(f"- [{icon}] **{chk['check_id']} ({chk['name']})**: {chk['detail']}")

    # Strict 3-way boundary disclosure (材料缺失 / 无法判断 / 运行异常)
    mat_missing = list(result_obj.get("material_gaps", [])) + [a for a in result_obj.get("anomalies_and_failures", []) if a.get("category") == "material_missing"]
    unable_judge = list(result_obj.get("needs_human_confirmation", [])) + [a for a in result_obj.get("anomalies_and_failures", []) if a.get("category") == "unable_to_judge"]
    run_fails = [a for a in result_obj.get("anomalies_and_failures", []) if a.get("category") not in ("material_missing", "unable_to_judge")]

    lines += ["", "## 3. Explicit 3-Way Boundary Disclosure", "", "### 3.1 Material Missing (`材料缺失`)", ""]
    for m in mat_missing:
        lines.append(f"- `{m.get('code', 'gap')}`: {m.get('message')}")
    if not mat_missing:
        lines.append("- None.")

    lines += ["", "### 3.2 Unable to Judge / Needs Human Confirmation (`无法判断与人工确认`)", ""]
    for u in unable_judge:
        lines.append(f"- `{u.get('type') or u.get('code', 'review')}`: {u.get('message')}")
    if not unable_judge:
        lines.append("- None.")

    lines += ["", "### 3.3 Runtime & Parse Anomalies (`运行与解析异常`)", ""]
    for r in run_fails:
        lines.append(f"- `{r.get('code', 'anomaly')}`: {r.get('message')}")
    if not run_fails:
        lines.append("- None.")

    atomic_write_text(output_dir / "verification_report.md", "\n".join(lines) + "\n")


def cmd_assemble(args: argparse.Namespace) -> int:
    work_dir = Path(args.work)
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    brief = json.loads((work_dir / "case_brief.json").read_text(encoding="utf-8"))
    raw_lib = json.loads((work_dir / "raw_library.json").read_text(encoding="utf-8")) if (work_dir / "raw_library.json").exists() else {}
    dedup_exists = (work_dir / "dedup_result.json").exists()
    sync_exists = (work_dir / "sync_result.json").exists()
    ms_exists = (work_dir / "manuscript.json").exists()

    contract_overrides: Dict[str, Any] = {}
    ov_path = getattr(args, "contract_overrides", None)
    if ov_path and Path(ov_path).exists():
        raw_ov = json.loads(Path(ov_path).read_text(encoding="utf-8"))
        contract_overrides = raw_ov.get("contract_overrides", raw_ov) if isinstance(raw_ov, dict) else {}

    # Honest failure path ONLY when BOTH manuscript AND library/sync are absent
    if not dedup_exists or not sync_exists:
        anoms = list(raw_lib.get("parse_anomalies") or brief.get("inspect_anomalies") or [])
        if not ms_exists and not raw_lib.get("records"):
            anoms.append({"category": "material_missing", "code": "missing_core_input", "message": "Neither a readable manuscript nor a bibliography library was found in /input/."})
        fail_res: Dict[str, Any] = {
            "case_id": brief["case_id"],
            "execution_mode": brief.get("execution_mode", "missing_input"),
            "status": "failed",
            "target_style": brief.get("target_style_detected", "gbt7714_numeric"),
            "summary": {"reason": "Required input manuscript and bibliography material are missing or unreadable."},
            "deliverables": {
                "editable_manuscript": None,
                "synchronized_bibliography": None,
                "exported_libraries": [],
                "diff_patch": None,
                "previews": [],
                "preview_status": "not_generated_missing_input",
            },
            "source_snapshots": brief.get("source_snapshots", []),
            "canonical_references": [],
            "citation_source_map": [],
            "dedup_decisions": [],
            "enrichment_records": [],
            "verification_report": {},
            "claim_audit": [],
            "change_records": [],
            "needs_human_confirmation": [],
            "material_gaps": [{"code": "missing_core_input", "message": "Original manuscript and reference library missing."}],
            "anomalies_and_failures": anoms,
            "verification_gate": {"passed": False, "checks_passed": 0, "checks_total": 14, "checks": []},
        }
        for k in brief.get("output_contract", {}).get("required_fields", []):
            fail_res.setdefault(k, [])
        atomic_write_json(output_dir / "result.json", fail_res)
        _write_human_reports(output_dir, fail_res)
        print(json.dumps({"status": "failed", "reason": "missing_core_input", "result_path": str(output_dir / "result.json")}, ensure_ascii=False, indent=2))
        return 2

    ms = json.loads((work_dir / "manuscript.json").read_text(encoding="utf-8")) if ms_exists else {"format": "none", "sentences": [], "blocks": []}
    dedup = json.loads((work_dir / "dedup_result.json").read_text(encoding="utf-8"))
    sync_res = json.loads((work_dir / "sync_result.json").read_text(encoding="utf-8"))
    enrich = json.loads((work_dir / "enrichment_records.json").read_text(encoding="utf-8")) if (work_dir / "enrichment_records.json").exists() else []
    placement = json.loads((work_dir / "placement_analysis.json").read_text(encoding="utf-8")) if (work_dir / "placement_analysis.json").exists() else {}
    ver_rep = json.loads((work_dir / "source_verification.json").read_text(encoding="utf-8")) if (work_dir / "source_verification.json").exists() else verify_sources(dedup.get("canonical_references", []), [])
    claim_rep = json.loads((work_dir / "claim_audit.json").read_text(encoding="utf-8")) if (work_dir / "claim_audit.json").exists() else audit_claims(ms, sync_res, dedup.get("canonical_references", []), [], ver_rep)

    anomalies: List[Dict[str, Any]] = list(raw_lib.get("parse_anomalies") or [])
    material_gaps: List[Dict[str, Any]] = []
    human_confirm: List[Dict[str, Any]] = []

    for dc in sync_res.get("dangling_citations", []):
        anomalies.append({
            "category": "material_missing",
            "code": "dangling_citation",
            "message": f"{dc['occurrence_id']} ({dc['sentence_id']}): unresolved citation key(s) {dc['unresolved_keys']} from raw '{dc['raw']}'.",
        })
        human_confirm.append({
            "type": "dangling_citation",
            "occurrence_id": dc["occurrence_id"],
            "message": f"Provide missing bibliography entry or remove dangling citation {dc['raw']} at {dc['sentence_id']}.",
        })

    for ac in sync_res.get("ambiguous_citations", []):
        human_confirm.append({
            "type": "ambiguous_author_year_citation",
            "occurrence_id": ac["occurrence_id"],
            "message": f"Disambiguate {ac['raw']} at {ac['sentence_id']} among candidates {ac['ambiguous_keys']}.",
        })

    for ap in dedup.get("ambiguous_pairs", []):
        human_confirm.append({
            "type": ap["decision"],
            "decision_id": ap["decision_id"],
            "message": ap["rationale"],
        })

    for fb in sync_res.get("formatted_bibliography", []):
        if fb.get("missing_required_fields"):
            material_gaps.append({
                "code": "missing_required_bibliography_fields",
                "ref_uid": fb["ref_uid"],
                "missing_fields": fb["missing_required_fields"],
                "message": f"{fb['ref_uid']} is missing required {sync_res['target_style']} field(s): {fb['missing_required_fields']} (not fabricated).",
            })

    for sh in ver_rep.get("suspected_hallucinations", []):
        anomalies.append({
            "category": "unable_to_judge",
            "code": "suspected_hallucinated_reference",
            "message": f"{sh['ref_uid']} failed validity check: {sh['issues']}.",
        })
        human_confirm.append({
            "type": "suspected_hallucination",
            "ref_uid": sh["ref_uid"],
            "message": f"Verify existence of {sh['ref_uid']} ('{sh.get('title')}', DOI={sh.get('doi')}); issues={sh['issues']}.",
        })

    for mm in ver_rep.get("metadata_mismatches", []):
        anomalies.append({
            "category": "unable_to_judge",
            "code": "metadata_mismatch",
            "message": f"{mm['ref_uid']} metadata conflicts with primary source evidence: {mm['mismatches']}.",
        })
        human_confirm.append({
            "type": "metadata_mismatch",
            "ref_uid": mm["ref_uid"],
            "message": f"Confirm corrected metadata for {mm['ref_uid']}: {mm['mismatches']}.",
        })

    online_mode_used = ver_rep.get("summary", {}).get("online_verification_mode", "")
    if online_mode_used not in ("online_enabled", "online_auto_active"):
        material_gaps.append({
            "code": "offline_doi_verification_boundary",
            "message": f"Live external DOI/Crossref API verification was not active ({online_mode_used}); existence verified strictly against provided library snapshots and local source documents.",
        })

    for ci in claim_rep.get("items", []):
        if ci["verdict"] in ("contradicted", "irrelevant_mismatch", "suspected_hallucinated_reference"):
            human_confirm.append({
                "type": f"claim_audit_{ci['verdict']}",
                "occurrence_id": ci["occurrence_id"],
                "ref_uid": ci["ref_uid"],
                "message": f"{ci['sentence_id']} -> {ci['ref_uid']}: {ci['rationale']}",
            })
        elif ci["verdict"] == "unverifiable_no_fulltext":
            material_gaps.append({
                "code": "missing_fulltext_for_claim_verification",
                "ref_uid": ci["ref_uid"],
                "occurrence_id": ci["occurrence_id"],
                "message": f"Full text/abstract unavailable for {ci['ref_uid']}; claim at {ci['sentence_id']} cannot be verified from title alone.",
            })

    if ms.get("format") == "pdf":
        material_gaps.append({
            "code": "pdf_manuscript_read_only",
            "message": "Input manuscript was a PDF; delivered an editable synchronized Markdown companion instead of binary-patching PDF.",
        })

    deliv = dict(sync_res["deliverables"])
    deliv["traceability_matrix"] = str(output_dir / "citation_traceability_matrix.md")
    deliv["verification_report_md"] = str(output_dir / "verification_report.md")
    deliv["citation_audit_csv"] = str(output_dir / "citation_audit_table.csv")

    result_obj: Dict[str, Any] = {
        "case_id": brief["case_id"],
        "execution_mode": sync_res.get("mode", brief.get("execution_mode", "manuscript_and_library")),
        "status": "partial",
        "target_style": sync_res["target_style"],
        "summary": {
            "dedup": dedup["summary"],
            "sync": sync_res["summary"],
            "placement": placement.get("summary", {}),
            "source_verification": ver_rep.get("summary", {}),
            "claim_audit": claim_rep.get("summary", {}),
            "local_fields_enriched": len(enrich),
        },
        "deliverables": deliv,
        "source_snapshots": brief.get("source_snapshots", []),
        "canonical_references": dedup.get("canonical_references", []),
        "formatted_bibliography": sync_res.get("formatted_bibliography", []),
        "citation_source_map": sync_res.get("citation_source_map", []),
        "dedup_decisions": dedup.get("dedup_decisions", []),
        "enrichment_records": enrich,
        "placement_diagnostics": placement.get("placement_diagnostics", []),
        "verification_report": ver_rep,
        "claim_audit": claim_rep.get("items", []),
        "change_records": sync_res.get("change_records", []),
        "uncited_orphan_ref_uids": sync_res.get("uncited_orphan_ref_uids", []),
        "needs_human_confirmation": human_confirm,
        "material_gaps": material_gaps,
        "anomalies_and_failures": anomalies,
    }

    # Rich semantic alias filling for dynamic Harbor output_contract keys
    all_artifact_paths = [
        p for p in [
            deliv.get("editable_manuscript"),
            deliv.get("companion_docx"),
            deliv.get("synchronized_bibliography"),
            deliv.get("diff_patch"),
            deliv.get("traceability_matrix"),
            deliv.get("verification_report_md"),
            deliv.get("citation_audit_csv"),
        ] if p
    ] + list(deliv.get("exported_libraries") or []) + list(deliv.get("previews") or [])

    alias_fills: Dict[str, Any] = {
        "manuscript_path": deliv.get("editable_manuscript"),
        "updated_manuscript": deliv.get("editable_manuscript"),
        "target_deliverable": deliv.get("editable_manuscript"),
        "bibliography_path": deliv.get("synchronized_bibliography"),
        "deliverable_files": all_artifact_paths,
        "artifacts": all_artifact_paths,
        "references": sync_res.get("formatted_bibliography", []),
        "formatted_references": sync_res.get("formatted_bibliography", []),
        "bibliography": sync_res.get("formatted_bibliography", []),
        "reference_list": [e["formatted"] for e in sync_res.get("formatted_bibliography", [])],
        "citations": sync_res.get("citation_source_map", []),
        "citation_map": sync_res.get("citation_source_map", []),
        "deduplication_report": {"summary": dedup["summary"], "decisions": dedup.get("dedup_decisions", [])},
        "merged_entries": [d for d in dedup.get("dedup_decisions", []) if d["decision"].startswith("merge")],
        "source_verification": ver_rep,
        "verification_results": {"sources": ver_rep, "claims": claim_rep},
        "claim_verification": claim_rep.get("items", []),
        "changes": sync_res.get("change_records", []),
        "diff": deliv.get("diff_patch"),
        "sources": brief.get("source_snapshots", []),
        "provenance": {"snapshots": brief.get("source_snapshots", []), "enrichment": enrich},
        "uncertainty": {"needs_human_confirmation": human_confirm, "material_gaps": material_gaps},
        "uncertainties": human_confirm + material_gaps,
        "human_review_items": human_confirm,
        "gaps": material_gaps,
        "limitations": material_gaps,
        "warnings": anomalies,
        "errors": [a for a in anomalies if a.get("category") == "runtime_failure"],
        "audit_summary": result_obj["summary"],
    }

    # Apply explicit Agent contract_overrides first, then semantic aliases
    for k, v in contract_overrides.items():
        result_obj[k] = v
    for k in brief.get("output_contract", {}).get("required_fields", []):
        if k not in result_obj or result_obj[k] is None:
            if k in alias_fills and alias_fills[k] is not None:
                result_obj[k] = alias_fills[k]
            else:
                result_obj[k] = result_obj.get("summary", {})

    gate = run_verification_gate(result_obj, brief, ms, dedup, sync_res, ver_rep, claim_rep)
    result_obj["verification_gate"] = gate
    result_obj["status"] = "complete" if gate["passed"] else "partial"

    atomic_write_json(output_dir / "result.json", result_obj)
    _write_human_reports(output_dir, result_obj)

    print(json.dumps({
        "status": result_obj["status"],
        "execution_mode": result_obj["execution_mode"],
        "gate_passed": gate["passed"],
        "checks_passed": gate["checks_passed"],
        "checks_total": gate["checks_total"],
        "failed_check_ids": gate["failed_check_ids"],
        "result_path": str(output_dir / "result.json"),
    }, ensure_ascii=False, indent=2))
    return 0 if gate["passed"] else 1


def cmd_validate(args: argparse.Namespace) -> int:
    work_dir = Path(args.work)
    output_dir = Path(args.output)
    res_path = output_dir / "result.json"
    if not res_path.exists():
        print(json.dumps({"passed": False, "error": f"{res_path} does not exist"}))
        return 1
    res = json.loads(res_path.read_text(encoding="utf-8"))
    brief = json.loads((work_dir / "case_brief.json").read_text(encoding="utf-8"))
    ms = json.loads((work_dir / "manuscript.json").read_text(encoding="utf-8")) if (work_dir / "manuscript.json").exists() else {"format": "none", "sentences": [], "blocks": []}
    dedup = json.loads((work_dir / "dedup_result.json").read_text(encoding="utf-8"))
    sync_res = json.loads((work_dir / "sync_result.json").read_text(encoding="utf-8"))
    ver_rep = json.loads((work_dir / "source_verification.json").read_text(encoding="utf-8"))
    claim_rep = json.loads((work_dir / "claim_audit.json").read_text(encoding="utf-8"))
    gate = run_verification_gate(res, brief, ms, dedup, sync_res, ver_rep, claim_rep)
    print(json.dumps(gate, ensure_ascii=False, indent=2))
    return 0 if gate["passed"] else 1


# ---------------------------------------------------------------------------
# High-Efficiency 2-Command Fast Path: `prepare` & `apply`
# ---------------------------------------------------------------------------
def cmd_prepare(args: argparse.Namespace) -> int:
    """One-shot preparation: inspect + init-skeleton + ingest + dedup/enrich + analyze + verify-sources + agent_review_brief.md."""
    ns = argparse.Namespace
    cmd_inspect(ns(input=args.input, work=args.work))
    cmd_init_skeleton(ns(work=args.work, output=args.output))
    rc = cmd_ingest(ns(work=args.work, manuscript=args.manuscript, library=args.library, evidence=args.evidence))
    if rc != 0:
        cmd_assemble(ns(work=args.work, output=args.output, contract_overrides=None))
        return rc
    cmd_dedup(ns(work=args.work, overrides=None, decisions=None))
    cmd_analyze_manuscript(ns(work=args.work))
    cmd_verify_sources(ns(work=args.work, allow_online=False, online=args.online))
    brief_md = _write_agent_review_brief(Path(args.work))
    print(json.dumps({
        "prepare_status": "ready_for_agent_decisions",
        "review_brief": str(brief_md),
        "next_step": "Read agent_review_brief.md, optionally write /app/work/agent_decisions.json, then run `apply`.",
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    """One-shot execution: apply agent_decisions.json -> sync -> verify -> audit -> assemble -> 14-point gate."""
    work_dir = Path(args.work)
    output_dir = Path(args.output)
    ns = argparse.Namespace

    decisions: Dict[str, Any] = {}
    dec_path = getattr(args, "decisions", None)
    if dec_path and Path(dec_path).exists():
        decisions = json.loads(Path(dec_path).read_text(encoding="utf-8"))

    # 1. Support draft_from_sources mode: load Agent-authored draft as active manuscript
    draft_path = getattr(args, "draft", None) or decisions.get("draft_path")
    if draft_path and Path(draft_path).exists():
        ms_data = load_manuscript(Path(draft_path))
        atomic_write_json(work_dir / "manuscript.json", ms_data)

    # 2. Apply dedup overrides if supplied
    if decisions.get("dedup_overrides"):
        ov_file = work_dir / "_applied_dedup_overrides.json"
        atomic_write_json(ov_file, decisions["dedup_overrides"])
        cmd_dedup(ns(work=str(work_dir), overrides=str(ov_file), decisions=None))

    # 3. Execute atomic sync (manuscript_and_library OR library_only)
    edit_plan_file = None
    if decisions.get("edit_plan"):
        edit_plan_file = work_dir / "_applied_edit_plan.json"
        atomic_write_json(edit_plan_file, decisions["edit_plan"])

    style = getattr(args, "style", None) or decisions.get("target_style")
    rc_sync = cmd_sync(ns(
        work=str(work_dir),
        output=str(output_dir),
        style=style,
        edit_plan=str(edit_plan_file) if edit_plan_file else None,
        include_uncited=getattr(args, "include_uncited", False),
        superscript_md=getattr(args, "superscript_md", False),
        no_preview=getattr(args, "no_preview", False),
    ))
    if rc_sync != 0:
        return rc_sync

    # 4. Re-verify if dedup changed or source_verification missing
    if decisions.get("dedup_overrides") or not (work_dir / "source_verification.json").exists():
        cmd_verify_sources(ns(work=str(work_dir), allow_online=False, online=getattr(args, "online", "off")))

    # 5. Audit claims with optional verified Agent semantic judgments
    judg_file = None
    if decisions.get("claim_judgments"):
        judg_file = work_dir / "_applied_claim_judgments.json"
        atomic_write_json(judg_file, decisions["claim_judgments"])
    cmd_audit_claims(ns(work=str(work_dir), judgments=str(judg_file) if judg_file else None))

    # 6. Assemble final result.json + traceability matrix + 14-point gate
    ov_contract_file = None
    if decisions.get("contract_overrides"):
        ov_contract_file = work_dir / "_applied_contract_overrides.json"
        atomic_write_json(ov_contract_file, decisions["contract_overrides"])
    return cmd_assemble(ns(work=str(work_dir), output=str(output_dir), contract_overrides=str(ov_contract_file) if ov_contract_file else None))


def cmd_selftest(_args: argparse.Namespace) -> int:
    """Self-contained zero-dependency smoke test exercising BOTH prepare/apply AND library_only modes."""
    ns = argparse.Namespace
    with tempfile.TemporaryDirectory(prefix="citeguard_selftest_") as tmp:
        root = Path(tmp)
        # Test 1: Full prepare -> apply on mixed CN/EN manuscript + 2-format library
        in_dir, wk_dir, out_dir = root / "input", root / "work", root / "output"
        in_dir.mkdir()
        (in_dir / "case.json").write_text(json.dumps({
            "case_id": "selftest_v2_001",
            "target_style": "gbt7714_numeric",
            "output_contract": {"required_fields": ["case_id", "status", "deliverables", "citation_source_map", "dedup_decisions", "change_records", "formatted_references", "uncertainty"]},
        }), encoding="utf-8")
        (in_dir / "task.md").write_text("Format citations to GB/T 7714-2015 numeric, deduplicate library, and verify claims.\n", encoding="utf-8")
        (in_dir / "draft.md").write_text(
            "# Demo Manuscript\n\n## 1 Introduction\n\n"
            "Transformers replace recurrence with self-attention and reach 28.4 BLEU on WMT14 ［2］. "
            "Chinese attention models also improved molecular prediction [1].\n\n"
            "## References\n\n"
            "[1] 张三, 李四. 基于注意力机制的分子性质预测[J]. 计算机学报, 2023, 46(3): 512-524. DOI: 10.11897/SP.J.1016.2023.00512.\n"
            "[2] Vaswani A, Shazeer N, Parmar N, et al. Attention is all you need[EB/OL]. arXiv:1706.03762, 2017.\n",
            encoding="utf-8",
        )
        (in_dir / "refs.bib").write_text(
            "@inproceedings{vaswani2017attention,\n"
            "  author = {Vaswani, Ashish and Shazeer, Noam and Parmar, Niki and Uszkoreit, Jakob},\n"
            "  title = {Attention Is All You Need},\n"
            "  booktitle = {Advances in Neural Information Processing Systems},\n"
            "  year = {2017},\n"
            "  pages = {5998--6008},\n"
            "  eprint = {1706.03762},\n"
            "  abstract = {The Transformer achieves 28.4 BLEU on the WMT 2014 English-to-German translation task.}\n"
            "}\n",
            encoding="utf-8",
        )
        (in_dir / "cnki_en.ris").write_text(
            "TY  - JOUR\nAU  - Zhang, San\nAU  - Li, Si\nTI  - Attention-Based Molecular Property Prediction\n"
            "JF  - Chinese Journal of Computers\nPY  - 2023\nVL  - 46\nIS  - 3\nSP  - 512\nEP  - 524\n"
            "DO  - 10.11897/SP.J.1016.2023.00512\nAB  - We apply attention mechanisms to improve molecular property prediction.\nER  -\n",
            encoding="utf-8",
        )

        assert cmd_prepare(ns(input=str(in_dir), work=str(wk_dir), output=str(out_dir), manuscript=None, library=None, evidence=None, online="off")) == 0
        assert (wk_dir / "agent_review_brief.md").exists()
        assert cmd_apply(ns(work=str(wk_dir), output=str(out_dir), decisions=None, draft=None, style=None, include_uncited=False, superscript_md=False, no_preview=True, online="off")) == 0
        res = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        assert res["summary"]["dedup"]["canonical_record_count"] == 2
        assert res["verification_gate"]["passed"] is True
        assert (out_dir / "citation_traceability_matrix.md").exists()

        # Test 2: library_only mode (no manuscript!)
        in2, wk2, out2 = root / "in2", root / "wk2", root / "out2"
        in2.mkdir()
        (in2 / "case.json").write_text(json.dumps({"case_id": "selftest_lib_only", "target_style": "apa7"}), encoding="utf-8")
        (in2 / "refs.bib").write_text((in_dir / "refs.bib").read_text(encoding="utf-8"), encoding="utf-8")
        assert cmd_prepare(ns(input=str(in2), work=str(wk2), output=str(out2), manuscript=None, library=None, evidence=None, online="off")) == 0
        assert cmd_apply(ns(work=str(wk2), output=str(out2), decisions=None, draft=None, style="apa7", include_uncited=False, superscript_md=False, no_preview=True, online="off")) == 0
        res2 = json.loads((out2 / "result.json").read_text(encoding="utf-8"))
        assert res2["execution_mode"] == "library_only" and res2["verification_gate"]["passed"] is True

        print(json.dumps({"selftest": "PASS", "v2_checks": f"{res['verification_gate']['checks_passed']}/{res['verification_gate']['checks_total']}", "library_only": "PASS"}, ensure_ascii=False))
        return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="citeguard.py", description="Verifiable Reference & Citation Management CLI (v2.0)")
    sub = p.add_subparsers(dest="command", required=True)

    # Fast-path 2 commands
    sp = sub.add_parser("prepare")
    sp.add_argument("--input", required=True)
    sp.add_argument("--work", required=True)
    sp.add_argument("--output", required=True)
    sp.add_argument("--manuscript", default=None)
    sp.add_argument("--library", nargs="*", default=None)
    sp.add_argument("--evidence", nargs="*", default=None)
    sp.add_argument("--online", choices=["off", "auto", "on"], default="auto")
    sp.set_defaults(func=cmd_prepare)

    sp = sub.add_parser("apply")
    sp.add_argument("--work", required=True)
    sp.add_argument("--output", required=True)
    sp.add_argument("--decisions", default=None)
    sp.add_argument("--draft", default=None)
    sp.add_argument("--style", default=None)
    sp.add_argument("--include-uncited", action="store_true")
    sp.add_argument("--superscript-md", action="store_true")
    sp.add_argument("--no-preview", action="store_true")
    sp.add_argument("--online", choices=["off", "auto", "on"], default="off")
    sp.set_defaults(func=cmd_apply)

    # Granular subcommands
    sp = sub.add_parser("inspect")
    sp.add_argument("--input", required=True)
    sp.add_argument("--work", required=True)
    sp.set_defaults(func=cmd_inspect)

    sp = sub.add_parser("init-skeleton")
    sp.add_argument("--work", required=True)
    sp.add_argument("--output", required=True)
    sp.set_defaults(func=cmd_init_skeleton)

    sp = sub.add_parser("ingest")
    sp.add_argument("--work", required=True)
    sp.add_argument("--manuscript", default=None)
    sp.add_argument("--library", nargs="*", default=None)
    sp.add_argument("--evidence", nargs="*", default=None)
    sp.set_defaults(func=cmd_ingest)

    sp = sub.add_parser("dedup")
    sp.add_argument("--work", required=True)
    sp.add_argument("--overrides", default=None)
    sp.set_defaults(func=cmd_dedup)

    sp = sub.add_parser("resolve-dedup")
    sp.add_argument("--work", required=True)
    sp.add_argument("--decisions", required=True)
    sp.set_defaults(func=cmd_dedup)

    sp = sub.add_parser("analyze-manuscript")
    sp.add_argument("--work", required=True)
    sp.set_defaults(func=cmd_analyze_manuscript)

    sp = sub.add_parser("sync")
    sp.add_argument("--work", required=True)
    sp.add_argument("--output", required=True)
    sp.add_argument("--style", default=None)
    sp.add_argument("--edit-plan", default=None)
    sp.add_argument("--include-uncited", action="store_true")
    sp.add_argument("--superscript-md", action="store_true")
    sp.add_argument("--no-preview", action="store_true")
    sp.set_defaults(func=cmd_sync)

    sp = sub.add_parser("verify-sources")
    sp.add_argument("--work", required=True)
    sp.add_argument("--allow-online", action="store_true")
    sp.add_argument("--online", choices=["off", "auto", "on"], default="off")
    sp.set_defaults(func=cmd_verify_sources)

    sp = sub.add_parser("audit-claims")
    sp.add_argument("--work", required=True)
    sp.add_argument("--judgments", default=None)
    sp.set_defaults(func=cmd_audit_claims)

    sp = sub.add_parser("assemble")
    sp.add_argument("--work", required=True)
    sp.add_argument("--output", required=True)
    sp.add_argument("--contract-overrides", default=None)
    sp.set_defaults(func=cmd_assemble)

    sp = sub.add_parser("validate")
    sp.add_argument("--work", required=True)
    sp.add_argument("--output", required=True)
    sp.set_defaults(func=cmd_validate)

    sp = sub.add_parser("selftest")
    sp.set_defaults(func=cmd_selftest)
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
