#!/usr/bin/env python3
"""Multi-standard academic citation & bibliography formatter and style linter.

Supports:
- gbt7714_numeric (GB/T 7714—2015 顺序编码制)
- gbt7714_author_year (GB/T 7714—2015 著者-出版年制)
- apa7 (APA 7th Edition)
- ieee (IEEE Numeric)
- vancouver (Vancouver / NLM / ICMJE)
- nature (Nature Superscript Numeric)
- chicago_author_date (Chicago 17th Author-Date)
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from common import has_cjk, load_resource, validate_doi_syntax


def get_style_spec(style_name: str) -> Dict[str, Any]:
    rules = load_resource("style_rules.json").get("styles", {})
    key = normalize_style_name(style_name)
    if key not in rules:
        raise ValueError(f"Unsupported style '{style_name}'. Supported: {sorted(rules.keys())}")
    return rules[key]


def normalize_style_name(style_name: str) -> str:
    low = (style_name or "gbt7714_numeric").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "gbt": "gbt7714_numeric",
        "gbt7714": "gbt7714_numeric",
        "gb_t_7714": "gbt7714_numeric",
        "gb/t_7714": "gbt7714_numeric",
        "gbt7714_2015": "gbt7714_numeric",
        "gbt_numeric": "gbt7714_numeric",
        "gbt7714_sequential": "gbt7714_numeric",
        "sequential": "gbt7714_numeric",
        "gbt_author_year": "gbt7714_author_year",
        "gbt7714_ay": "gbt7714_author_year",
        "apa": "apa7",
        "apa_7": "apa7",
        "apa7th": "apa7",
        "apa_7th": "apa7",
        "ieee_numeric": "ieee",
        "nlm": "vancouver",
        "icmje": "vancouver",
        "chicago": "chicago_author_date",
        "chicago17": "chicago_author_date",
    }
    return aliases.get(low, low)


def _format_single_author(author: Dict[str, Any], fmt_mode: str) -> str:
    if author.get("is_corporate"):
        return author.get("raw", "").strip()
    if author.get("is_cjk"):
        return author.get("raw", "").strip()

    fam = (author.get("family") or author.get("raw") or "").strip()
    given = (author.get("given") or "").strip()
    inits = (author.get("initials") or "").strip()
    if not inits and given:
        inits = "".join(t[0].upper() for t in re.split(r"[\s\-]+", given.replace(".", " ")) if t)

    if fmt_mode == "SURNAME_UPPER_INITIALS":
        # GB/T 7714-2015: VASWANI A, CHANG M W
        spaced_inits = " ".join(list(inits)) if inits else ""
        return f"{fam.upper()} {spaced_inits}".strip() if spaced_inits else fam.upper()
    if fmt_mode == "SURNAME_COMMA_INITIALS_DOT":
        # APA 7 / Nature: Vaswani, A. B.
        if inits:
            dotted = " ".join(f"{ch}." for ch in inits)
            return f"{fam}, {dotted}"
        return fam
    if fmt_mode == "INITIALS_DOT_SURNAME":
        # IEEE: A. B. Vaswani
        if inits:
            dotted = " ".join(f"{ch}." for ch in inits)
            return f"{dotted} {fam}"
        return fam
    if fmt_mode == "SURNAME_INITIALS_NO_DOT":
        # Vancouver: Vaswani A
        return f"{fam} {inits}".strip() if inits else fam
    if fmt_mode == "SURNAME_COMMA_GIVEN":
        # Chicago: Vaswani, Ashish
        return f"{fam}, {given}" if given else fam
    return author.get("raw", fam)


def _format_author_block(rec: Dict[str, Any], bib_spec: Dict[str, Any]) -> str:
    authors = rec.get("authors") or []
    if not authors:
        return ""
    is_zh = rec.get("language") == "zh" or any(a.get("is_cjk") for a in authors[:3])
    max_a = int(bib_spec.get("max_authors", 3))
    sep = bib_spec.get("author_separator", ", ")
    last_pref = bib_spec.get("last_author_prefix", "")
    latin_fmt = bib_spec.get("latin_author_format", "SURNAME_UPPER_INITIALS")
    et_al = bib_spec.get("et_al_cjk", "等") if is_zh else bib_spec.get("et_al_latin", "et al.")

    # APA 7 special rule: > 20 authors -> first 19, ..., & last
    ellipsis_after = bib_spec.get("ellipsis_after")
    if ellipsis_after and len(authors) > max_a:
        head = [_format_single_author(a, latin_fmt) for a in authors[: int(ellipsis_after)]]
        tail = _format_single_author(authors[-1], latin_fmt)
        return sep.join(head) + f", ... {tail}"

    if len(authors) > max_a:
        shown = [_format_single_author(a, latin_fmt) for a in authors[:max_a]]
        return sep.join(shown) + f", {et_al}"

    shown = [_format_single_author(a, latin_fmt) for a in authors]
    if len(shown) == 1:
        return shown[0]
    if last_pref and not is_zh:
        if len(shown) == 2:
            if last_pref.strip() == "&":
                return f"{shown[0]}, {last_pref}{shown[1]}"
            return f"{shown[0]} {last_pref}{shown[1]}"
        return sep.join(shown[:-1]) + f"{sep}{last_pref}{shown[-1]}"
    return sep.join(shown)


def compress_numeric_runs(nums: List[int], style_spec: Dict[str, Any]) -> str:
    """Format a list of integer citation numbers according to style rules (e.g. [1-3,5] or [1]–[3], [5])."""
    unique_sorted = sorted({int(n) for n in nums})
    if not unique_sorted:
        return ""
    it = style_spec.get("in_text", {})
    op = it.get("open", "[")
    cl = it.get("close", "]")
    sep = it.get("separator", ",")
    dash = it.get("range_dash", "-")
    min_run = int(it.get("compress_min_run", 3))
    indiv = bool(it.get("individual_brackets_per_item", False))

    # Group consecutive integers
    runs: List[Tuple[int, int]] = []
    start = prev = unique_sorted[0]
    for x in unique_sorted[1:]:
        if x == prev + 1:
            prev = x
        else:
            runs.append((start, prev))
            start = prev = x
    runs.append((start, prev))

    tokens: List[str] = []
    for a, b in runs:
        length = b - a + 1
        if length >= min_run:
            if indiv:
                tokens.append(f"{op}{a}{cl}{dash}{op}{b}{cl}")
            else:
                tokens.append(f"{a}{dash}{b}")
        else:
            for k in range(a, b + 1):
                tokens.append(f"{op}{k}{cl}" if indiv else str(k))

    if indiv:
        return sep.join(tokens)
    return f"{op}{sep.join(tokens)}{cl}"


def compute_author_year_labels(
    ordered_records: List[Dict[str, Any]],
    style_name: str,
) -> Dict[str, Dict[str, str]]:
    """Compute disambiguated (2023a / 2023b) author-year labels for both parenthetical & narrative forms."""
    style_spec = get_style_spec(style_name)
    it = style_spec.get("in_text", {})
    max_inline = int(it.get("max_authors_inline", 2))

    def base_author_part(rec: Dict[str, Any], narrative: bool = False) -> str:
        authors = rec.get("authors") or []
        if not authors:
            return (rec.get("title") or rec.get("ref_uid") or "Anon")[:24]
        is_zh = rec.get("language") == "zh" or any(a.get("is_cjk") for a in authors[:2])
        surnames = [a["raw"] if (a.get("is_cjk") or a.get("is_corporate")) else a.get("family", a["raw"]) for a in authors]
        if len(surnames) == 1:
            return surnames[0]
        if len(surnames) == 2 and max_inline >= 2:
            if is_zh:
                conj = it.get("two_author_cjk", "和")
                return f"{surnames[0]}{conj}{surnames[1]}"
            conj = it.get("two_author_narrative", " and ") if narrative else it.get("two_author_paren", it.get("two_author_latin", " and "))
            if not conj.startswith(" "):
                conj = f" {conj} "
            return f"{surnames[0]}{conj}{surnames[1]}"
        if len(surnames) == 3 and max_inline >= 3:
            if is_zh:
                return f"{surnames[0]}、{surnames[1]}和{surnames[2]}"
            return f"{surnames[0]}, {surnames[1]}, and {surnames[2]}"
        et = it.get("et_al_cjk", "等") if is_zh else it.get("et_al_latin", "et al.")
        return f"{surnames[0]} {et}"

    # Group by (paren_author_key, year) to assign a/b/c suffixes
    buckets: Dict[Tuple[str, str], List[str]] = {}
    for rec in ordered_records:
        ruid = rec["ref_uid"]
        akey = base_author_part(rec, narrative=False).lower()
        yr = str(rec.get("year") or "n.d.")
        buckets.setdefault((akey, yr), []).append(ruid)

    suffix_map: Dict[str, str] = {}
    for (_, _), uids in buckets.items():
        if len(uids) > 1 and it.get("disambiguate_suffix", True):
            for idx, uid in enumerate(uids):
                suffix_map[uid] = chr(ord("a") + idx)
        else:
            for uid in uids:
                suffix_map[uid] = ""

    sep = it.get("author_year_sep", ", ")
    labels: Dict[str, Dict[str, str]] = {}
    for rec in ordered_records:
        ruid = rec["ref_uid"]
        yr = f"{rec.get('year') or 'n.d.'}{suffix_map.get(ruid, '')}"
        p_auth = base_author_part(rec, narrative=False)
        n_auth = base_author_part(rec, narrative=True)
        labels[ruid] = {
            "year_label": yr,
            "paren_inner": f"{p_auth}{sep}{yr}",
            "paren": f"{it.get('open', '(')}{p_auth}{sep}{yr}{it.get('close', ')')}",
            "narrative": f"{n_auth} ({yr})",
            "year_suffix": suffix_map.get(ruid, ""),
        }
    return labels


def format_in_text_citation(
    ref_uids: List[str],
    style_name: str,
    number_map: Dict[str, int],
    ay_labels: Dict[str, Dict[str, str]],
    mode: str = "parenthetical",
    superscript_markdown: bool = False,
) -> str:
    """Format an in-text citation group in the target style."""
    style_spec = get_style_spec(style_name)
    # Deduplicate preserving order
    uniq_uids: List[str] = []
    for u in ref_uids:
        if u not in uniq_uids:
            uniq_uids.append(u)

    if style_spec["mode"] == "numeric":
        nums = [number_map[u] for u in uniq_uids if u in number_map]
        marker = compress_numeric_runs(nums, style_spec)
        if superscript_markdown and style_spec.get("in_text", {}).get("superscript_preferred") and not marker.startswith("^"):
            return f"^{marker}^"
        return marker

    # Author-year mode
    it = style_spec.get("in_text", {})
    gsep = it.get("group_separator", "; ")
    op = it.get("open", "(")
    cl = it.get("close", ")")
    if mode == "narrative" and len(uniq_uids) == 1 and uniq_uids[0] in ay_labels:
        return ay_labels[uniq_uids[0]]["narrative"]
    inners = [ay_labels[u]["paren_inner"] for u in uniq_uids if u in ay_labels]
    return f"{op}{gsep.join(inners)}{cl}"


def check_missing_fields(rec: Dict[str, Any], style_name: str) -> Tuple[List[str], List[str]]:
    """Return (missing_required_fields, missing_recommended_fields) for a record under style_name."""
    spec = get_style_spec(style_name)["bibliography"]
    dtype = rec.get("doc_type", "misc")
    req = spec.get("required_fields", {}).get(dtype, ["authors", "title", "year"])
    rec_opt = spec.get("recommended_fields", {}).get(dtype, [])
    miss_req = [f for f in req if not rec.get(f)]
    miss_rec = [f for f in rec_opt if not rec.get(f)]
    return miss_req, miss_rec


def _clean_trailing_period(s: str) -> str:
    s = s.strip()
    if not s:
        return ""
    if s.endswith("."):
        return s
    return s + "."


def format_bibliography_entry(
    rec: Dict[str, Any],
    style_name: str,
    number: Optional[int] = None,
    year_label: Optional[str] = None,
) -> Dict[str, Any]:
    """Render one canonical reference into the target style + return missing-field & lint diagnostics."""
    norm_style = normalize_style_name(style_name)
    spec = get_style_spec(norm_style)
    bspec = spec["bibliography"]
    authors_str = _format_author_block(rec, bspec)
    title = (rec.get("title") or "").strip().rstrip(".")
    venue = (rec.get("venue") or "").strip().rstrip(".")
    yr = year_label or (str(rec["year"]) if rec.get("year") else "")
    vol = (rec.get("volume") or "").strip()
    iss = (rec.get("issue") or "").strip()
    pages = (rec.get("pages") or "").strip()
    pub = (rec.get("publisher") or "").strip()
    addr = (rec.get("address") or "").strip()
    doi = (rec.get("doi") or "").strip()
    doi_ok, _ = validate_doi_syntax(doi)
    url = (rec.get("url") or "").strip()
    arxiv_id = (rec.get("arxiv_id") or "").strip()
    dtype = rec.get("doc_type", "misc")
    gbt_code = rec.get("gbt_type_code") or "Z"
    if dtype == "article" and not pages and (doi_ok or url) and not vol:
        gbt_code = "J/OL"

    prefix = ""
    if spec["mode"] == "numeric" and number is not None:
        prefix = f"{bspec.get('number_prefix', '[')}{number}{bspec.get('number_suffix', '] ')}"

    formatted = ""

    # --- 1. GB/T 7714-2015 Numeric ---
    if norm_style == "gbt7714_numeric":
        parts: List[str] = []
        if authors_str:
            parts.append(_clean_trailing_period(authors_str))
        type_tag = f"[{gbt_code}]"
        if dtype in ("inproceedings", "proceedings"):
            editor_str = (rec.get("editor") or "").strip().rstrip(".")
            head = f"{title}{type_tag}"
            if venue and editor_str:
                head += f"//{editor_str}. {venue}."
            elif venue:
                head += f"//{venue}."
            else:
                head += "."
            parts.append(head)
            pub_chunk = ""
            if addr and pub:
                pub_chunk = f"{addr}: {pub}"
            elif pub:
                pub_chunk = pub
            yr_pg = ""
            if yr and pages:
                yr_pg = f"{yr}: {pages}"
            elif yr:
                yr_pg = yr
            elif pages:
                yr_pg = pages
            tail = ", ".join(x for x in (pub_chunk, yr_pg) if x)
            if tail:
                parts.append(tail + ".")
        elif dtype == "patent":
            pat_no = (rec.get("isbn_issn") or rec.get("volume") or "").strip()
            parts.append(f"{title}: {pat_no}{type_tag}." if pat_no else f"{title}{type_tag}.")
            if yr:
                parts.append(f"{yr}.")
        elif dtype == "standard":
            std_no = (rec.get("isbn_issn") or rec.get("volume") or "").strip()
            parts.append(f"{title}: {std_no}{type_tag}." if std_no else f"{title}{type_tag}.")
            loc = f"{addr}: {pub}" if (addr and pub) else (pub or addr or venue)
            tail = ", ".join(x for x in (loc, yr) if x)
            if tail:
                parts.append(tail + ".")
        elif dtype in ("book", "thesis", "report"):
            parts.append(f"{title}{type_tag}.")
            loc = f"{addr}: {pub}" if (addr and pub) else (pub or addr or venue)
            tail = ", ".join(x for x in (loc, yr) if x)
            if pages:
                tail = f"{tail}: {pages}" if tail else pages
            if tail:
                parts.append(tail + ".")
        elif dtype in ("preprint", "online"):
            parts.append(f"{title}{type_tag}.")
            venue_lbl = venue or (f"arXiv:{arxiv_id}" if arxiv_id else "")
            acc = (rec.get("access_date") or "").strip()
            meta = ", ".join(x for x in (venue_lbl, f"({yr})" if (yr and acc) else yr) if x)
            if acc:
                meta = f"{meta}[{acc}]" if meta else f"[{acc}]"
            if meta:
                parts.append(meta + ".")
            if url and not doi_ok:
                parts.append(url + ".")
        else:
            # Journal article [J]
            parts.append(f"{title}{type_tag}.")
            loc_parts: List[str] = []
            if venue:
                loc_parts.append(venue)
            if yr:
                loc_parts.append(yr)
            vol_iss = ""
            if vol and iss:
                vol_iss = f"{vol}({iss})"
            elif vol:
                vol_iss = vol
            elif iss:
                vol_iss = f"({iss})"
            if vol_iss:
                loc_parts.append(vol_iss)
            loc_str = ", ".join(loc_parts)
            if pages:
                loc_str = f"{loc_str}: {pages}" if loc_str else pages
            if loc_str:
                parts.append(loc_str + ".")
        if doi and bspec.get("include_doi", True):
            parts.append(f"DOI: {doi}.")
        formatted = prefix + " ".join(parts)

    # --- 2. GB/T 7714-2015 Author-Year ---
    elif norm_style == "gbt7714_author_year":
        parts = []
        if authors_str and yr:
            parts.append(f"{authors_str.rstrip('.')}, {yr}.")
        elif authors_str:
            parts.append(_clean_trailing_period(authors_str))
        elif yr:
            parts.append(f"{yr}.")
        parts.append(f"{title}[{gbt_code}].")
        loc_parts = [x for x in (venue, f"{vol}({iss})" if (vol and iss) else vol) if x]
        loc_str = ", ".join(loc_parts)
        if pages:
            loc_str = f"{loc_str}: {pages}" if loc_str else pages
        if loc_str:
            parts.append(loc_str + ".")
        if doi:
            parts.append(f"DOI: {doi}.")
        formatted = " ".join(parts)

    # --- 3. APA 7th Edition ---
    elif norm_style == "apa7":
        parts = []
        if authors_str:
            parts.append(_clean_trailing_period(authors_str))
        parts.append(f"({yr or 'n.d.'}).")
        if dtype == "book":
            parts.append(f"*{title}*.")
            if pub:
                parts.append(f"{pub}.")
        else:
            parts.append(f"{title}.")
            venue_bits: List[str] = []
            if venue:
                venue_bits.append(f"*{venue}*")
            if vol and iss:
                venue_bits.append(f"*{vol}*({iss})")
            elif vol:
                venue_bits.append(f"*{vol}*")
            if pages:
                venue_bits.append(pages.replace("-", "–"))
            if venue_bits:
                parts.append(", ".join(venue_bits) + ".")
            elif pub:
                parts.append(f"{pub}.")
        if doi:
            parts.append(f"https://doi.org/{doi}")
        elif url:
            parts.append(url)
        formatted = " ".join(parts)

    # --- 4. IEEE Numeric ---
    elif norm_style == "ieee":
        parts = []
        if authors_str:
            parts.append(f"{authors_str},")
        if dtype == "book":
            parts.append(f"*{title}*.")
            loc = f"{addr}: {pub}" if (addr and pub) else (pub or addr)
            if loc and yr:
                parts.append(f"{loc}, {yr}.")
            elif yr:
                parts.append(f"{yr}.")
        else:
            parts.append(f'"{title},"')
            tail: List[str] = []
            if venue:
                if dtype in ("inproceedings", "proceedings"):
                    tail.append(f"in *Proc. {venue}*")
                else:
                    tail.append(f"*{venue}*")
            if vol:
                tail.append(f"vol. {vol}")
            if iss:
                tail.append(f"no. {iss}")
            if pages:
                tail.append(f"pp. {pages.replace('-', '–')}")
            if yr:
                tail.append(yr)
            if tail:
                parts.append(", ".join(tail) + ".")
        if doi:
            parts.append(f"doi: {doi}.")
        formatted = prefix + " ".join(parts)

    # --- 5. Vancouver / NLM ---
    elif norm_style == "vancouver":
        parts = []
        if authors_str:
            parts.append(_clean_trailing_period(authors_str))
        parts.append(f"{title}.")
        if venue:
            parts.append(f"{venue}.")
        yvp = yr
        if vol:
            yvp += f";{vol}"
            if iss:
                yvp += f"({iss})"
        if pages:
            yvp += f":{pages}"
        if yvp:
            parts.append(yvp + ".")
        if doi:
            parts.append(f"doi:{doi}")
        formatted = prefix + " ".join(parts)

    # --- 6. Nature ---
    elif norm_style == "nature":
        parts = []
        if authors_str:
            parts.append(_clean_trailing_period(authors_str))
        parts.append(f"{title}.")
        vp = ""
        if venue:
            vp = f"*{venue}*"
        if vol:
            vp += f" **{vol}**"
        if pages:
            vp += f", {pages.replace('-', '–')}"
        if yr:
            vp += f" ({yr})"
        if vp:
            parts.append(vp.strip() + ".")
        if doi:
            parts.append(f"https://doi.org/{doi}")
        formatted = prefix + " ".join(parts)

    # --- 7. Chicago Author-Date ---
    else:
        parts = []
        if authors_str:
            parts.append(_clean_trailing_period(authors_str))
        parts.append(f"{yr or 'n.d.'}.")
        parts.append(f'"{title}."')
        vp = f"*{venue}*" if venue else ""
        if vol and iss:
            vp += f" {vol} ({iss})"
        elif vol:
            vp += f" {vol}"
        if pages:
            vp += f": {pages}"
        if vp:
            parts.append(vp.strip() + ".")
        if doi:
            parts.append(f"https://doi.org/{doi}.")
        formatted = " ".join(parts)

    # Collapse accidental double spaces / double periods
    formatted = re.sub(r"\s{2,}", " ", formatted).replace("..", ".").strip()

    miss_req, miss_rec = check_missing_fields(rec, norm_style)
    lint_issues = lint_formatted_entry(formatted, rec, norm_style)
    return {
        "ref_uid": rec["ref_uid"],
        "number": number,
        "year_label": yr,
        "style": norm_style,
        "formatted": formatted,
        "missing_required_fields": miss_req,
        "missing_recommended_fields": miss_rec,
        "lint_issues": lint_issues,
    }


def lint_formatted_entry(formatted: str, rec: Dict[str, Any], style_name: str) -> List[str]:
    """Run deterministic style compliance checks on a rendered bibliography string."""
    issues: List[str] = []
    if "()" in formatted or ": ." in formatted or ", ," in formatted or "pp. ." in formatted:
        issues.append("broken_empty_punctuation_artifact")
    if ".." in formatted.replace("...", ""):
        issues.append("double_period_artifact")
    if style_name in ("gbt7714_numeric", "gbt7714_author_year"):
        if not re.search(r"\[(J/OL|M/OL|C/OL|D/OL|R/OL|EB/OL|J|M|C|D|R|S|P|N|DS|CP|Z)\]", formatted):
            issues.append("gbt7714_missing_document_type_indicator")
        is_zh = rec.get("language") == "zh" or any(a.get("is_cjk") for a in (rec.get("authors") or [])[:3])
        if is_zh and "et al." in formatted:
            issues.append("gbt7714_mixed_language_et_al_on_cjk_entry")
        if not is_zh and ", 等" in formatted:
            issues.append("gbt7714_mixed_language_deng_on_latin_entry")
    if style_name == "apa7":
        if rec.get("doi") and "https://doi.org/" not in formatted:
            issues.append("apa7_doi_must_use_https_url")
    if style_name == "ieee":
        if rec.get("doc_type") != "book" and '"' not in formatted:
            issues.append("ieee_article_title_must_be_quoted")
    return issues


def sort_bibliography_records(
    records: List[Dict[str, Any]],
    style_name: str,
    appearance_order: List[str],
) -> List[Dict[str, Any]]:
    """Sort cited canonical records according to target style (order-of-appearance vs alphabetical)."""
    spec = get_style_spec(style_name)
    by_uid = {r["ref_uid"]: r for r in records}
    order_mode = spec.get("order_by", "appearance")
    if order_mode == "appearance":
        ordered = [by_uid[u] for u in appearance_order if u in by_uid]
        seen = set(appearance_order)
        for r in records:
            if r["ref_uid"] not in seen:
                ordered.append(r)
        return ordered

    def sort_key(r: Dict[str, Any]) -> Tuple[int, str, int, str]:
        authors = r.get("authors") or []
        is_zh = 0 if (order_mode == "author_year_cjk_first" and r.get("language") == "zh") else 1
        if authors:
            a0 = authors[0]
            akey = (a0.get("pinyin_candidates") or [a0.get("family_norm") or a0.get("raw", "")])[0].lower()
        else:
            akey = (r.get("title") or "").lower()
        return (is_zh, akey, int(r.get("year") or 9999), (r.get("title") or "").lower())

    return sorted(records, key=sort_key)
