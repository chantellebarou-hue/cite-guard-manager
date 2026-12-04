#!/usr/bin/env python3
"""Universal manuscript reader, sentence/zone indexer, citation extractor, placement analyzer,
format-preserving editable writer (.md, .txt, .tex, and pure-stdlib OOXML .docx), and preview renderer."""

from __future__ import annotations

import copy
import io
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bib_io import parse_plain_reference_list
from common import (
    detect_runtime_tools,
    extract_numbers_from_text,
    extract_pdf_text_pages,
    has_cjk,
    normalize_superscript_digits,
    normalize_title,
    read_text_safely,
    sha256_file,
)

# XML namespaces for OOXML (.docx)
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML_NS = "http://www.w3.org/XML/1998/namespace"
W_TAG = f"{{{W_NS}}}"

# Register standard WordprocessingML namespaces to preserve clean XML serialization
_DOCX_NS_MAP = {
    "w": W_NS,
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
    "w14": "http://schemas.microsoft.com/office/word/2010/wordml",
    "w15": "http://schemas.microsoft.com/office/word/2012/wordml",
}
for _prefix, _uri in _DOCX_NS_MAP.items():
    ET.register_namespace(_prefix, _uri)


# ---------------------------------------------------------------------------
# Sentence Segmentation (academic CJK + English aware)
# ---------------------------------------------------------------------------
_ABBREV_RE = re.compile(
    r"\b(?:et al|Fig|Figs|Tab|Tabs|Table|Eq|Eqs|Sec|Ref|Refs|Dr|Prof|Mr|Mrs|Ms|vs|e\.g|i\.e|cf|No|Vol|pp|p|Inc|Ltd|Co|al|St|Jr|Sr)\.$",
    re.I,
)


def split_academic_sentences(text: str) -> List[Tuple[int, int, str]]:
    """Split text into [(start_offset, end_offset, sentence_text), ...] respecting academic abbreviations."""
    if not text or not text.strip():
        return []
    n = len(text)
    spans: List[Tuple[int, int, str]] = []
    start = 0
    i = 0
    while i < n:
        ch = text[i]
        is_end = False
        if ch in "。？！":
            # Include trailing closing quotes or citation brackets attached right after period
            end = i + 1
            while end < n and text[end] in '”’"」』）)':
                end += 1
            is_end = True
        elif ch in ".?!":
            # Check not decimal number (3.14), not abbreviation (et al., Fig. 1), followed by whitespace or EOL
            nxt = text[i + 1] if i + 1 < n else ""
            prv = text[i - 1] if i > 0 else ""
            if ch == "." and prv.isdigit() and nxt.isdigit():
                is_end = False
            elif nxt == "" or nxt.isspace() or nxt in '"\'”’)]^':
                prefix = text[max(start, i - 16) : i + 1]
                if ch == "." and _ABBREV_RE.search(prefix):
                    is_end = False
                elif ch == "." and i >= 2 and text[i - 1].isupper() and (i == 1 or text[i - 2] in " ."):
                    # Initial like "A. Smith"
                    is_end = False
                else:
                    end = i + 1
                    while end < n and text[end] in '"\'”’)]':
                        end += 1
                    # Also include trailing Nature-style superscript ^1^ or [1] attached immediately after period
                    m_sup = re.match(r"^(?:\^\[?\d[\d,\-–\s]*\]?\^|<sup>\[?\d[\d,\-–\s]*\]?</sup>)", text[end:])
                    if m_sup:
                        end += m_sup.end()
                    is_end = True
        if is_end:
            seg = text[start:end].strip()
            if seg:
                # Compute trimmed start/end offsets
                s_off = text.find(seg, start, end)
                spans.append((s_off, s_off + len(seg), seg))
            start = end
            i = end
            continue
        i += 1
    rem = text[start:].strip()
    if rem:
        s_off = text.find(rem, start)
        spans.append((s_off, s_off + len(rem), rem))
    return spans


# ---------------------------------------------------------------------------
# Citation Span Extraction (Numeric, Superscript, LaTeX, Author-Year, Footnote)
# ---------------------------------------------------------------------------
_RE_LATEX_CITE = re.compile(
    r"\\(?:cite|citep|citet|autocite|footcite|textcite|parencite|citeauthor|citeyear)\*?(?:\[[^\]]*\]){0,2}\{([^}]+)\}"
)
_RE_REF_UID_ANCHOR = re.compile(
    r"(?<![A-Za-z0-9_`\\])\[(?P<uids>REF_\d{4}(?:\s*[,;]\s*REF_\d{4})*)\]"
)
_RE_NUM_BRACKET = re.compile(
    r"(?<![A-Za-z0-9_`\\])"
    r"(?:(?P<sup_caret>\^\[(?P<cnums>\d+(?:\s*[-–—]\s*\d+)?(?:\s*[,，]\s*\d+(?:\s*[-–—]\s*\d+)?)*)\]\^)"
    r"|(?P<sup_html><sup>\[?(?P<hnums>\d+(?:\s*[-–—]\s*\d+)?(?:\s*[,，]\s*\d+(?:\s*[-–—]\s*\d+)?)*)\]?</sup>)"
    r"|(?P<ieee_chain>\[\d+\](?:\s*[-–—]\s*\[\d+\]|\s*,\s*\[\d+\])+)"
    r"|(?P<fullwidth>［(?P<fwnums>\d+(?:\s*[-–—]\s*\d+)?(?:\s*[,，]\s*\d+(?:\s*[-–—]\s*\d+)?)*)］)"
    r"|(?P<plain>\[(?P<pnums>\d+(?:\s*[-–—]\s*\d+)?(?:\s*[,，]\s*\d+(?:\s*[-–—]\s*\d+)?)*)\])(?!\s*\())"
)
# Unicode superscript citation sequence e.g. ¹⁻³ or ¹˒² after a word/CJK/period (excludes units like m², cm³, 10⁻³, s⁻¹)
_RE_UNICODE_SUP = re.compile(
    r"(?<![0-9\s×x*/^⁻⁺])(?<!\bm)(?<!\bcm)(?<!\bmm)(?<!\bkm)(?<!\bs)(?<!\bg)(?<!\bL)(?<!\bFe)(?<!\bCa)(?<!\bMg)(?<!\bNa)(?<!\bCl)(?<!\bO)(?<!\bH)"
    r"([¹²³⁴⁵⁶⁷⁸⁹][⁰¹²³⁴⁵⁶⁷⁸⁹]*(?:[⁻–—,，˒][¹²³⁴⁵⁶⁷⁸⁹][⁰¹²³⁴⁵⁶⁷⁸⁹]*)*)"
    r"(?![⁺⁻])"
)
_RE_FOOTNOTE_REF = re.compile(r"(?<!\[)\[\^([A-Za-z0-9_\-]+)\](?!:)")
# Parenthetical Author-Year: (Smith, 2020; Zhang et al., 2023a) or (张三 等, 2023)
_AY_ITEM = (
    r"(?:[A-Z][A-Za-z'\-]+(?:\s+(?:van|von|de|del|der|la|le)\s+[A-Z][A-Za-z'\-]+)?"
    r"(?:\s+(?:&|and)\s+[A-Z][A-Za-z'\-]+|\s+et\s+al\.?)?"
    r"|[\u4e00-\u9fff]{2,6}(?:[和与及、][\u4e00-\u9fff]{2,6}|\s*等)?)"
    r"\s*[,，]?\s*(?:19|20)\d{2}[a-z]?(?:\s*,\s*(?:19|20)\d{2}[a-z]?)*"
)
_RE_AY_PAREN = re.compile(rf"[(（](?:(?:see|cf\.|e\.g\.,|参见)\s+)?({_AY_ITEM}(?:\s*[;；]\s*{_AY_ITEM})*)[)）]")
_RE_AY_NARR = re.compile(
    r"\b([A-Z][A-Za-z'\-]+(?:\s+(?:&|and)\s+[A-Z][A-Za-z'\-]+|\s+et\s+al\.?))\s*\(((?:19|20)\d{2}[a-z]?)\)"
    r"|([\u4e00-\u9fff]{2,4}(?:等|[和与][\u4e00-\u9fff]{2,4})?)\s*[（(]((?:19|20)\d{2}[a-z]?)[）)]"
)


