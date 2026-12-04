#!/usr/bin/env python3
"""Universal multi-format bibliography parser, evidence loader, and lossless exporter.

Supports BibTeX (.bib), RIS (.ris), EndNote Tagged (.enw), CNKI RefWorks/NoteExpress (.txt),
PubMed NBIB (.nbib/.medline), CSL-JSON & generic JSON (.json), CSV/TSV (.csv/.tsv),
JATS/EndNote XML (.xml), plain-text numbered reference lists (.txt/.md), and local
full-text source documents (PDF/MD/TXT/XML) for verification.
"""

from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from common import (
    canonicalize_arxiv,
    canonicalize_doi,
    canonicalize_pmcid,
    canonicalize_pmid,
    detect_language,
    extract_metadata_from_text_header,
    extract_pdf_text_pages,
    extract_year,
    is_preprint_record,
    load_resource,
    map_source_type,
    normalize_pages,
    read_text_safely,
    sha256_file,
    sha256_text,
    split_author_list,
    strip_latex,
)


def _finalize_record(
    raw_id: str,
    source_file: str,
    source_format: str,
    line_start: int,
    line_end: int,
    raw_snippet: str,
    fields: Dict[str, Any],
    source_key: Optional[str] = None,
    parse_warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    title = strip_latex(str(fields.get("title") or "")).strip(" .")
    venue = strip_latex(str(fields.get("venue") or "")).strip(" .")
    doi_raw = str(fields.get("doi") or "").strip() or None
    doi = canonicalize_doi(doi_raw)
    arxiv_raw = fields.get("arxiv_id") or fields.get("eprint") or fields.get("url") or doi_raw or venue or ""
    arxiv_id = canonicalize_arxiv(str(arxiv_raw))
    pmid = canonicalize_pmid(fields.get("pmid"))
    pmcid = canonicalize_pmcid(fields.get("pmcid"))
    year = extract_year(fields.get("year"))
    pages = normalize_pages(fields.get("pages"))
    authors = split_author_list(fields.get("authors"))
    raw_type = str(fields.get("doc_type") or "")
    has_pub_loc = bool(fields.get("volume") or pages)
    doc_type, gbt_code = map_source_type(raw_type, venue=venue, doi=doi, arxiv_id=arxiv_id, has_pub_locator=has_pub_loc)
    preprint = (doc_type == "preprint")
    if preprint and not venue and arxiv_id:
        venue = f"arXiv:{arxiv_id}"
    lang_probe = f"{title} {venue} " + " ".join(a.get("raw", "") for a in authors[:3])
    language = detect_language(lang_probe)
    url = str(fields.get("url") or "").strip() or None
    abstract = strip_latex(str(fields.get("abstract") or "")).strip() or None
    keywords_raw = fields.get("keywords")
    if isinstance(keywords_raw, list):
        keywords = [strip_latex(str(k)).strip() for k in keywords_raw if str(k).strip()]
    elif isinstance(keywords_raw, str) and keywords_raw.strip():
        keywords = [k.strip() for k in re.split(r"[;；,，]+", keywords_raw) if k.strip()]
    else:
        keywords = []

    rec = {
        "raw_id": raw_id,
        "source_key": str(source_key).strip() if source_key is not None and str(source_key).strip() else None,
        "source_file": source_file,
        "source_format": source_format,
        "source_line_start": line_start,
        "source_line_end": line_end,
        "raw_sha256": sha256_text(raw_snippet),
        "doc_type": doc_type,
        "gbt_type_code": gbt_code,
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue or None,
        "volume": str(fields.get("volume") or "").strip() or None,
        "issue": str(fields.get("issue") or "").strip() or None,
        "pages": pages,
        "publisher": strip_latex(str(fields.get("publisher") or "")).strip() or None,
        "address": strip_latex(str(fields.get("address") or "")).strip() or None,
        "editor": strip_latex(str(fields.get("editor") or "")).strip() or None,
        "doi": doi,
        "doi_raw": doi_raw,
        "arxiv_id": arxiv_id,
        "pmid": pmid,
        "pmcid": pmcid,
        "isbn_issn": str(fields.get("isbn_issn") or "").strip() or None,
        "url": url,
        "access_date": str(fields.get("access_date") or "").strip() or None,
        "abstract": abstract,
        "keywords": keywords,
        "language": language,
        "is_preprint": preprint,
        "raw_snippet": raw_snippet[:1500],
        "parse_warnings": list(parse_warnings or []),
    }
    return rec


# ---------------------------------------------------------------------------
# 1. BibTeX Parser (brace/quote state machine with @string macro expansion)
# ---------------------------------------------------------------------------
def parse_bibtex(text: str, source_file: str, start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    macros: Dict[str, str] = {
        "jan": "January", "feb": "February", "mar": "March", "apr": "April",
        "may": "May", "jun": "June", "jul": "July", "aug": "August",
        "sep": "September", "oct": "October", "nov": "November", "dec": "December",
    }

    n = len(text)
    pos = 0
    rec_num = start_idx

    def line_of(offset: int) -> int:
        return text.count("\n", 0, offset) + 1

    while pos < n:
        at = text.find("@", pos)
        if at == -1:
            break
        m = re.match(r"@([A-Za-z]+)\s*([{(])", text[at:])
        if not m:
            pos = at + 1
            continue
        entry_type = m.group(1).lower()
        open_ch = m.group(2)
        close_ch = "}" if open_ch == "{" else ")"
        body_start = at + m.end()
        depth = 1
        i = body_start
        in_quote = False
        while i < n and depth > 0:
            ch = text[i]
            if ch == '"' and (i == 0 or text[i - 1] != "\\"):
                in_quote = not in_quote
            elif not in_quote:
                if ch == open_ch:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
            i += 1
        if depth != 0:
            anomalies.append({
                "category": "runtime_or_parse_anomaly",
                "code": "malformed_bibtex_unclosed_entry",
                "source_file": source_file,
                "line": line_of(at),
                "message": f"Unclosed BibTeX @{entry_type} entry starting at line {line_of(at)}.",
            })
            break

        body = text[body_start : i - 1]
        raw_snippet = text[at:i]
        l_start, l_end = line_of(at), line_of(i - 1)
        pos = i

        if entry_type in ("comment", "preamble"):
            continue
        if entry_type == "string":
            sm = re.match(r'\s*([A-Za-z0-9_\-]+)\s*=\s*[{"](.*)[}"]\s*$', body, re.S)
            if sm:
                macros[sm.group(1).lower()] = sm.group(2).strip()
            continue

        # Split citation key from fields
        comma_idx = body.find(",")
        if comma_idx == -1:
            anomalies.append({
                "category": "runtime_or_parse_anomaly",
                "code": "malformed_bibtex_missing_comma",
                "source_file": source_file,
                "line": l_start,
                "message": f"BibTeX @{entry_type} entry at line {l_start} has no key/field separator.",
            })
            continue
        cite_key = body[:comma_idx].strip()
        field_text = body[comma_idx + 1 :]

        # Parse key = value pairs with brace/quote awareness
        raw_fields: Dict[str, str] = {}
        fi = 0
        fn = len(field_text)
        warnings: List[str] = []
        while fi < fn:
            while fi < fn and field_text[fi] in " \t\r\n,":
                fi += 1
            if fi >= fn:
                break
            km = re.match(r"([A-Za-z0-9_\-]+)\s*=\s*", field_text[fi:])
            if not km:
                # Skip to next comma or newline
                nxt = field_text.find("\n", fi)
                warnings.append(f"skipped_unparseable_field_fragment_near_line_{l_start}")
                if nxt == -1:
                    break
                fi = nxt + 1
                continue
            fkey = km.group(1).lower()
            fi += km.end()
            # Value may be concatenated with '#'
            val_parts: List[str] = []
            while fi < fn:
                while fi < fn and field_text[fi] in " \t\r\n":
                    fi += 1
                if fi >= fn:
                    break
                if field_text[fi] == "{":
                    d = 1
                    vs = fi + 1
                    fi += 1
                    while fi < fn and d > 0:
                        if field_text[fi] == "{" and field_text[fi - 1] != "\\":
                            d += 1
                        elif field_text[fi] == "}" and field_text[fi - 1] != "\\":
                            d -= 1
                        fi += 1
                    val_parts.append(field_text[vs : fi - 1])
                elif field_text[fi] == '"':
                    vs = fi + 1
                    fi += 1
                    d = 0
                    while fi < fn:
                        if field_text[fi] == "{" and field_text[fi - 1] != "\\":
                            d += 1
                        elif field_text[fi] == "}" and field_text[fi - 1] != "\\":
                            d = max(0, d - 1)
                        elif field_text[fi] == '"' and d == 0 and field_text[fi - 1] != "\\":
                            break
                        fi += 1
                    val_parts.append(field_text[vs:fi])
                    fi += 1
                else:
                    bm = re.match(r"([^,#\r\n]+)", field_text[fi:])
                    if bm:
                        tok = bm.group(1).strip()
                        val_parts.append(macros.get(tok.lower(), tok))
                        fi += bm.end()
                while fi < fn and field_text[fi] in " \t\r\n":
                    fi += 1
                if fi < fn and field_text[fi] == "#":
                    fi += 1
                    continue
                break
            raw_fields[fkey] = "".join(val_parts).strip()

        if not raw_fields.get("title") and not raw_fields.get("author"):
            anomalies.append({
                "category": "runtime_or_parse_anomaly",
                "code": "incomplete_bibtex_entry",
                "source_file": source_file,
                "line": l_start,
                "message": f"BibTeX entry '{cite_key}' at line {l_start} lacks both title and author.",
            })
            continue

        venue = (
            raw_fields.get("journal")
            or raw_fields.get("journaltitle")
            or raw_fields.get("booktitle")
            or raw_fields.get("series")
            or raw_fields.get("howpublished")
            or ""
        )
        eprint = raw_fields.get("eprint") or raw_fields.get("arxiv") or ""
        fields = {
            "doc_type": entry_type,
            "title": raw_fields.get("title"),
            "authors": raw_fields.get("author") or raw_fields.get("editor"),
            "year": raw_fields.get("year") or raw_fields.get("date"),
            "venue": venue,
            "volume": raw_fields.get("volume"),
            "issue": raw_fields.get("number") or raw_fields.get("issue"),
            "pages": raw_fields.get("pages"),
            "publisher": raw_fields.get("publisher") or raw_fields.get("school") or raw_fields.get("institution"),
            "address": raw_fields.get("address") or raw_fields.get("location"),
            "editor": raw_fields.get("editor"),
            "doi": raw_fields.get("doi"),
            "eprint": eprint,
            "pmid": raw_fields.get("pmid"),
            "pmcid": raw_fields.get("pmcid"),
            "isbn_issn": raw_fields.get("issn") or raw_fields.get("isbn"),
            "url": raw_fields.get("url"),
            "abstract": raw_fields.get("abstract"),
            "keywords": raw_fields.get("keywords"),
        }
        records.append(
            _finalize_record(
                raw_id=f"RAW_{rec_num:04d}",
                source_file=source_file,
                source_format="bibtex",
                line_start=l_start,
                line_end=l_end,
                raw_snippet=raw_snippet,
                fields=fields,
                source_key=cite_key,
                parse_warnings=warnings,
            )
        )
        rec_num += 1

    return records, anomalies


# ---------------------------------------------------------------------------
# 2. RIS Parser
# ---------------------------------------------------------------------------
def parse_ris(text: str, source_file: str, start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    lines = text.splitlines()
    rec_num = start_idx

    current: Dict[str, List[str]] = {}
    cur_lines: List[str] = []
    l_start = 1
    last_tag: Optional[str] = None

    def flush(end_line: int) -> None:
        nonlocal rec_num, current, cur_lines, last_tag
        if not current:
            return
        sp = (current.get("SP") or [""])[0].strip()
        ep = (current.get("EP") or [""])[0].strip()
        pages = f"{sp}-{ep}" if sp and ep else (sp or ep or None)
        authors = current.get("AU", []) + current.get("A1", [])
        if not authors:
            authors = current.get("A2", [])
        title = (current.get("TI") or current.get("T1") or [""])[0]
        venue = (current.get("JF") or current.get("JO") or current.get("T2") or current.get("JA") or [""])[0]
        if not title and not authors:
            anomalies.append({
                "category": "runtime_or_parse_anomaly",
                "code": "incomplete_ris_entry",
                "source_file": source_file,
                "line": l_start,
                "message": f"RIS record at lines {l_start}-{end_line} lacks both title and authors.",
            })
        else:
            fields = {
                "doc_type": (current.get("TY") or ["GEN"])[0],
                "title": title,
                "authors": authors,
                "year": (current.get("PY") or current.get("Y1") or current.get("DA") or [""])[0],
                "venue": venue,
                "volume": (current.get("VL") or [""])[0],
                "issue": (current.get("IS") or current.get("C7") or [""])[0],
                "pages": pages,
                "publisher": (current.get("PB") or [""])[0],
                "address": (current.get("CY") or [""])[0],
                "doi": (current.get("DO") or [""])[0],
                "pmid": (current.get("AN") or [""])[0] if "pubmed" in " ".join(current.get("DB", [])).lower() else None,
                "isbn_issn": (current.get("SN") or [""])[0],
                "url": (current.get("UR") or current.get("L1") or [""])[0],
                "abstract": " ".join(current.get("AB", []) or current.get("N2", [])),
                "keywords": current.get("KW", []),
            }
            src_key = (current.get("ID") or current.get("LB") or [None])[0]
            records.append(
                _finalize_record(
                    raw_id=f"RAW_{rec_num:04d}",
                    source_file=source_file,
                    source_format="ris",
                    line_start=l_start,
                    line_end=end_line,
                    raw_snippet="\n".join(cur_lines),
                    fields=fields,
                    source_key=src_key,
                )
            )
            rec_num += 1
        current = {}
        cur_lines = []
        last_tag = None

    for idx, line in enumerate(lines, start=1):
        m = re.match(r"^([A-Z0-9]{2})\s{1,2}-\s?(.*)$", line)
        if m:
            tag, val = m.group(1), m.group(2).strip()
            if tag == "TY":
                if current:
                    anomalies.append({
                        "category": "runtime_or_parse_anomaly",
                        "code": "ris_missing_er_terminator",
                        "source_file": source_file,
                        "line": idx,
                        "message": f"RIS record starting at line {l_start} lacked ER terminator before next TY at line {idx}.",
                    })
                    flush(idx - 1)
                l_start = idx
                current = {"TY": [val]}
                cur_lines = [line]
                last_tag = "TY"
            elif tag == "ER":
                cur_lines.append(line)
                flush(idx)
            else:
                if not current:
                    l_start = idx
                current.setdefault(tag, []).append(val)
                cur_lines.append(line)
                last_tag = tag
        elif current and line.strip() and last_tag in ("TI", "T1", "AB", "N2", "T2", "JF"):
            current[last_tag][-1] += " " + line.strip()
            cur_lines.append(line)

    if current:
        flush(len(lines))
    return records, anomalies


# ---------------------------------------------------------------------------
# 3. EndNote Tagged (.enw) Parser
# ---------------------------------------------------------------------------
def parse_enw(text: str, source_file: str, start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    lines = text.splitlines()
    rec_num = start_idx
    current: Dict[str, List[str]] = {}
    cur_lines: List[str] = []
    l_start = 1
    last_tag: Optional[str] = None

    def flush(end_line: int) -> None:
        nonlocal rec_num, current, cur_lines, last_tag
        if not current:
            return
        title = (current.get("%T") or [""])[0]
        authors = current.get("%A", [])
        if not title and not authors:
            anomalies.append({
                "category": "runtime_or_parse_anomaly",
                "code": "incomplete_enw_entry",
                "source_file": source_file,
                "line": l_start,
                "message": f"EndNote .enw record at lines {l_start}-{end_line} lacks title and authors.",
            })
        else:
            fields = {
                "doc_type": (current.get("%0") or ["Generic"])[0],
                "title": title,
                "authors": authors,
                "year": (current.get("%D") or [""])[0],
                "venue": (current.get("%J") or current.get("%B") or [""])[0],
                "volume": (current.get("%V") or [""])[0],
                "issue": (current.get("%N") or [""])[0],
                "pages": (current.get("%P") or [""])[0],
                "publisher": (current.get("%I") or [""])[0],
                "address": (current.get("%C") or [""])[0],
                "doi": (current.get("%R") or [""])[0],
                "isbn_issn": (current.get("%@") or [""])[0],
                "url": (current.get("%U") or [""])[0],
                "abstract": " ".join(current.get("%X", [])),
                "keywords": current.get("%K", []),
            }
            src_key = (current.get("%F") or [None])[0]
            records.append(
                _finalize_record(
                    raw_id=f"RAW_{rec_num:04d}",
                    source_file=source_file,
                    source_format="enw",
                    line_start=l_start,
                    line_end=end_line,
                    raw_snippet="\n".join(cur_lines),
                    fields=fields,
                    source_key=src_key,
                )
            )
            rec_num += 1
        current = {}
        cur_lines = []
        last_tag = None

    for idx, line in enumerate(lines, start=1):
        m = re.match(r"^(%[A-Za-z0-9@])\s+(.*)$", line)
        if m:
            tag, val = m.group(1), m.group(2).strip()
            if tag == "%0" and current:
                flush(idx - 1)
                l_start = idx
            elif not current:
                l_start = idx
            current.setdefault(tag, []).append(val)
            cur_lines.append(line)
            last_tag = tag
        elif not line.strip():
            if current:
                flush(idx - 1)
        elif current and last_tag in ("%T", "%X", "%B", "%J"):
            current[last_tag][-1] += " " + line.strip()
            cur_lines.append(line)

    if current:
        flush(len(lines))
    return records, anomalies


# ---------------------------------------------------------------------------
# 4. CNKI RefWorks & NoteExpress Parser
# ---------------------------------------------------------------------------
def parse_cnki(text: str, source_file: str, start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    lines = text.splitlines()
    rec_num = start_idx

    is_noteexpress = any(re.match(r"^\{Reference Type\}\s*:", ln) for ln in lines[:40])
    current: Dict[str, List[str]] = {}
    cur_lines: List[str] = []
    l_start = 1

    def flush(end_line: int) -> None:
        nonlocal rec_num, current, cur_lines
        if not current:
            return
        if is_noteexpress:
            title = (current.get("Title") or [""])[0]
            authors = current.get("Author", [])
            venue = (current.get("Journal") or current.get("Secondary Title") or [""])[0]
            pages = (current.get("Pages") or [""])[0]
            fields = {
                "doc_type": (current.get("Reference Type") or ["Journal Article"])[0],
                "title": title,
                "authors": authors,
                "year": (current.get("Year") or [""])[0],
                "venue": venue,
                "volume": (current.get("Volume") or [""])[0],
                "issue": (current.get("Issue") or [""])[0],
                "pages": pages,
                "publisher": (current.get("Publisher") or [""])[0],
                "doi": (current.get("DOI") or [""])[0],
                "url": (current.get("URL") or [""])[0],
                "abstract": " ".join(current.get("Abstract", [])),
                "keywords": current.get("Keywords", []),
            }
            src_key = (current.get("Label") or [None])[0]
        else:
            title = (current.get("T1") or current.get("TI") or [""])[0]
            authors = current.get("A1", []) or current.get("AU", [])
            venue = (current.get("JF") or current.get("JO") or current.get("T2") or [""])[0]
            sp = (current.get("SP") or current.get("OP") or [""])[0]
            ep = (current.get("EP") or [""])[0]
            pages = f"{sp}-{ep}" if sp and ep and "-" not in sp else (sp or None)
            fields = {
                "doc_type": (current.get("RT") or ["Journal Article"])[0],
                "title": title,
                "authors": authors,
                "year": (current.get("YR") or current.get("PY") or [""])[0],
                "venue": venue,
                "volume": (current.get("VO") or current.get("VL") or [""])[0],
                "issue": (current.get("IS") or [""])[0],
                "pages": pages,
                "publisher": (current.get("PB") or [""])[0],
                "address": (current.get("PP") or [""])[0],
                "doi": (current.get("DO") or current.get("DOI") or [""])[0],
                "url": (current.get("LK") or current.get("UL") or [""])[0],
                "abstract": " ".join(current.get("AB", [])),
                "keywords": current.get("K1", []),
            }
            src_key = (current.get("ID") or [None])[0]

        if not fields["title"] and not fields["authors"]:
            anomalies.append({
                "category": "runtime_or_parse_anomaly",
                "code": "incomplete_cnki_entry",
                "source_file": source_file,
                "line": l_start,
                "message": f"CNKI record at lines {l_start}-{end_line} lacks title and authors.",
            })
        else:
            records.append(
                _finalize_record(
                    raw_id=f"RAW_{rec_num:04d}",
                    source_file=source_file,
                    source_format="cnki_refworks",
                    line_start=l_start,
                    line_end=end_line,
                    raw_snippet="\n".join(cur_lines),
                    fields=fields,
                    source_key=src_key,
                )
            )
            rec_num += 1
        current = {}
        cur_lines = []

    for idx, line in enumerate(lines, start=1):
        if is_noteexpress:
            m = re.match(r"^\{([^}]+)\}\s*:\s*(.*)$", line)
            if m:
                k, v = m.group(1).strip(), m.group(2).strip()
                if k == "Reference Type" and current:
                    flush(idx - 1)
                    l_start = idx
                elif not current:
                    l_start = idx
                current.setdefault(k, []).append(v)
                cur_lines.append(line)
            elif not line.strip() and current:
                flush(idx - 1)
        else:
            m = re.match(r"^([A-Z][A-Z0-9]{1,2})\s+(.*)$", line)
            if m:
                k, v = m.group(1).strip(), m.group(2).strip()
                if k == "RT" and current:
                    flush(idx - 1)
                    l_start = idx
                elif not current:
                    l_start = idx
                current.setdefault(k, []).append(v)
                cur_lines.append(line)
            elif not line.strip() and current:
                flush(idx - 1)

    if current:
        flush(len(lines))
    return records, anomalies


# ---------------------------------------------------------------------------
# 5. PubMed / MEDLINE NBIB Parser
# ---------------------------------------------------------------------------
def parse_nbib(text: str, source_file: str, start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    lines = text.splitlines()
    rec_num = start_idx
    current: Dict[str, List[str]] = {}
    cur_lines: List[str] = []
    l_start = 1
    last_tag: Optional[str] = None

    def flush(end_line: int) -> None:
        nonlocal rec_num, current, cur_lines, last_tag
        if not current:
            return
        doi = None
        for lid in current.get("LID", []) + current.get("AID", []):
            if "[doi]" in lid.lower():
                doi = lid.split("[")[0].strip()
                break
        fields = {
            "doc_type": "article",
            "title": (current.get("TI") or [""])[0],
            "authors": current.get("FAU", []) or current.get("AU", []),
            "year": (current.get("DP") or [""])[0],
            "venue": (current.get("JT") or current.get("TA") or [""])[0],
            "volume": (current.get("VI") or [""])[0],
            "issue": (current.get("IP") or [""])[0],
            "pages": (current.get("PG") or [""])[0],
            "doi": doi,
            "pmid": (current.get("PMID") or [""])[0],
            "pmcid": (current.get("PMC") or [""])[0],
            "abstract": " ".join(current.get("AB", [])),
            "keywords": current.get("OT", []),
        }
        if fields["title"] or fields["authors"]:
            records.append(
                _finalize_record(
                    raw_id=f"RAW_{rec_num:04d}",
                    source_file=source_file,
                    source_format="nbib",
                    line_start=l_start,
                    line_end=end_line,
                    raw_snippet="\n".join(cur_lines),
                    fields=fields,
                    source_key=f"PMID:{fields['pmid']}" if fields["pmid"] else None,
                )
            )
            rec_num += 1
        current = {}
        cur_lines = []
        last_tag = None

    for idx, line in enumerate(lines, start=1):
        m = re.match(r"^([A-Z]{2,4})\s*-\s+(.*)$", line)
        if m:
            tag, val = m.group(1).strip(), m.group(2).strip()
            if tag == "PMID" and current:
                flush(idx - 1)
                l_start = idx
            elif not current:
                l_start = idx
            current.setdefault(tag, []).append(val)
            cur_lines.append(line)
            last_tag = tag
        elif line.startswith("      ") and current and last_tag:
            current[last_tag][-1] += " " + line.strip()
            cur_lines.append(line)
        elif not line.strip() and current:
            flush(idx - 1)
    if current:
        flush(len(lines))
    return records, anomalies


# ---------------------------------------------------------------------------
# 6. CSL-JSON / Generic JSON Parser
# ---------------------------------------------------------------------------
def parse_json_library(text: str, source_file: str, start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    try:
        data = json.loads(text)
    except Exception as exc:
        anomalies.append({
            "category": "runtime_or_parse_anomaly",
            "code": "malformed_json_library",
            "source_file": source_file,
            "line": 1,
            "message": f"JSON parse error: {exc}",
        })
        return records, anomalies

    items: List[Any] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for k in ("references", "items", "entries", "bibliography", "records", "papers", "library"):
            if isinstance(data.get(k), list):
                items = data[k]
                break
        if not items and ("title" in data or "DOI" in data or "doi" in data):
            items = [data]

    rec_num = start_idx
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        issued_year = None
        issued = item.get("issued")
        if isinstance(issued, dict) and isinstance(issued.get("date-parts"), list) and issued["date-parts"]:
            dp0 = issued["date-parts"][0]
            if isinstance(dp0, list) and dp0:
                issued_year = dp0[0]
        fields = {
            "doc_type": item.get("type") or item.get("doc_type") or item.get("entry_type") or "article",
            "title": item.get("title") or item.get("Title"),
            "authors": item.get("author") or item.get("authors") or item.get("Authors"),
            "year": item.get("year") or item.get("Year") or issued_year or item.get("published"),
            "venue": item.get("container-title") or item.get("journal") or item.get("venue") or item.get("booktitle"),
            "volume": item.get("volume"),
            "issue": item.get("issue") or item.get("number"),
            "pages": item.get("page") or item.get("pages"),
            "publisher": item.get("publisher"),
            "address": item.get("publisher-place") or item.get("address"),
            "doi": item.get("DOI") or item.get("doi"),
            "arxiv_id": item.get("arxiv_id") or item.get("arXiv") or item.get("eprint"),
            "pmid": item.get("PMID") or item.get("pmid"),
            "pmcid": item.get("PMCID") or item.get("pmcid"),
            "isbn_issn": item.get("ISSN") or item.get("ISBN"),
            "url": item.get("URL") or item.get("url"),
            "abstract": item.get("abstract") or item.get("Abstract"),
            "keywords": item.get("keywords") or item.get("keyword"),
        }
        if not fields["title"] and not fields["authors"] and not fields["doi"]:
            continue
        src_key = item.get("id") or item.get("key") or item.get("citation_key") or item.get("ref_id")
        records.append(
            _finalize_record(
                raw_id=f"RAW_{rec_num:04d}",
                source_file=source_file,
                source_format="csl_json",
                line_start=idx,
                line_end=idx,
                raw_snippet=json.dumps(item, ensure_ascii=False)[:1500],
                fields=fields,
                source_key=str(src_key) if src_key is not None else None,
            )
        )
        rec_num += 1
    return records, anomalies


# ---------------------------------------------------------------------------
# 7. CSV / TSV Parser
# ---------------------------------------------------------------------------
def parse_csv_library(text: str, source_file: str, delimiter: str = ",", start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    rec_num = start_idx

    def pick(row: Dict[str, str], keys: Tuple[str, ...]) -> Optional[str]:
        low_map = {(k or "").strip().lower(): v for k, v in row.items()}
        for k in keys:
            if k in low_map and (low_map[k] or "").strip():
                return low_map[k].strip()
        return None

    for row_idx, row in enumerate(reader, start=2):
        title = pick(row, ("title", "article title", "document title", "题名", "篇名"))
        authors = pick(row, ("authors", "author", "author full names", "作者"))
        if not title and not authors:
            continue
        sp = pick(row, ("page start", "start page", "sp"))
        ep = pick(row, ("page end", "end page", "ep"))
        pages = pick(row, ("pages", "page", "页码")) or (f"{sp}-{ep}" if sp and ep else sp)
        fields = {
            "doc_type": pick(row, ("type", "document type", "doc_type", "文献类型")) or "article",
            "title": title,
            "authors": authors,
            "year": pick(row, ("year", "publication year", "年份", "出版年")),
            "venue": pick(row, ("journal", "source title", "venue", "booktitle", "期刊", "来源")),
            "volume": pick(row, ("volume", "vol", "卷")),
            "issue": pick(row, ("issue", "number", "no", "期")),
            "pages": pages,
            "publisher": pick(row, ("publisher", "出版社")),
            "doi": pick(row, ("doi",)),
            "arxiv_id": pick(row, ("arxiv", "arxiv_id")),
            "pmid": pick(row, ("pmid", "pubmed id")),
            "url": pick(row, ("url", "link")),
            "abstract": pick(row, ("abstract", "摘要")),
            "keywords": pick(row, ("keywords", "author keywords", "关键词")),
        }
        src_key = pick(row, ("id", "key", "citekey", "ref_id"))
        records.append(
            _finalize_record(
                raw_id=f"RAW_{rec_num:04d}",
                source_file=source_file,
                source_format="csv_tsv",
                line_start=row_idx,
                line_end=row_idx,
                raw_snippet=json.dumps(row, ensure_ascii=False)[:1500],
                fields=fields,
                source_key=src_key,
            )
        )
        rec_num += 1
    return records, anomalies


# ---------------------------------------------------------------------------
# 8. JATS / EndNote XML Parser
# ---------------------------------------------------------------------------
def parse_xml_library(text: str, source_file: str, start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    try:
        root = ET.fromstring(text)
    except Exception as exc:
        anomalies.append({
            "category": "runtime_or_parse_anomaly",
            "code": "malformed_xml",
            "source_file": source_file,
            "line": 1,
            "message": f"XML parse error: {exc}",
        })
        return records, anomalies

    def txt(el: Optional[ET.Element]) -> str:
        return " ".join("".join(el.itertext()).split()) if el is not None else ""

    rec_num = start_idx
    # EndNote XML <record>
    en_records = root.findall(".//record")
    if en_records:
        for idx, rec in enumerate(en_records, start=1):
            authors = [txt(a) for a in rec.findall(".//contributors/authors/author") if txt(a)]
            title = txt(rec.find(".//titles/title"))
            if not title and not authors:
                continue
            fields = {
                "doc_type": (rec.find(".//ref-type").attrib.get("name") if rec.find(".//ref-type") is not None else "article"),
                "title": title,
                "authors": authors,
                "year": txt(rec.find(".//dates/year")),
                "venue": txt(rec.find(".//periodical/full-title")) or txt(rec.find(".//titles/secondary-title")),
                "volume": txt(rec.find(".//volume")),
                "issue": txt(rec.find(".//number")),
                "pages": txt(rec.find(".//pages")),
                "publisher": txt(rec.find(".//publisher")),
                "doi": txt(rec.find(".//electronic-resource-num")),
                "url": txt(rec.find(".//urls/related-urls/url")),
                "abstract": txt(rec.find(".//abstract")),
            }
            records.append(
                _finalize_record(
                    raw_id=f"RAW_{rec_num:04d}",
                    source_file=source_file,
                    source_format="jats_xml",
                    line_start=idx,
                    line_end=idx,
                    raw_snippet=ET.tostring(rec, encoding="unicode")[:1500],
                    fields=fields,
                    source_key=txt(rec.find(".//rec-number")) or None,
                )
            )
            rec_num += 1
        return records, anomalies

    # JATS XML <ref-list><ref>
    refs = root.findall(".//ref")
    for idx, ref in enumerate(refs, start=1):
        cit = ref.find(".//element-citation")
        if cit is None:
            cit = ref.find(".//mixed-citation")
        if cit is None:
            continue
        authors = []
        for nm in cit.findall(".//name"):
            sn = txt(nm.find("surname"))
            gn = txt(nm.find("given-names"))
            if sn or gn:
                authors.append(f"{sn}, {gn}" if gn else sn)
        title = txt(cit.find("article-title")) or txt(cit.find("chapter-title")) or txt(cit.find("source"))
        venue = txt(cit.find("source"))
        sp = txt(cit.find("fpage"))
        ep = txt(cit.find("lpage"))
        pages = f"{sp}-{ep}" if sp and ep else (sp or txt(cit.find("elocation-id")))
        doi = ""
        pmid = ""
        for pid in cit.findall(".//pub-id"):
            ptype = (pid.attrib.get("pub-id-type") or "").lower()
            if ptype == "doi":
                doi = txt(pid)
            elif ptype == "pmid":
                pmid = txt(pid)
        fields = {
            "doc_type": cit.attrib.get("publication-type") or "article",
            "title": title,
            "authors": authors,
            "year": txt(cit.find("year")),
            "venue": venue if venue != title else "",
            "volume": txt(cit.find("volume")),
            "issue": txt(cit.find("issue")),
            "pages": pages,
            "publisher": txt(cit.find("publisher-name")),
            "doi": doi,
            "pmid": pmid,
        }
        if not fields["title"] and not fields["authors"]:
            continue
        records.append(
            _finalize_record(
                raw_id=f"RAW_{rec_num:04d}",
                source_file=source_file,
                source_format="jats_xml",
                line_start=idx,
                line_end=idx,
                raw_snippet=txt(ref)[:1500],
                fields=fields,
                source_key=ref.attrib.get("id"),
            )
        )
        rec_num += 1
    return records, anomalies


# ---------------------------------------------------------------------------
# 9. Plain-Text / Markdown Numbered Reference List Parser
# ---------------------------------------------------------------------------
_REF_LINE_START_RE = re.compile(r"^\s*(?:\[(\d{1,4})\]|(\d{1,4})\.)\s+(.+)$")


def parse_plain_reference_entry(
    line: str,
    raw_id: str,
    source_file: str,
    line_num: int,
    source_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Best-effort structured field extraction from a formatted GB/T 7714, APA, IEEE, or Vancouver line."""
    text = line.strip()
    warnings: List[str] = ["parsed_from_unstructured_reference_line"]
    # Extract DOI
    doi = None
    dm = re.search(r"(?:https?://(?:dx\.)?doi\.org/|doi\s*[:\s]+)(10\.\d{4,9}/[^\s,;]+)", text, re.I)
    if dm:
        doi = dm.group(1).rstrip(".,;)]}")
    else:
        dm2 = re.search(r"\b(10\.\d{4,9}/[^\s,;]+)", text)
        if dm2:
            doi = dm2.group(1).rstrip(".,;)]}")

    arxiv_id = canonicalize_arxiv(text)
    url = None
    um = re.search(r"(https?://[^\s\])>,]+)", text)
    if um and "doi.org" not in um.group(1).lower():
        url = um.group(1).rstrip(".,;)")

    # Detect GB/T 7714 document type tag [J], [C], [M], [D], [EB/OL], [J/OL], etc.
    doc_type = "article"
    gbt_tag_m = re.search(r"\[(J/OL|M/OL|C/OL|D/OL|R/OL|EB/OL|J|M|C|D|R|S|P|N|DS|CP|Z)\]", text)
    authors_str = ""
    title = ""
    venue = ""
    year = None
    volume = None
    issue = None
    pages = None

    if gbt_tag_m:
        doc_type = gbt_tag_m.group(1)
        before_tag = text[: gbt_tag_m.start()].strip()
        after_tag = text[gbt_tag_m.end() :].lstrip(".。 /").strip()
        # Split before_tag into authors . title
        split_at = re.search(r"(?:(?<!et\sal)|(?<=al))[\.。]\s+", before_tag)
        # Better: find period after author block (skip 'et al.')
        am = re.match(r"^(.*?(?:et\s+al\.?|等\.?))[\.。]?\s+(.+)$", before_tag)
        if am:
            authors_str, title = am.group(1).strip(" .。"), am.group(2).strip(" .。")
        else:
            # Split at first period followed by space (or Chinese period)
            parts = re.split(r"[\.。]\s*", before_tag, maxsplit=1)
            if len(parts) == 2:
                authors_str, title = parts[0].strip(), parts[1].strip()
            else:
                title = before_tag
        # Parse after_tag: "Venue, Year, Vol(Issue): Pages. DOI..."
        clean_after = re.sub(r"(?:https?://(?:dx\.)?doi\.org/|doi\s*[:\s]+)\S+", "", after_tag, flags=re.I).strip(" .")
        ym = re.search(r",?\s*(\d{4})\s*(?:,\s*([A-Za-z0-9]+)(?:\(([^)]+)\))?)?(?:\s*[:：]\s*([A-Za-z0-9\-–—]+))?", clean_after)
        if ym:
            venue = clean_after[: ym.start()].strip(" ,.。")
            year = ym.group(1)
            volume = ym.group(2)
            issue = ym.group(3)
            pages = ym.group(4)
        else:
            venue = clean_after
            year = extract_year(text)
    else:
        # APA / IEEE / Vancouver heuristic
        # Check APA: "Author (2020). Title. Venue, 12(3), 45-60."
        apa_m = re.match(r"^(.+?)\s*\((\d{4}[a-z]?)\)\.\s*(.+?)\.\s*(.+)$", text)
        if apa_m:
            authors_str = apa_m.group(1).strip()
            year = apa_m.group(2)[:4]
            title = apa_m.group(3).strip()
            tail = re.sub(r"https?://(?:dx\.)?doi\.org/\S+", "", apa_m.group(4), flags=re.I).strip(" .")
            vm = re.match(r"^([^,]+),\s*\*?(\d+)\*?(?:\(([^)]+)\))?(?:,\s*([A-Za-z0-9\-–—]+))?", tail)
            if vm:
                venue = vm.group(1).strip(" *")
                volume = vm.group(2)
                issue = vm.group(3)
                pages = vm.group(4)
            else:
                venue = tail.strip(" *")
        else:
            # IEEE: 'A. Smith and B. Doe, "Title," Venue, vol. 1, no. 2, pp. 3-4, 2020.'
            ieee_m = re.match(r'^(.+?),\s*["“](.+?)[,."”]+\s*(.+)$', text)
            if ieee_m:
                authors_str = ieee_m.group(1).strip()
                title = ieee_m.group(2).strip(" ,.")
                tail = ieee_m.group(3)
                year = extract_year(tail)
                vol_m = re.search(r"vol\.\s*(\w+)", tail, re.I)
                no_m = re.search(r"no\.\s*(\w+)", tail, re.I)
                pp_m = re.search(r"pp\.\s*([A-Za-z0-9\-–—]+)", tail, re.I)
                volume = vol_m.group(1) if vol_m else None
                issue = no_m.group(1) if no_m else None
                pages = pp_m.group(1) if pp_m else None
                venue = tail.split(",")[0].strip(" *")
            else:
                # Vancouver / generic period-separated: "Authors. Title. Venue. 2020;12(3):45-60."
                year = extract_year(text)
                segs = [seg.strip() for seg in re.split(r"\.\s+", text) if seg.strip()]
                if len(segs) >= 3:
                    authors_str = segs[0]
                    title = segs[1]
                    venue = segs[2]
                    rest = " ".join(segs[3:])
                    vp = re.search(r"(\d{4})\s*;\s*(\w+)(?:\(([^)]+)\))?\s*:\s*([A-Za-z0-9\-–—]+)", rest)
                    if vp:
                        year = vp.group(1)
                        volume = vp.group(2)
                        issue = vp.group(3)
                        pages = vp.group(4)
                else:
                    title = text

    fields = {
        "doc_type": doc_type,
        "title": title,
        "authors": authors_str,
        "year": year,
        "venue": venue,
        "volume": volume,
        "issue": issue,
        "pages": pages,
        "doi": doi,
        "arxiv_id": arxiv_id,
        "url": url,
    }
    return _finalize_record(
        raw_id=raw_id,
        source_file=source_file,
        source_format="plain_text",
        line_start=line_num,
        line_end=line_num,
        raw_snippet=line.strip(),
        fields=fields,
        source_key=source_key,
        parse_warnings=warnings,
    )


def parse_plain_reference_list(text: str, source_file: str, start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    rec_num = start_idx
    for idx, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _REF_LINE_START_RE.match(line)
        if m:
            num_key = m.group(1) or m.group(2)
            body = m.group(3).strip()
            records.append(
                parse_plain_reference_entry(
                    line=body,
                    raw_id=f"RAW_{rec_num:04d}",
                    source_file=source_file,
                    line_num=idx,
                    source_key=num_key,
                )
            )
            rec_num += 1
        elif len(line) > 35 and (re.search(r"\b(19|20)\d{2}\b", line) or "10." in line):
            # Unnumbered bibliography line (e.g. APA/GB author-year)
            records.append(
                parse_plain_reference_entry(
                    line=line,
                    raw_id=f"RAW_{rec_num:04d}",
                    source_file=source_file,
                    line_num=idx,
                    source_key=None,
                )
            )
            rec_num += 1
    return records, anomalies


# ---------------------------------------------------------------------------
# Auto-Detecting Library Ingestor & Evidence Document Loader
# ---------------------------------------------------------------------------
def detect_bib_format(path: Path, text: str) -> str:
    ext = path.suffix.lower()
    head = text[:4000]
    if ext == ".bib" or re.search(r"^\s*@(?:article|inproceedings|book|misc|phdthesis|mastersthesis|incollection|techreport|proceedings)\s*[{(]", head, re.M | re.I):
        return "bibtex"
    if ext == ".ris" or re.search(r"^TY\s{1,2}-\s+", head, re.M):
        return "ris"
    if ext == ".enw" or re.search(r"^%0\s+", head, re.M):
        return "enw"
    if ext in (".nbib", ".medline") or re.search(r"^PMID-\s+\d+", head, re.M):
        return "nbib"
    if re.search(r"^(?:RT\s+|{Reference Type}\s*:)", head, re.M):
        return "cnki_refworks"
    if ext == ".json":
        return "csl_json"
    if ext == ".csv":
        return "csv"
    if ext == ".tsv":
        return "tsv"
    if ext == ".xml":
        return "xml"
    return "plain_text"


def parse_library_file(path: Path, start_idx: int = 1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
    """Parse any supported bibliography file; return (records, anomalies, detected_format)."""
    text, enc = read_text_safely(path)
    if text is None:
        return [], [{
            "category": "runtime_or_parse_anomaly",
            "code": "unreadable_library_file",
            "source_file": str(path),
            "line": 0,
            "message": f"Failed to decode bibliography file ({enc}).",
        }], "unreadable"

    fmt = detect_bib_format(path, text)
    sfile = str(path)
    if fmt == "bibtex":
        recs, anoms = parse_bibtex(text, sfile, start_idx)
    elif fmt == "ris":
        recs, anoms = parse_ris(text, sfile, start_idx)
    elif fmt == "enw":
        recs, anoms = parse_enw(text, sfile, start_idx)
    elif fmt == "cnki_refworks":
        recs, anoms = parse_cnki(text, sfile, start_idx)
    elif fmt == "nbib":
        recs, anoms = parse_nbib(text, sfile, start_idx)
    elif fmt == "csl_json":
        recs, anoms = parse_json_library(text, sfile, start_idx)
    elif fmt == "csv":
        recs, anoms = parse_csv_library(text, sfile, ",", start_idx)
    elif fmt == "tsv":
        recs, anoms = parse_csv_library(text, sfile, "\t", start_idx)
    elif fmt == "xml":
        recs, anoms = parse_xml_library(text, sfile, start_idx)
    else:
        recs, anoms = parse_plain_reference_list(text, sfile, start_idx)
    return recs, anoms, fmt


def load_evidence_document(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Load a local source paper (PDF, MD, TXT, JATS XML, JSON) for metadata & claim verification."""
    ext = path.suffix.lower()
    if ext == ".pdf":
        pages, status = extract_pdf_text_pages(path)
        if not pages:
            return None, {
                "category": "runtime_or_parse_anomaly",
                "code": f"evidence_pdf_extract_{status}",
                "source_file": str(path),
                "message": f"Could not extract text from evidence PDF {path.name}: {status}",
            }
        full_text = "\n\n".join(p["text"] for p in pages)
        first_chunk = pages[0]["text"][:3500]
        hdr = extract_metadata_from_text_header(first_chunk)
        first_lines = [ln.strip() for ln in first_chunk.splitlines() if len(ln.strip()) >= 10]
        return {
            "doc_id": f"EV_{path.stem}",
            "path": str(path),
            "sha256": sha256_file(path),
            "format": "pdf",
            "title_guess": first_lines[0] if first_lines else path.stem,
            "doi": hdr["doi"],
            "arxiv_id": hdr["arxiv_id"],
            "year_guess": hdr["year"],
            "volume_guess": hdr["volume"],
            "issue_guess": hdr["issue"],
            "pages_guess": hdr["pages"],
            "pages": pages,
            "full_text": full_text,
        }, None

    text, enc = read_text_safely(path)
    if text is None:
        return None, {
            "category": "runtime_or_parse_anomaly",
            "code": "unreadable_evidence_doc",
            "source_file": str(path),
            "message": f"Failed to decode {path.name} ({enc}).",
        }
    if ext == ".xml":
        try:
            root = ET.fromstring(text)
            title = " ".join("".join((root.find(".//article-title") or ET.Element("x")).itertext()).split())
            doi = ""
            for aid in root.findall(".//article-id"):
                if aid.attrib.get("pub-id-type") == "doi":
                    doi = "".join(aid.itertext()).strip()
            paragraphs = []
            for idx, p in enumerate(root.findall(".//p"), start=1):
                ptxt = " ".join("".join(p.itertext()).split())
                if ptxt:
                    paragraphs.append({"locator": p.attrib.get("id") or f"p-{idx}", "text": ptxt})
            full_text = "\n\n".join(x["text"] for x in paragraphs) or " ".join("".join(root.itertext()).split())
            return {
                "doc_id": f"EV_{path.stem}",
                "path": str(path),
                "sha256": sha256_file(path),
                "format": "jats_xml",
                "title_guess": title or path.stem,
                "doi": canonicalize_doi(doi),
                "arxiv_id": canonicalize_arxiv(full_text[:2000]),
                "year_guess": extract_year(full_text[:2000]),
                "paragraphs": paragraphs,
                "full_text": full_text,
            }, None
        except Exception as exc:
            return None, {
                "category": "runtime_or_parse_anomaly",
                "code": "malformed_evidence_xml",
                "source_file": str(path),
                "message": f"XML parse error in {path.name}: {exc}",
            }

    # Markdown / TXT / JSON evidence file
    if ext == ".json":
        try:
            jobj = json.loads(text)
            if isinstance(jobj, dict):
                # Support Harbor material.json / primary-material.json structures
                paras_raw = jobj.get("paragraphs") or jobj.get("sections") or []
                j_paras = []
                if isinstance(paras_raw, list):
                    for idx, it in enumerate(paras_raw, start=1):
                        if isinstance(it, dict):
                            pt = str(it.get("text") or it.get("content") or "").strip()
                            if pt:
                                j_paras.append({"locator": str(it.get("id") or it.get("paragraph_id") or f"p-{idx}"), "text": pt})
                        elif isinstance(it, str) and it.strip():
                            j_paras.append({"locator": f"p-{idx}", "text": it.strip()})
                ft = str(jobj.get("full_text") or jobj.get("body") or jobj.get("text") or "\n\n".join(x["text"] for x in j_paras) or jobj.get("abstract") or "")
                hdr = extract_metadata_from_text_header(ft or text)
                return {
                    "doc_id": f"EV_{path.stem}",
                    "path": str(path),
                    "sha256": sha256_file(path),
                    "format": "json_material",
                    "title_guess": str(jobj.get("title") or path.stem),
                    "doi": canonicalize_doi(jobj.get("doi") or jobj.get("DOI")) or hdr["doi"],
                    "arxiv_id": canonicalize_arxiv(str(jobj.get("arxiv_id") or "")) or hdr["arxiv_id"],
                    "year_guess": extract_year(jobj.get("year") or jobj.get("published")) or hdr["year"],
                    "volume_guess": str(jobj.get("volume") or hdr["volume"] or "") or None,
                    "issue_guess": str(jobj.get("issue") or hdr["issue"] or "") or None,
                    "pages_guess": normalize_pages(jobj.get("pages") or jobj.get("page")) or hdr["pages"],
                    "paragraphs": j_paras or [{"locator": "para-1", "text": ft[:4000]}] if ft else [],
                    "full_text": ft or text,
                }, None
        except Exception:
            pass

    paragraphs = [
        {"locator": f"para-{i}", "text": blk.strip()}
        for i, blk in enumerate(re.split(r"\n\s*\n", text), start=1)
        if blk.strip()
    ]
    head = text[:3500]
    hdr = extract_metadata_from_text_header(head)
    title_line = next((ln.lstrip("# ").strip() for ln in head.splitlines() if ln.strip()), path.stem)
    return {
        "doc_id": f"EV_{path.stem}",
        "path": str(path),
        "sha256": sha256_file(path),
        "format": ext.lstrip(".") or "txt",
        "title_guess": title_line,
        "doi": hdr["doi"],
        "arxiv_id": hdr["arxiv_id"],
        "year_guess": hdr["year"],
        "volume_guess": hdr["volume"],
        "issue_guess": hdr["issue"],
        "pages_guess": hdr["pages"],
        "paragraphs": paragraphs,
        "full_text": text,
    }, None


# ---------------------------------------------------------------------------
# Lossless Multi-Format Exporters
# ---------------------------------------------------------------------------
def _make_bibtex_key(rec: Dict[str, Any], used_keys: set) -> str:
    # Prefer existing clean BibTeX key if present
    for k in rec.get("source_keys") or []:
        if k and re.fullmatch(r"[A-Za-z][A-Za-z0-9_:\-]{2,40}", str(k)) and k not in used_keys:
            used_keys.add(k)
            return str(k)
    authors = rec.get("authors") or []
    fam = "anon"
    if authors:
        a0 = authors[0]
        if a0.get("pinyin_candidates"):
            fam = a0["pinyin_candidates"][0]
        elif a0.get("family_norm"):
            fam = a0["family_norm"]
    fam = re.sub(r"[^a-zA-Z0-9]", "", fam) or "ref"
    yr = str(rec.get("year") or "nd")
    title_words = re.findall(r"[A-Za-z]{3,}", rec.get("title") or "")
    kw = title_words[0].lower() if title_words else rec.get("ref_uid", "item").lower()
    base = f"{fam}{yr}{kw}"
    cand = base
    suffix = ord("a")
    while cand in used_keys:
        cand = f"{base}{chr(suffix)}"
        suffix += 1
    used_keys.add(cand)
    return cand


def export_bibtex(records: List[Dict[str, Any]]) -> str:
    dtm = load_resource("doc_type_map.json")
    type_map = dtm.get("canonical_to_bibtex", {})
    used: set = set()
    blocks: List[str] = []
    for rec in records:
        btype = type_map.get(rec.get("doc_type", "misc"), "misc")
        key = _make_bibtex_key(rec, used)
        lines = [f"@{btype}{{{key},"]
        authors = rec.get("authors") or []
        if authors:
            astr = " and ".join(
                (a["raw"] if a.get("is_cjk") or a.get("is_corporate") else (f"{a['family']}, {a['given']}" if a.get("given") else a["family"]))
                for a in authors
            )
            lines.append(f"  author = {{{astr}}},")
        if rec.get("title"):
            lines.append(f"  title = {{{{{rec['title']}}}}},")
        if rec.get("venue"):
            vfield = "booktitle" if btype in ("inproceedings", "incollection") else "journal"
            lines.append(f"  {vfield} = {{{rec['venue']}}},")
        if rec.get("year"):
            lines.append(f"  year = {{{rec['year']}}},")
        if rec.get("volume"):
            lines.append(f"  volume = {{{rec['volume']}}},")
        if rec.get("issue"):
            lines.append(f"  number = {{{rec['issue']}}},")
        if rec.get("pages"):
            lines.append(f"  pages = {{{rec['pages'].replace('-', '--')}}},")
        if rec.get("publisher"):
            lines.append(f"  publisher = {{{rec['publisher']}}},")
        if rec.get("address"):
            lines.append(f"  address = {{{rec['address']}}},")
        if rec.get("doi"):
            lines.append(f"  doi = {{{rec['doi']}}},")
        if rec.get("arxiv_id"):
            lines.append(f"  eprint = {{{rec['arxiv_id']}}},")
            lines.append("  archivePrefix = {arXiv},")
        if rec.get("url"):
            lines.append(f"  url = {{{rec['url']}}},")
        if rec.get("ref_uid"):
            lines.append(f"  note = {{CanonicalID: {rec['ref_uid']}}},")
        lines.append("}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def export_ris(records: List[Dict[str, Any]]) -> str:
    dtm = load_resource("doc_type_map.json")
    type_map = dtm.get("canonical_to_ris", {})
    blocks: List[str] = []
    for rec in records:
        rtype = type_map.get(rec.get("doc_type", "misc"), "GEN")
        lines = [f"TY  - {rtype}"]
        if rec.get("ref_uid"):
            lines.append(f"ID  - {rec['ref_uid']}")
        for a in rec.get("authors") or []:
            nm = a["raw"] if a.get("is_cjk") or a.get("is_corporate") else (f"{a['family']}, {a['given']}" if a.get("given") else a["family"])
            lines.append(f"AU  - {nm}")
        if rec.get("title"):
            lines.append(f"TI  - {rec['title']}")
        if rec.get("venue"):
            lines.append(f"JO  - {rec['venue']}")
        if rec.get("year"):
            lines.append(f"PY  - {rec['year']}")
        if rec.get("volume"):
            lines.append(f"VL  - {rec['volume']}")
        if rec.get("issue"):
            lines.append(f"IS  - {rec['issue']}")
        if rec.get("pages"):
            parts = rec["pages"].split("-", 1)
            lines.append(f"SP  - {parts[0]}")
            if len(parts) == 2:
                lines.append(f"EP  - {parts[1]}")
        if rec.get("publisher"):
            lines.append(f"PB  - {rec['publisher']}")
        if rec.get("doi"):
            lines.append(f"DO  - {rec['doi']}")
        if rec.get("url"):
            lines.append(f"UR  - {rec['url']}")
        if rec.get("abstract"):
            lines.append(f"AB  - {rec['abstract']}")
        lines.append("ER  -")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def export_enw(records: List[Dict[str, Any]]) -> str:
    dtm = load_resource("doc_type_map.json")
    type_map = dtm.get("canonical_to_enw", {})
    blocks: List[str] = []
    for rec in records:
        etype = type_map.get(rec.get("doc_type", "misc"), "Generic")
        lines = [f"%0 {etype}"]
        for a in rec.get("authors") or []:
            nm = a["raw"] if a.get("is_cjk") or a.get("is_corporate") else (f"{a['family']}, {a['given']}" if a.get("given") else a["family"])
            lines.append(f"%A {nm}")
        if rec.get("title"):
            lines.append(f"%T {rec['title']}")
        if rec.get("venue"):
            lines.append(f"%J {rec['venue']}")
        if rec.get("year"):
            lines.append(f"%D {rec['year']}")
        if rec.get("volume"):
            lines.append(f"%V {rec['volume']}")
        if rec.get("issue"):
            lines.append(f"%N {rec['issue']}")
        if rec.get("pages"):
            lines.append(f"%P {rec['pages']}")
        if rec.get("publisher"):
            lines.append(f"%I {rec['publisher']}")
        if rec.get("doi"):
            lines.append(f"%R {rec['doi']}")
        if rec.get("url"):
            lines.append(f"%U {rec['url']}")
        if rec.get("ref_uid"):
            lines.append(f"%F {rec['ref_uid']}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def export_csl_json(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    dtm = load_resource("doc_type_map.json")
    type_map = dtm.get("canonical_to_csl", {})
    out: List[Dict[str, Any]] = []
    for rec in records:
        item: Dict[str, Any] = {
            "id": rec.get("ref_uid") or rec.get("raw_id"),
            "type": type_map.get(rec.get("doc_type", "misc"), "document"),
            "title": rec.get("title") or "",
        }
        authors = []
        for a in rec.get("authors") or []:
            if a.get("is_corporate"):
                authors.append({"literal": a["raw"]})
            elif a.get("is_cjk"):
                authors.append({"literal": a["raw"]})
            else:
                authors.append({"family": a.get("family", ""), "given": a.get("given", "")})
        if authors:
            item["author"] = authors
        if rec.get("year"):
            item["issued"] = {"date-parts": [[int(rec["year"])]]}
        if rec.get("venue"):
            item["container-title"] = rec["venue"]
        if rec.get("volume"):
            item["volume"] = rec["volume"]
        if rec.get("issue"):
            item["issue"] = rec["issue"]
        if rec.get("pages"):
            item["page"] = rec["pages"]
        if rec.get("publisher"):
            item["publisher"] = rec["publisher"]
        if rec.get("doi"):
            item["DOI"] = rec["doi"]
        if rec.get("url"):
            item["URL"] = rec["url"]
        if rec.get("abstract"):
            item["abstract"] = rec["abstract"]
        out.append(item)
    return out