def _expand_num_expr(expr: str) -> List[int]:
    """Expand '1, 3-5, 8' or '[1]–[3], [5]' into [1, 3, 4, 5, 8]."""
    cleaned = expr.replace("[", "").replace("]", "").replace("，", ",").replace("–", "-").replace("—", "-")
    nums: List[int] = []
    for part in cleaned.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a <= b and b - a <= 100:
                nums.extend(range(a, b + 1))
            else:
                nums.extend([a, b])
        elif part.isdigit():
            nums.append(int(part))
    return nums


def extract_citations_from_text(
    text: str,
    is_latex: bool = False,
    docx_superscript_spans: Optional[List[Tuple[int, int]]] = None,
) -> List[Dict[str, Any]]:
    """Extract all citation spans with exact start/end character offsets, avoiding code spans & markdown links."""
    if not text:
        return []
    # Mask inline backtick code spans
    masked = list(text)
    for cm in re.finditer(r"`[^`]*`", text):
        for k in range(cm.start(), cm.end()):
            masked[k] = " "
    scan = "".join(masked)

    hits: List[Dict[str, Any]] = []
    occupied: List[Tuple[int, int]] = []

    def overlaps(s: int, e: int) -> bool:
        return any(not (e <= os_ or s >= oe_) for os_, oe_ in occupied)

    # 0. Canonical [REF_0001, REF_0002] drafting anchors (draft_from_sources mode)
    for m in _RE_REF_UID_ANCHOR.finditer(scan):
        s, e = m.start(), m.end()
        if overlaps(s, e):
            continue
        uids = [u.strip() for u in re.split(r"[,;]+", m.group("uids")) if u.strip()]
        hits.append({
            "start": s,
            "end": e,
            "raw": text[s:e],
            "kind": "canonical_anchor",
            "mode": "parenthetical",
            "keys": uids,
            "numbers": [],
        })
        occupied.append((s, e))

    # 1. LaTeX \cite{...}
    if is_latex or "\\" in scan:
        for m in _RE_LATEX_CITE.finditer(scan):
            s, e = m.start(), m.end()
            if overlaps(s, e):
                continue
            keys = [k.strip() for k in m.group(1).split(",") if k.strip()]
            hits.append({
                "start": s,
                "end": e,
                "raw": text[s:e],
                "kind": "latex_cite",
                "mode": "narrative" if ("citet" in text[s:e] or "textcite" in text[s:e]) else "parenthetical",
                "keys": keys,
                "numbers": [],
            })
            occupied.append((s, e))

    # 2. Numeric bracket / fullwidth bracket / superscript citations
    for m in _RE_NUM_BRACKET.finditer(scan):
        s, e = m.start(), m.end()
        if overlaps(s, e):
            continue
        expr = (
            m.group("cnums")
            or m.group("hnums")
            or m.group("ieee_chain")
            or m.group("fwnums")
            or m.group("pnums")
            or ""
        )
        nums = _expand_num_expr(expr)
        if not nums:
            continue
        if len(nums) == 1 and nums[0] >= 1900:
            continue
        kind = "numeric_superscript" if (m.group("sup_caret") or m.group("sup_html")) else "numeric_bracket"
        hits.append({
            "start": s,
            "end": e,
            "raw": text[s:e],
            "kind": kind,
            "mode": "parenthetical",
            "keys": [str(n) for n in nums],
            "numbers": nums,
        })
        occupied.append((s, e))

    # 2b. Bare Word OOXML superscript numbers (e.g. Nature/CN superscript run "1,2" or "1-3" without brackets)
    for ss, se in (docx_superscript_spans or []):
        if overlaps(ss, se):
            continue
        seg = text[ss:se].strip()
        if re.fullmatch(r"\d+(?:\s*[-–—]\s*\d+)?(?:\s*[,，]\s*\d+(?:\s*[-–—]\s*\d+)?)*", seg):
            # Exclude mathematical exponents immediately after digit/variable like 10^3 or x^2
            prev_ch = text[ss - 1] if ss > 0 else ""
            if prev_ch.isdigit() or (len(seg) == 1 and ss >= 2 and text[ss - 2 : ss].lower() in ("cm", "mm", "km", " m")):
                continue
            nums = _expand_num_expr(seg)
            if nums and not (len(nums) == 1 and nums[0] >= 1900):
                hits.append({
                    "start": ss,
                    "end": se,
                    "raw": text[ss:se],
                    "kind": "numeric_superscript_bare",
                    "mode": "parenthetical",
                    "keys": [str(n) for n in nums],
                    "numbers": nums,
                })
                occupied.append((ss, se))

    # 2c. Unicode superscript digits/ranges (¹⁻³, ¹˒²)
    for m in _RE_UNICODE_SUP.finditer(scan):
        s, e = m.start(), m.end()
        if overlaps(s, e):
            continue
        norm = normalize_superscript_digits(m.group(1))
        nums = _expand_num_expr(norm)
        if nums and all(1 <= n <= 500 for n in nums):
            hits.append({
                "start": s,
                "end": e,
                "raw": text[s:e],
                "kind": "numeric_superscript_unicode",
                "mode": "parenthetical",
                "keys": [str(n) for n in nums],
                "numbers": nums,
            })
            occupied.append((s, e))

    # 3. Footnote refs [^fn1]
    for m in _RE_FOOTNOTE_REF.finditer(scan):
        s, e = m.start(), m.end()
        if overlaps(s, e):
            continue
        hits.append({
            "start": s,
            "end": e,
            "raw": text[s:e],
            "kind": "footnote_ref",
            "mode": "footnote",
            "keys": [m.group(1)],
            "numbers": [],
        })
        occupied.append((s, e))

    # 4. Parenthetical Author-Year
    for m in _RE_AY_PAREN.finditer(scan):
        s, e = m.start(), m.end()
        if overlaps(s, e):
            continue
        inner = m.group(1)
        items = [it.strip() for it in re.split(r"[;；]+", inner) if it.strip()]
        keys: List[str] = []
        for it in items:
            # Handle multi-year "(Smith, 2020, 2021)"
            ym = re.findall(r"(?:19|20)\d{2}[a-z]?", it)
            auth = re.sub(r"[,，]?\s*(?:19|20)\d{2}[a-z]?.*$", "", it).strip()
            for y in ym:
                keys.append(f"{auth}, {y}")
        if keys:
            hits.append({
                "start": s,
                "end": e,
                "raw": text[s:e],
                "kind": "author_year_paren",
                "mode": "parenthetical",
                "keys": keys,
                "numbers": [],
            })
            occupied.append((s, e))

    # 5. Narrative Author-Year
    for m in _RE_AY_NARR.finditer(scan):
        s, e = m.start(), m.end()
        if overlaps(s, e):
            continue
        auth = (m.group(1) or m.group(3) or "").strip()
        yr = (m.group(2) or m.group(4) or "").strip()
        if auth and yr:
            hits.append({
                "start": s,
                "end": e,
                "raw": text[s:e],
                "kind": "author_year_narrative",
                "mode": "narrative",
                "keys": [f"{auth}, {yr}"],
                "numbers": [],
            })
            occupied.append((s, e))

    hits.sort(key=lambda h: h["start"])
    return hits


# ---------------------------------------------------------------------------
# Reference Section Detection
# ---------------------------------------------------------------------------
_REF_HEADING_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:references|bibliography|works\s+cited|参考文献|引用文献)\s*$",
    re.I,
)
_CAPTION_RE = re.compile(r"^(?:\*\*)?(?:fig\.?|figure|table|tab\.?|图|表)\s*\d+", re.I)
_APPENDIX_RE = re.compile(r"^(?:#{1,4}\s*)?(?:appendix|supplementary|附录|补充材料)", re.I)


# ---------------------------------------------------------------------------
# Manuscript Readers (.md, .txt, .tex, .docx, .pdf)
# ---------------------------------------------------------------------------
def _extract_docx_para_text_and_sup_spans(p_el: ET.Element) -> Tuple[str, List[Tuple[int, int]]]:
    """Return full paragraph text and coalesced (start, end) offsets of OOXML superscript runs."""
    pieces: List[str] = []
    sup_spans: List[Tuple[int, int]] = []
    cursor = 0
    for r in p_el.findall(f".//{W_TAG}r"):
        rtxt = "".join(t.text or "" for t in r.findall(f"{W_TAG}t"))
        if not rtxt:
            continue
        va = r.find(f"{W_TAG}rPr/{W_TAG}vertAlign")
        is_sup = va is not None and va.attrib.get(f"{W_TAG}val") == "superscript"
        start, end = cursor, cursor + len(rtxt)
        if is_sup:
            if sup_spans and sup_spans[-1][1] == start:
                sup_spans[-1] = (sup_spans[-1][0], end)
            else:
                sup_spans.append((start, end))
        pieces.append(rtxt)
        cursor = end
    return "".join(pieces), sup_spans


def _read_docx_structure(path: Path) -> Dict[str, Any]:
    """Pure-stdlib OOXML reader extracting paragraphs, tables, footnotes, superscript spans, and bibliography."""
    blocks: List[Dict[str, Any]] = []
    embedded_ref_lines: List[str] = []
    in_ref_section = False
    in_appendix = False
    current_section = "Document Body"
    block_idx = 0

    with zipfile.ZipFile(path, "r") as zf:
        doc_xml = zf.read("word/document.xml")
        doc_root = ET.fromstring(doc_xml)
        body = doc_root.find(f"{W_TAG}body")
        if body is not None:
            for child_i, child in enumerate(list(body)):
                tag = child.tag.split("}")[-1]
                if tag == "p":
                    txt, sup_spans = _extract_docx_para_text_and_sup_spans(child)
                    pstyle_el = child.find(f"{W_TAG}pPr/{W_TAG}pStyle")
                    pstyle = pstyle_el.attrib.get(f"{W_TAG}val", "") if pstyle_el is not None else ""
                    stripped = txt.strip()
                    if _REF_HEADING_RE.match(stripped):
                        in_ref_section = True
                        blocks.append({
                            "block_id": f"B{block_idx:04d}",
                            "xml_part": "word/document.xml",
                            "xml_path": f"body/p[{child_i}]",
                            "zone": "references_heading",
                            "section": "References",
                            "text": txt,
                            "docx_superscript_spans": sup_spans,
                            "pstyle": pstyle,
                        })
                        block_idx += 1
                        continue
                    if in_ref_section:
                        if stripped:
                            embedded_ref_lines.append(stripped)
                        blocks.append({
                            "block_id": f"B{block_idx:04d}",
                            "xml_part": "word/document.xml",
                            "xml_path": f"body/p[{child_i}]",
                            "zone": "references_entry",
                            "section": "References",
                            "text": txt,
                            "docx_superscript_spans": sup_spans,
                            "pstyle": pstyle,
                        })
                        block_idx += 1
                        continue
                    if pstyle.lower().startswith("heading") or _APPENDIX_RE.match(stripped):
                        current_section = stripped or current_section
                        if _APPENDIX_RE.match(stripped):
                            in_appendix = True
                        zone = "heading"
                    elif _CAPTION_RE.match(stripped):
                        zone = "figure_caption" if re.match(r"^(?:fig|图)", stripped, re.I) else "table_caption"
                    elif in_appendix:
                        zone = "appendix"
                    else:
                        zone = "body"
                    if stripped:
                        blocks.append({
                            "block_id": f"B{block_idx:04d}",
                            "xml_part": "word/document.xml",
                            "xml_path": f"body/p[{child_i}]",
                            "zone": zone,
                            "section": current_section,
                            "text": txt,
                            "docx_superscript_spans": sup_spans,
                            "pstyle": pstyle,
                        })
                        block_idx += 1
                elif tag == "tbl":
                    for r_i, tr in enumerate(child.findall(f"{W_TAG}tr")):
                        for c_i, tc in enumerate(tr.findall(f"{W_TAG}tc")):
                            for p_i, p in enumerate(tc.findall(f"{W_TAG}p")):
                                txt, sup_spans = _extract_docx_para_text_and_sup_spans(p)
                                if txt.strip():
                                    blocks.append({
                                        "block_id": f"B{block_idx:04d}",
                                        "xml_part": "word/document.xml",
                                        "xml_path": f"body/tbl[{child_i}]/tr[{r_i}]/tc[{c_i}]/p[{p_i}]",
                                        "zone": "table",
                                        "section": current_section,
                                        "text": txt,
                                        "docx_superscript_spans": sup_spans,
                                        "pstyle": "TableCell",
                                    })
                                    block_idx += 1

        # Also read footnotes & endnotes if present
        for part_name, zone_name in (("word/footnotes.xml", "footnote"), ("word/endnotes.xml", "footnote")):
            if part_name in zf.namelist():
                fn_root = ET.fromstring(zf.read(part_name))
                item_tag = "footnote" if "footnote" in part_name else "endnote"
                for fn_i, fn in enumerate(fn_root.findall(f"{W_TAG}{item_tag}")):
                    fid = fn.attrib.get(f"{W_TAG}id", str(fn_i))
                    if fid in ("-1", "0"):
                        continue
                    for p_i, p in enumerate(fn.findall(f"{W_TAG}p")):
                        txt, sup_spans = _extract_docx_para_text_and_sup_spans(p)
                        if txt.strip():
                            blocks.append({
                                "block_id": f"B{block_idx:04d}",
                                "xml_part": part_name,
                                "xml_path": f"{item_tag}[id={fid}]/p[{p_i}]",
                                "zone": zone_name,
                                "section": f"Footnote {fid}",
                                "text": txt,
                                "docx_superscript_spans": sup_spans,
                                "pstyle": "FootnoteText",
                            })
                            block_idx += 1

    return {
        "format": "docx",
        "editable": True,
        "blocks": blocks,
        "embedded_ref_text": "\n".join(embedded_ref_lines),
    }


def _read_text_manuscript_structure(path: Path, fmt: str) -> Dict[str, Any]:
    text, enc = read_text_safely(path)
    if text is None:
        return {"format": fmt, "editable": False, "error": f"decode_failed:{enc}", "blocks": [], "embedded_ref_text": ""}

    lines = text.splitlines()
    blocks: List[Dict[str, Any]] = []
    embedded_ref_lines: List[str] = []
    in_ref_section = False
    in_appendix = False
    in_code_fence = False
    current_section = "Title / Frontmatter"
    block_idx = 0

    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        stripped = ln.strip()

        if fmt == "markdown" and stripped.startswith("```"):
            in_code_fence = not in_code_fence
            blocks.append({
                "block_id": f"B{block_idx:04d}",
                "line_start": i + 1,
                "line_end": i + 1,
                "zone": "code",
                "section": current_section,
                "text": ln,
            })
            block_idx += 1
            i += 1
            continue
        if in_code_fence:
            blocks.append({
                "block_id": f"B{block_idx:04d}",
                "line_start": i + 1,
                "line_end": i + 1,
                "zone": "code",
                "section": current_section,
                "text": ln,
            })
            block_idx += 1
            i += 1
            continue

        # Detect bibliography section start
        if (
            _REF_HEADING_RE.match(stripped)
            or (fmt == "latex" and (r"\begin{thebibliography}" in stripped or re.match(r"\\section\*?\{(?:References|参考文献)\}", stripped, re.I)))
        ):
            in_ref_section = True
            blocks.append({
                "block_id": f"B{block_idx:04d}",
                "line_start": i + 1,
                "line_end": i + 1,
                "zone": "references_heading",
                "section": "References",
                "text": ln,
            })
            block_idx += 1
            i += 1
            continue

        if in_ref_section:
            if fmt == "latex" and r"\end{thebibliography}" in stripped:
                in_ref_section = False
                blocks.append({
                    "block_id": f"B{block_idx:04d}",
                    "line_start": i + 1,
                    "line_end": i + 1,
                    "zone": "references_end",
                    "section": "References",
                    "text": ln,
                })
                block_idx += 1
                i += 1
                continue
            if fmt == "markdown" and re.match(r"^#{1,3}\s+", stripped) and not _REF_HEADING_RE.match(stripped):
                in_ref_section = False
                # fall through to heading handling
            else:
                if stripped:
                    embedded_ref_lines.append(stripped)
                blocks.append({
                    "block_id": f"B{block_idx:04d}",
                    "line_start": i + 1,
                    "line_end": i + 1,
                    "zone": "references_entry",
                    "section": "References",
                    "text": ln,
                })
                block_idx += 1
                i += 1
                continue

        # Blank line
        if not stripped:
            blocks.append({
                "block_id": f"B{block_idx:04d}",
                "line_start": i + 1,
                "line_end": i + 1,
                "zone": "blank",
                "section": current_section,
                "text": ln,
            })
            block_idx += 1
            i += 1
            continue

        # Headings
        if (fmt == "markdown" and re.match(r"^#{1,6}\s+", stripped)) or (
            fmt == "latex" and re.match(r"^\\(?:part|chapter|section|subsection|subsubsection)\*?\{", stripped)
        ):
            current_section = stripped.lstrip("# ").strip()
            if _APPENDIX_RE.match(current_section) or r"\appendix" in stripped:
                in_appendix = True
            blocks.append({
                "block_id": f"B{block_idx:04d}",
                "line_start": i + 1,
                "line_end": i + 1,
                "zone": "heading",
                "section": current_section,
                "text": ln,
            })
            block_idx += 1
            i += 1
            continue

        # Footnote definition line [^1]: ...
        if re.match(r"^\[\^[A-Za-z0-9_\-]+\]:", stripped):
            blocks.append({
                "block_id": f"B{block_idx:04d}",
                "line_start": i + 1,
                "line_end": i + 1,
                "zone": "footnote",
                "section": current_section,
                "text": ln,
            })
            block_idx += 1
            i += 1
            continue

        # Markdown table row
        if fmt == "markdown" and stripped.startswith("|") and "|" in stripped[1:]:
            blocks.append({
                "block_id": f"B{block_idx:04d}",
                "line_start": i + 1,
                "line_end": i + 1,
                "zone": "table",
                "section": current_section,
                "text": ln,
            })
            block_idx += 1
            i += 1
            continue

        # Caption
        if _CAPTION_RE.match(stripped) or (fmt == "latex" and r"\caption{" in stripped):
            zone = "figure_caption" if re.search(r"(?:fig|图)", stripped[:25], re.I) else "table_caption"
            blocks.append({
                "block_id": f"B{block_idx:04d}",
                "line_start": i + 1,
                "line_end": i + 1,
                "zone": zone,
                "section": current_section,
                "text": ln,
            })
            block_idx += 1
            i += 1
            continue

        # Regular paragraph line(s) — keep line-accurate blocks for clean diffing
        zone = "appendix" if in_appendix else "body"
        blocks.append({
            "block_id": f"B{block_idx:04d}",
            "line_start": i + 1,
            "line_end": i + 1,
            "zone": zone,
            "section": current_section,
            "text": ln,
        })
        block_idx += 1
        i += 1

    return {
        "format": fmt,
        "editable": True,
        "raw_text": text,
        "blocks": blocks,
        "embedded_ref_text": "\n".join(embedded_ref_lines),
    }


def load_manuscript(path: Path) -> Dict[str, Any]:
    """Load and structurally parse any manuscript (.md, .txt, .tex, .docx, .pdf)."""
    ext = path.suffix.lower()
    if ext == ".docx":
        parsed = _read_docx_structure(path)
    elif ext in (".md", ".markdown"):
        parsed = _read_text_manuscript_structure(path, "markdown")
    elif ext == ".tex":
        parsed = _read_text_manuscript_structure(path, "latex")
    elif ext == ".pdf":
        pages, status = extract_pdf_text_pages(path)
        blocks = []
        for idx, pg in enumerate(pages):
            for p_i, line in enumerate(pg["text"].splitlines()):
                if line.strip():
                    blocks.append({
                        "block_id": f"B{len(blocks):04d}",
                        "page": pg["page"],
                        "line_start": p_i + 1,
                        "line_end": p_i + 1,
                        "zone": "body",
                        "section": f"Page {pg['page']}",
                        "text": line,
                    })
        parsed = {
            "format": "pdf",
            "editable": False,
            "pdf_extract_status": status,
            "blocks": blocks,
            "embedded_ref_text": "",
        }
    else:
        parsed = _read_text_manuscript_structure(path, "plain_text")

    parsed["path"] = str(path)
    parsed["sha256"] = sha256_file(path)

    # Extract sentences and citation occurrences across all active (non-reference, non-code, non-blank) blocks
    is_latex = parsed["format"] == "latex"
    sentences: List[Dict[str, Any]] = []
    occurrences: List[Dict[str, Any]] = []
    sent_seq = 1
    occ_seq = 1

    # Collect defined Markdown footnote IDs (e.g. [^fn1]: ...) so structural footnote pointers are NOT treated as bibliographic citations
    defined_footnotes: set = set()
    for blk in parsed.get("blocks", []):
        if blk["zone"] == "footnote":
            fm = re.match(r"^\[\^([A-Za-z0-9_\-]+)\]:", blk["text"].strip())
            if fm:
                defined_footnotes.add(fm.group(1))

    for blk in parsed.get("blocks", []):
        zone = blk["zone"]
        if zone in ("blank", "code", "references_heading", "references_entry", "references_end"):
            continue
        text = blk["text"]
        if not text.strip():
            continue
        # Skip Markdown table separator rows |---|---|
        if zone == "table" and re.fullmatch(r"[\s|:\-]+", text.strip()):
            continue

        sent_spans = split_academic_sentences(text)
        if not sent_spans:
            sent_spans = [(0, len(text), text)]

        cites_in_block = [
            c for c in extract_citations_from_text(
                text,
                is_latex=is_latex,
                docx_superscript_spans=blk.get("docx_superscript_spans"),
            )
            if not (c["kind"] == "footnote_ref" and all(k in defined_footnotes for k in c["keys"]))
        ]
        for s_idx, (s_start, s_end, s_txt) in enumerate(sent_spans):
            sid = f"S{sent_seq:04d}"
            sent_seq += 1
            sent_cites = []
            for c in cites_in_block:
                if s_start <= c["start"] < s_end or (s_idx == len(sent_spans) - 1 and c["start"] >= s_start):
                    oid = f"CIT_{occ_seq:04d}"
                    occ_seq += 1
                    occ = {
                        "occurrence_id": oid,
                        "block_id": blk["block_id"],
                        "sentence_id": sid,
                        "zone": zone,
                        "section": blk["section"],
                        "block_char_start": c["start"],
                        "block_char_end": c["end"],
                        "raw": c["raw"],
                        "kind": c["kind"],
                        "mode": c["mode"],
                        "keys": c["keys"],
                        "numbers": c["numbers"],
                        "sentence_text": s_txt,
                    }
                    occurrences.append(occ)
                    sent_cites.append(oid)
            # Mask citation spans before extracting scientific claim numbers so [2] or [1-3] never pollute numbers
            masked_sent = list(s_txt)
            for c in cites_in_block:
                if s_start <= c["start"] < s_end:
                    rs = max(0, c["start"] - s_start)
                    re_ = min(len(s_txt), c["end"] - s_start)
                    for k in range(rs, re_):
                        masked_sent[k] = " "
            clean_claim_text = re.sub(r"\s+", " ", "".join(masked_sent)).strip()
            sentences.append({
                "sentence_id": sid,
                "block_id": blk["block_id"],
                "sentence_index_in_block": s_idx,
                "sentences_in_block": len(sent_spans),
                "zone": zone,
                "section": blk["section"],
                "char_start": s_start,
                "char_end": s_end,
                "text": s_txt,
                "claim_text_without_citations": clean_claim_text,
                "numbers": extract_numbers_from_text(clean_claim_text),
                "citation_occurrence_ids": sent_cites,
            })

    # Parse embedded references if present
    embedded_records: List[Dict[str, Any]] = []
    if parsed.get("embedded_ref_text", "").strip():
        embedded_records, _ = parse_plain_reference_list(
            parsed["embedded_ref_text"],
            source_file=f"{path}#embedded_references",
            start_idx=9001,
        )

    parsed["sentences"] = sentences
    parsed["citation_occurrences"] = occurrences
    parsed["embedded_references"] = embedded_records
    return parsed


# ---------------------------------------------------------------------------
# Claim-Level Placement Analyzer ("挂得对")
# ---------------------------------------------------------------------------
_SELF_WORK_RE = re.compile(
    r"(?:^|\b)(?:in this (?:study|paper|work|article)|we (?:propose|present|introduce|develop|demonstrate|evaluate|show|observe|find)|our (?:method|model|framework|results|experiments|approach))|"
    r"(?:本文|本研究|本工作|我们(?:提出|设计|构建|验证|发现|观察到|采用)|实验结果表明|如(?:图|表)\s*\d+\s*所示)",
    re.I,
)
_PRIOR_CLAIM_RE = re.compile(
    r"(?:previous(?:ly)?|prior (?:work|studies)|recent(?:ly)?|literature|benchmark|state-of-the-art|SOTA|reported|demonstrated|proposed by|introduced by|widely used|known to|has been shown|outperforms?|achieves?|"
    r"研究表明|已有研究|先前研究|文献|近年来|学者|提出(?:了)?|报道|证实|普遍认为|基准|最先进|相比之下)",
    re.I,
)


def analyze_citation_placement(
    manuscript: Dict[str, Any],
    canonical_references: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Identify sentences needing citations, placement anti-patterns, and candidate canonical refs."""
    occ_by_id = {o["occurrence_id"]: o for o in manuscript.get("citation_occurrences", [])}
    sentences = manuscript.get("sentences", [])

    # Pre-tokenize canonical references for fast BM25/overlap candidate matching
    ref_profiles: List[Tuple[str, set, List[str], Dict[str, Any]]] = []
    for r in canonical_references:
        blob = " ".join(
            str(x)
            for x in (
                r.get("title") or "",
                r.get("venue") or "",
                r.get("abstract") or "",
                " ".join(r.get("keywords") or []),
                " ".join(a.get("raw", "") for a in (r.get("authors") or [])[:4]),
            )
            if x
        )
        toks = set(normalize_title(blob).split())
        nums = extract_numbers_from_text(blob)
        ref_profiles.append((r["ref_uid"], toks, nums, r))

    def top_candidates(sent_text: str, sent_nums: List[str], k: int = 3) -> List[Dict[str, Any]]:
        stoks = {t for t in normalize_title(sent_text).split() if len(t) >= 2}
        if not stoks and not has_cjk(sent_text):
            return []
        # Also extract CJK bigrams for Chinese overlap
        cjk_bg = {sent_text[i : i + 2] for i in range(len(sent_text) - 1) if has_cjk(sent_text[i : i + 2])}
        scored: List[Tuple[float, Dict[str, Any]]] = []
        for ruid, rtoks, rnums, r in ref_profiles:
            word_ov = len(stoks & rtoks)
            rblob = f"{r.get('title') or ''} {r.get('abstract') or ''}"
            cjk_ov = sum(1 for bg in cjk_bg if bg in rblob) if cjk_bg else 0
            num_ov = len(set(sent_nums) & set(rnums))
            # Check explicit author surname or year mention in sentence
            auth_bonus = 0.0
            for a in (r.get("authors") or [])[:2]:
                fam = a.get("family") or ""
                if fam and len(fam) >= 2 and fam.lower() in sent_text.lower():
                    auth_bonus += 2.5
            score = word_ov * 1.2 + cjk_ov * 0.6 + num_ov * 2.0 + auth_bonus
            if score >= 1.8:
                scored.append((round(score, 2), {
                    "ref_uid": ruid,
                    "score": round(score, 2),
                    "title": r.get("title"),
                    "year": r.get("year"),
                    "first_author": (r.get("authors") or [{}])[0].get("raw"),
                    "matched_numbers": sorted(set(sent_nums) & set(rnums)),
                }))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [item for _, item in scored[:k]]

    placement_diagnostics: List[Dict[str, Any]] = []
    uncited_claim_candidates: List[Dict[str, Any]] = []

    # Group sentences by block_id to detect paragraph-end citation dumping
    by_block: Dict[str, List[Dict[str, Any]]] = {}
    for s in sentences:
        by_block.setdefault(s["block_id"], []).append(s)

    for blk_id, blk_sents in by_block.items():
        # Count citations across sentences in this paragraph
        n_sents = len(blk_sents)
        for s in blk_sents:
            sid = s["sentence_id"]
            txt = s["text"]
            zone = s["zone"]
            cids = s["citation_occurrence_ids"]
            is_self = bool(_SELF_WORK_RE.search(txt))
            is_prior = bool(_PRIOR_CLAIM_RE.search(txt))
            has_quant = bool(s["numbers"])
            total_refs_in_sent = sum(len(occ_by_id[cid]["keys"]) for cid in cids)

            # 1. Anti-pattern: Paragraph-end citation dump
            if (
                zone in ("body", "appendix")
                and n_sents >= 2
                and s["sentence_index_in_block"] == n_sents - 1
                and total_refs_in_sent >= 2
                and all(not prev_s["citation_occurrence_ids"] for prev_s in blk_sents[:-1])
            ):
                prior_uncited = [
                    ps["sentence_id"]
                    for ps in blk_sents[:-1]
                    if bool(_PRIOR_CLAIM_RE.search(ps["text"])) or bool(ps["numbers"])
                ]
                if prior_uncited or is_self:
                    placement_diagnostics.append({
                        "issue_type": "paragraph_end_citation_dump",
                        "severity": "warning",
                        "sentence_id": sid,
                        "block_id": blk_id,
                        "zone": zone,
                        "citation_occurrence_ids": cids,
                        "earlier_claim_sentences": prior_uncited,
                        "is_self_work_sentence": is_self,
                        "message": (
                            f"{total_refs_in_sent} citations are clustered on the final sentence ({sid}) of a {n_sents}-sentence paragraph"
                            + (" (which describes the authors' own work!)" if is_self else "")
                            + (f", while earlier claim sentences {prior_uncited} are uncited." if prior_uncited else ".")
                        ),
                    })

            # 2. Anti-pattern: Citation attached to author's own result/proposal sentence
            if zone in ("body", "appendix") and is_self and cids and not is_prior:
                placement_diagnostics.append({
                    "issue_type": "citation_on_self_work_sentence",
                    "severity": "review",
                    "sentence_id": sid,
                    "block_id": blk_id,
                    "zone": zone,
                    "citation_occurrence_ids": cids,
                    "message": f"Sentence {sid} appears to state the authors' own contribution/result yet carries citation(s) {cids}; verify whether citation belongs on a prior-work clause or earlier sentence.",
                })

            # 3. Anti-pattern: Citation in figure/table caption (check if attributing external source or misplaced)
            if zone in ("figure_caption", "table_caption") and cids:
                if not re.search(r"(?:adapted from|source|data from|reproduced|数据来源|改编自|引自|来源)", txt, re.I):
                    placement_diagnostics.append({
                        "issue_type": "caption_citation_verify",
                        "severity": "review",
                        "sentence_id": sid,
                        "block_id": blk_id,
                        "zone": zone,
                        "citation_occurrence_ids": cids,
                        "message": f"Caption {sid} contains citation(s) {cids} without explicit source-attribution phrasing; verify if citation is misplaced from body text.",
                    })

            # 4. Uncited claim sentence that likely needs a citation
            if zone in ("body", "appendix") and not cids and not is_self and (is_prior or has_quant):
                cands = top_candidates(txt, s["numbers"])
                uncited_claim_candidates.append({
                    "sentence_id": sid,
                    "block_id": blk_id,
                    "zone": zone,
                    "section": s["section"],
                    "text": txt,
                    "signals": {"prior_work_cue": is_prior, "quantitative_claim": has_quant, "numbers": s["numbers"]},
                    "candidate_references": cands,
                })

    return {
        "summary": {
            "total_sentences": len(sentences),
            "total_existing_citation_occurrences": len(manuscript.get("citation_occurrences", [])),
            "placement_warnings": len(placement_diagnostics),
            "uncited_claim_candidates": len(uncited_claim_candidates),
        },
        "placement_diagnostics": placement_diagnostics,
        "uncited_claim_candidates": uncited_claim_candidates,
    }


# ---------------------------------------------------------------------------
# Format-Preserving Editable Manuscript Writers (.md/.txt/.tex and .docx)
# ---------------------------------------------------------------------------
def write_updated_text_manuscript(
    manuscript: Dict[str, Any],
    updated_blocks: Dict[str, str],
    bibliography_lines: List[str],
    out_path: Path,
    ref_heading: Optional[str] = None,
    section_reorder: Optional[List[str]] = None,
) -> str:
    """Reconstruct editable .md / .txt / .tex with updated blocks and synchronized bibliography."""
    fmt = manuscript.get("format", "markdown")
    blocks = list(manuscript.get("blocks", []))

    # Optional section reordering (preserving level-1 document title / frontmatter and references at end)
    if section_reorder:
        front: List[Dict[str, Any]] = []
        ref_tail: List[Dict[str, Any]] = []
        sec_groups: List[Tuple[str, List[Dict[str, Any]]]] = []
        cur_name: Optional[str] = None
        cur_list: List[Dict[str, Any]] = []
        for b in blocks:
            if b["zone"] in ("references_heading", "references_entry", "references_end"):
                ref_tail.append(b)
            elif b["zone"] == "heading":
                # Keep top-level H1 document title (# Title) in frontmatter if before any reorderable ## section
                is_h1_title = (
                    fmt == "markdown"
                    and re.match(r"^#\s+[^#]", b["text"].strip()) is not None
                    and cur_name is None
                    and not any(t.lower() in b["section"].lower() for t in section_reorder)
                )
                if is_h1_title:
                    front.append(b)
                else:
                    if cur_name is not None:
                        sec_groups.append((cur_name, cur_list))
                    cur_name = b["section"]
                    cur_list = [b]
            else:
                if cur_name is None:
                    front.append(b)
                else:
                    cur_list.append(b)
        if cur_name is not None:
            sec_groups.append((cur_name, cur_list))

        reordered: List[Dict[str, Any]] = list(front)
        used_idx: set = set()
        for target_sec in section_reorder:
            for idx, (sname, sblks) in enumerate(sec_groups):
                if idx not in used_idx and target_sec.lower() in sname.lower():
                    reordered.extend(sblks)
                    used_idx.add(idx)
                    break
        for idx, (_, sblks) in enumerate(sec_groups):
            if idx not in used_idx:
                reordered.extend(sblks)
        reordered.extend(ref_tail)
        blocks = reordered

    out_lines: List[str] = []
    has_ref_section = False
    ref_written = False

    default_heading = ref_heading or (
        r"\begin{thebibliography}{99}" if fmt == "latex" else ("## 参考文献" if has_cjk(manuscript.get("raw_text", "")) else "## References")
    )

    for b in blocks:
        zone = b["zone"]
        if zone == "references_heading":
            has_ref_section = True
            out_lines.append(b["text"])
            if fmt != "latex":
                out_lines.append("")
            for rline in bibliography_lines:
                out_lines.append(rline)
            ref_written = True
            continue
        if zone == "references_entry":
            continue
        if zone == "references_end":
            out_lines.append(b["text"])
            continue
        txt = updated_blocks.get(b["block_id"], b["text"])
        out_lines.append(txt)

    if not has_ref_section and bibliography_lines:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        out_lines.append(default_heading)
        if fmt != "latex":
            out_lines.append("")
        out_lines.extend(bibliography_lines)
        if fmt == "latex" and r"\begin{thebibliography}" in default_heading:
            out_lines.append(r"\end{thebibliography}")

    final_text = "\n".join(out_lines).rstrip() + "\n"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(final_text, encoding="utf-8")
    return final_text


def _make_docx_run(seg: str, template_rpr: Optional[ET.Element], is_sup: bool = False) -> ET.Element:
    r_el = ET.Element(f"{W_TAG}r")
    rpr = copy.deepcopy(template_rpr) if template_rpr is not None else ET.Element(f"{W_TAG}rPr")
    if is_sup:
        va = rpr.find(f"{W_TAG}vertAlign")
        if va is None:
            va = ET.SubElement(rpr, f"{W_TAG}vertAlign")
        va.set(f"{W_TAG}val", "superscript")
    else:
        va = rpr.find(f"{W_TAG}vertAlign")
        if va is not None and va.attrib.get(f"{W_TAG}val") == "superscript":
            rpr.remove(va)
    if len(list(rpr)) > 0:
        r_el.append(rpr)
    t_el = ET.SubElement(r_el, f"{W_TAG}t")
    if seg.startswith(" ") or seg.endswith(" ") or "  " in seg:
        t_el.set(f"{{{XML_NS}}}space", "preserve")
    t_el.text = seg
    return r_el


def _apply_docx_span_edits(
    p_el: ET.Element,
    span_edits: List[Tuple[int, int, str, bool]],
) -> bool:
    """In-place OOXML run surgery: replaces ONLY character ranges in span_edits [(start, end, replacement, is_sup)],
    preserving 100% of untouched bold/italic/color/hyperlink/math runs in the paragraph!"""
    if not span_edits:
        return True
    # Collect direct-child text runs (leave hyperlinks/math/footnoteRefs untouched unless inside target range)
    children = list(p_el)
    run_entries: List[Dict[str, Any]] = []
    cursor = 0
    for idx, ch in enumerate(children):
        if ch.tag != f"{W_TAG}r":
            continue
        if ch.find(f"{W_TAG}footnoteRef") is not None or ch.find(f"{W_TAG}endnoteRef") is not None:
            continue
        t_nodes = ch.findall(f"{W_TAG}t")
        if not t_nodes:
            continue
        rtxt = "".join(t.text or "" for t in t_nodes)
        run_entries.append({
            "child_idx": idx,
            "el": ch,
            "rpr": ch.find(f"{W_TAG}rPr"),
            "start": cursor,
            "end": cursor + len(rtxt),
            "text": rtxt,
        })
        cursor += len(rtxt)

    if not run_entries:
        return False

    # Verify paragraph doesn't have text inside nested hyperlinks that shifts offsets
    full_via_all = "".join(t.text or "" for t in p_el.findall(f".//{W_TAG}t"))
    full_via_direct = "".join(e["text"] for e in run_entries)
    if full_via_all != full_via_direct:
        return False

    # Build character-level run style map -> apply edits right-to-left -> re-coalesce runs preserving original rPr!
    # Represent text as list of segments: [text_str, rpr_element_or_None, explicit_sup_override_or_None]
    # Note: non-run XML siblings (pPr, bookmarkStart, oMath, footnoteRef) stay in their relative slots;
    # we only rebuild the contiguous run sequence if simple, or map each edit to exact overlapping runs.
    # Perform exact right-to-left surgery on run_entries:
    edits_sorted = sorted(span_edits, key=lambda x: (x[0], x[1]), reverse=True)
    for es, ee, repl, is_sup in edits_sorted:
        # Find overlapping runs (or insertion anchor run when es == ee)
        if es == ee:
            # Insertion: locate run containing es (prefer left run if on boundary)
            target_idx = None
            for ri, re_ent in enumerate(run_entries):
                if re_ent["start"] <= es <= re_ent["end"]:
                    target_idx = ri
                    if es < re_ent["end"]:
                        break
            if target_idx is None:
                target_idx = len(run_entries) - 1
            re_ent = run_entries[target_idx]
            rel = max(0, min(len(re_ent["text"]), es - re_ent["start"]))
            before_txt = re_ent["text"][:rel]
            after_txt = re_ent["text"][rel:]
            base_rpr = re_ent["rpr"]
            new_els: List[ET.Element] = []
            if before_txt:
                new_els.append(_make_docx_run(before_txt, base_rpr, is_sup=(base_rpr is not None and base_rpr.find(f"{W_TAG}vertAlign") is not None)))
            if repl:
                new_els.append(_make_docx_run(repl, base_rpr, is_sup=is_sup))
            if after_txt:
                new_els.append(_make_docx_run(after_txt, base_rpr, is_sup=(base_rpr is not None and base_rpr.find(f"{W_TAG}vertAlign") is not None)))
            pos_in_p = list(p_el).index(re_ent["el"])
            p_el.remove(re_ent["el"])
            for offset_i, nel in enumerate(new_els):
                p_el.insert(pos_in_p + offset_i, nel)
            # Re-index run_entries cleanly for any further left-side edits
            run_entries = []
            cur = 0
            for c_i, ch in enumerate(list(p_el)):
                if ch.tag == f"{W_TAG}r" and ch.find(f"{W_TAG}t") is not None:
                    rt = "".join(t.text or "" for t in ch.findall(f"{W_TAG}t"))
                    run_entries.append({"child_idx": c_i, "el": ch, "rpr": ch.find(f"{W_TAG}rPr"), "start": cur, "end": cur + len(rt), "text": rt})
                    cur += len(rt)
            continue

        overlaps = [ri for ri, re_ent in enumerate(run_entries) if not (re_ent["end"] <= es or re_ent["start"] >= ee)]
        if not overlaps:
            continue
        first_ent = run_entries[overlaps[0]]
        last_ent = run_entries[overlaps[-1]]
        prefix_txt = first_ent["text"][: max(0, es - first_ent["start"])]
        suffix_txt = last_ent["text"][max(0, ee - last_ent["start"]) :]
        # Prefer immediately adjacent non-superscript run's rPr (avoid borrowing bold from a distant lead-in run!)
        tpl_rpr = first_ent["rpr"]
        if tpl_rpr is not None and tpl_rpr.find(f"{W_TAG}vertAlign") is not None:
            tpl_rpr = None
            first_i = overlaps[0]
            last_i = overlaps[-1]
            for dist in range(1, len(run_entries)):
                for cand_idx in (first_i - dist, last_i + dist):
                    if 0 <= cand_idx < len(run_entries):
                        cr = run_entries[cand_idx]["rpr"]
                        if cr is None or cr.find(f"{W_TAG}vertAlign") is None:
                            tpl_rpr = cr
                            break
                if tpl_rpr is not None or (first_i - dist >= 0 and run_entries[first_i - dist]["rpr"] is None):
                    break
        new_els = []
        if prefix_txt:
            new_els.append(_make_docx_run(prefix_txt, first_ent["rpr"], is_sup=(first_ent["rpr"] is not None and first_ent["rpr"].find(f"{W_TAG}vertAlign") is not None)))
        if repl:
            new_els.append(_make_docx_run(repl, tpl_rpr, is_sup=is_sup))
        if suffix_txt:
            new_els.append(_make_docx_run(suffix_txt, last_ent["rpr"], is_sup=(last_ent["rpr"] is not None and last_ent["rpr"].find(f"{W_TAG}vertAlign") is not None)))

        pos_in_p = list(p_el).index(first_ent["el"])
        for ri in overlaps:
            el_rm = run_entries[ri]["el"]
            if el_rm in list(p_el):
                p_el.remove(el_rm)
        for offset_i, nel in enumerate(new_els):
            p_el.insert(pos_in_p + offset_i, nel)

        # Refresh run_entries for subsequent right-to-left edits
        run_entries = []
        cur = 0
        for c_i, ch in enumerate(list(p_el)):
            if ch.tag == f"{W_TAG}r" and ch.find(f"{W_TAG}t") is not None:
                rt = "".join(t.text or "" for t in ch.findall(f"{W_TAG}t"))
                run_entries.append({"child_idx": c_i, "el": ch, "rpr": ch.find(f"{W_TAG}rPr"), "start": cur, "end": cur + len(rt), "text": rt})
                cur += len(rt)
    return True


def _rewrite_docx_paragraph(
    p_el: ET.Element,
    new_text: str,
    superscript_spans: Optional[List[Tuple[int, int]]] = None,
    span_edits: Optional[List[Tuple[int, int, str, bool]]] = None,
) -> None:
    """Update a WordprocessingML <w:p> using in-place run surgery when span_edits are provided
    (preserving bold/italic/math runs!), falling back to clean full-paragraph rebuild otherwise."""
    if span_edits:
        if _apply_docx_span_edits(p_el, span_edits):
            return
    ppr = p_el.find(f"{W_TAG}pPr")
    base_rpr = None
    for r in p_el.findall(f"{W_TAG}r"):
        rpr = r.find(f"{W_TAG}rPr")
        if rpr is not None and rpr.find(f"{W_TAG}vertAlign") is None:
            base_rpr = copy.deepcopy(rpr)
            break
    kept_children: List[ET.Element] = []
    if ppr is not None:
        kept_children.append(ppr)
    for child in list(p_el):
        if child is ppr:
            continue
        if child.tag == f"{W_TAG}r" and (
            child.find(f"{W_TAG}footnoteRef") is not None or child.find(f"{W_TAG}endnoteRef") is not None
        ):
            kept_children.append(child)
        p_el.remove(child)
    for kc in kept_children:
        if kc not in list(p_el):
            p_el.append(kc)

    spans = sorted(superscript_spans or [])
    if not spans:
        p_el.append(_make_docx_run(new_text, base_rpr, is_sup=False))
        return
    cursor = 0
    for s, e in spans:
        if s > cursor:
            p_el.append(_make_docx_run(new_text[cursor:s], base_rpr, is_sup=False))
        if e > s:
            p_el.append(_make_docx_run(new_text[s:e], base_rpr, is_sup=True))
        cursor = max(cursor, e)
    if cursor < len(new_text):
        p_el.append(_make_docx_run(new_text[cursor:], base_rpr, is_sup=False))


def write_updated_docx(
    src_path: Path,
    manuscript: Dict[str, Any],
    updated_blocks: Dict[str, str],
    superscript_map: Dict[str, List[Tuple[int, int]]],
    bibliography_lines: List[str],
    out_path: Path,
    ref_heading: Optional[str] = None,
    span_edits_map: Optional[Dict[str, List[Tuple[int, int, str, bool]]]] = None,
) -> Path:
    """Write a 100% valid editable OOXML .docx preserving all non-edited XML parts, styles, bold/italic runs, and superscripts."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    blocks_by_part: Dict[str, List[Dict[str, Any]]] = {}
    for b in manuscript.get("blocks", []):
        blocks_by_part.setdefault(b.get("xml_part", "word/document.xml"), []).append(b)
    se_map = span_edits_map or {}

    with zipfile.ZipFile(src_path, "r") as zin:
        parts: Dict[str, bytes] = {name: zin.read(name) for name in zin.namelist()}

    # 1. Update word/document.xml
    doc_root = ET.fromstring(parts["word/document.xml"])
    body = doc_root.find(f"{W_TAG}body")
    if body is not None:
        children = list(body)
        p_lookup: Dict[str, ET.Element] = {}
        ref_entry_elements: List[ET.Element] = []
        ref_heading_el: Optional[ET.Element] = None
        for idx, ch in enumerate(children):
            tag = ch.tag.split("}")[-1]
            if tag == "p":
                p_lookup[f"body/p[{idx}]"] = ch
            elif tag == "tbl":
                for r_i, tr in enumerate(ch.findall(f"{W_TAG}tr")):
                    for c_i, tc in enumerate(tr.findall(f"{W_TAG}tc")):
                        for p_i, p in enumerate(tc.findall(f"{W_TAG}p")):
                            p_lookup[f"body/tbl[{idx}]/tr[{r_i}]/tc[{c_i}]/p[{p_i}]"] = p

        for b in blocks_by_part.get("word/document.xml", []):
            xp = b.get("xml_path", "")
            el = p_lookup.get(xp)
            if el is None:
                continue
            if b["zone"] == "references_heading":
                ref_heading_el = el
            elif b["zone"] == "references_entry":
                ref_entry_elements.append(el)
            elif b["block_id"] in updated_blocks:
                _rewrite_docx_paragraph(
                    el,
                    updated_blocks[b["block_id"]],
                    superscript_map.get(b["block_id"]),
                    span_edits=se_map.get(b["block_id"]),
                )

        for rel in ref_entry_elements:
            if rel in list(body):
                body.remove(rel)

        sect_pr = body.find(f"{W_TAG}sectPr")
        if ref_heading_el is not None and ref_heading_el in list(body):
            insert_pos = list(body).index(ref_heading_el) + 1
        else:
            insert_pos = list(body).index(sect_pr) if sect_pr is not None else len(list(body))
            if bibliography_lines:
                hdr_p = ET.Element(f"{W_TAG}p")
                hdr_txt = ref_heading or ("参考文献" if has_cjk(" ".join(bibliography_lines)) else "References")
                _rewrite_docx_paragraph(hdr_p, hdr_txt)
                body.insert(insert_pos, hdr_p)
                insert_pos += 1

        for rline in bibliography_lines:
            rp = ET.Element(f"{W_TAG}p")
            clean_r = re.sub(r"\*\*([^*]+)\*\*", r"\1", rline)
            clean_r = re.sub(r"\*([^*]+)\*", r"\1", clean_r)
            _rewrite_docx_paragraph(rp, clean_r)
            body.insert(insert_pos, rp)
            insert_pos += 1

        parts["word/document.xml"] = ET.tostring(doc_root, encoding="utf-8", xml_declaration=True)

    # 2. Update footnotes / endnotes if edited
    for part_name in ("word/footnotes.xml", "word/endnotes.xml"):
        if part_name in parts and part_name in blocks_by_part:
            fn_root = ET.fromstring(parts[part_name])
            item_tag = "footnote" if "footnote" in part_name else "endnote"
            fn_lookup: Dict[str, ET.Element] = {}
            for fn in fn_root.findall(f"{W_TAG}{item_tag}"):
                fid = fn.attrib.get(f"{W_TAG}id", "")
                for p_i, p in enumerate(fn.findall(f"{W_TAG}p")):
                    fn_lookup[f"{item_tag}[id={fid}]/p[{p_i}]"] = p
            changed = False
            for b in blocks_by_part[part_name]:
                if b["block_id"] in updated_blocks and b.get("xml_path") in fn_lookup:
                    _rewrite_docx_paragraph(
                        fn_lookup[b["xml_path"]],
                        updated_blocks[b["block_id"]],
                        superscript_map.get(b["block_id"]),
                        span_edits=se_map.get(b["block_id"]),
                    )
                    changed = True
            if changed:
                parts[part_name] = ET.tostring(fn_root, encoding="utf-8", xml_declaration=True)

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, data in parts.items():
            zout.writestr(name, data)
    return out_path


def write_markdown_to_docx(md_text: str, out_path: Path, superscript_numeric: bool = True) -> Path:
    """Create a clean, editable OOXML .docx from Markdown text using pure Python stdlib."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc = ET.Element(f"{W_TAG}document")
    body = ET.SubElement(doc, f"{W_TAG}body")

    for line in md_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        p = ET.SubElement(body, f"{W_TAG}p")
        hm = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        if hm:
            lvl = len(hm.group(1))
            ppr = ET.SubElement(p, f"{W_TAG}pPr")
            ps = ET.SubElement(ppr, f"{W_TAG}pStyle")
            ps.set(f"{W_TAG}val", f"Heading{lvl}")
            r = _make_docx_run(hm.group(2).strip(), None, is_sup=False)
            rpr = ET.Element(f"{W_TAG}rPr")
            ET.SubElement(rpr, f"{W_TAG}b")
            r.insert(0, rpr)
            p.append(r)
        else:
            clean_txt = re.sub(r"\*\*([^*]+)\*\*", r"\1", stripped)
            clean_txt = re.sub(r"\*([^*]+)\*", r"\1", clean_txt)
            sup_spans = (
                [(m.start(), m.end()) for m in re.finditer(r"\[\d+(?:[-–]\d+)?(?:,\d+(?:[-–]\d+)?)*\]", clean_txt)]
                if (superscript_numeric and not re.match(r"^\[\d+\]\s+", clean_txt))
                else []
            )
            _rewrite_docx_paragraph(p, clean_txt, superscript_spans=sup_spans)

    ET.SubElement(body, f"{W_TAG}sectPr")
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    doc_bytes = ET.tostring(doc, encoding="utf-8", xml_declaration=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", doc_bytes)
    return out_path


# ---------------------------------------------------------------------------
# Visual Preview Renderer (DOCX / LaTeX -> PDF -> PNG)
# ---------------------------------------------------------------------------
def render_deliverable_previews(deliverable_path: Path, preview_dir: Path) -> Dict[str, Any]:
    """Render real PDF and PNG previews for editable .docx/.tex deliverables using installed tools."""
    tools = detect_runtime_tools()["cli"]
    preview_dir.mkdir(parents=True, exist_ok=True)
    ext = deliverable_path.suffix.lower()
    pdf_path: Optional[Path] = None
    pngs: List[str] = []
    notes: List[str] = []

    if ext == ".docx":
        soffice = tools.get("soffice")
        if not soffice:
            return {
                "preview_status": "skipped_missing_soffice",
                "pdf_preview": None,
                "png_previews": [],
                "notes": ["LibreOffice (soffice) not installed in current environment."],
            }
        try:
            proc = subprocess.run(
                [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(preview_dir), str(deliverable_path)],
                capture_output=True,
                text=True,
                timeout=120,
            )
            cand = preview_dir / (deliverable_path.stem + ".pdf")
            if proc.returncode == 0 and cand.exists():
                pdf_path = cand
            else:
                notes.append(f"soffice rc={proc.returncode}: {proc.stderr[:300]}")
        except Exception as exc:
            notes.append(f"soffice error: {exc}")
    elif ext == ".tex":
        compiler = tools.get("xelatex") or tools.get("pdflatex")
        if not compiler:
            return {
                "preview_status": "skipped_missing_latex_compiler",
                "pdf_preview": None,
                "png_previews": [],
                "notes": ["Neither xelatex nor pdflatex installed in current environment."],
            }
        try:
            proc = subprocess.run(
                [compiler, "-interaction=nonstopmode", f"-output-directory={preview_dir}", str(deliverable_path)],
                capture_output=True,
                text=True,
                timeout=120,
            )
            cand = preview_dir / (deliverable_path.stem + ".pdf")
            if cand.exists():
                pdf_path = cand
            else:
                notes.append(f"latex rc={proc.returncode}")
        except Exception as exc:
            notes.append(f"latex error: {exc}")
    else:
        return {
            "preview_status": "not_required_for_plain_text_or_markdown",
            "pdf_preview": None,
            "png_previews": [],
            "notes": ["Markdown/plain-text deliverables are directly inspectable; no Office/LaTeX binary preview needed."],
        }

    if pdf_path and pdf_path.exists():
        pdftoppm = tools.get("pdftoppm")
        if pdftoppm:
            try:
                prefix = preview_dir / f"{deliverable_path.stem}_page"
                subprocess.run([pdftoppm, "-png", "-r", "150", str(pdf_path), str(prefix)], capture_output=True, timeout=120)
                pngs = sorted(str(p) for p in preview_dir.glob(f"{deliverable_path.stem}_page*.png"))
            except Exception as exc:
                notes.append(f"pdftoppm error: {exc}")
        return {
            "preview_status": "rendered_pdf_and_png" if pngs else "rendered_pdf_only",
            "pdf_preview": str(pdf_path),
            "png_previews": pngs,
            "notes": notes,
        }

    return {
        "preview_status": "render_failed",
        "pdf_preview": None,
        "png_previews": [],
        "notes": notes,
    }
