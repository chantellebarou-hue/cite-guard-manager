#!/usr/bin/env python3
"""Shared utilities for cite-guard-manager (Python 3.9+ stdlib only)."""

from __future__ import annotations

import difflib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPTS_DIR.parent
RESOURCES_DIR = SKILL_ROOT / "resources"
SCHEMAS_DIR = SKILL_ROOT / "schemas"

_RESOURCE_CACHE: Dict[str, Any] = {}


def load_resource(filename: str) -> Dict[str, Any]:
    """Load and cache a JSON resource file from resources/."""
    if filename not in _RESOURCE_CACHE:
        path = RESOURCES_DIR / filename
        with path.open("r", encoding="utf-8") as fh:
            _RESOURCE_CACHE[filename] = json.load(fh)
    return _RESOURCE_CACHE[filename]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_text_safely(path: Path) -> Tuple[Optional[str], Optional[str]]:
    """Read text trying utf-8-sig, utf-8, gb18030, latin-1; return (text, encoding_used_or_err)."""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16", "latin-1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return None, "decode_failed"


_LATEX_ACCENTS = [
    (r"\\['`^\"~=.uvHtcdb]\{([A-Za-z])\}", r"\1"),
    (r"\\['`^\"~]([A-Za-z])", r"\1"),
    (r"\\textendash\b", "-"),
    (r"\\textemdash\b", "-"),
    (r"\\&", "&"),
    (r"\\%", "%"),
    (r"\\_", "_"),
    (r"\\#", "#"),
    (r"\\~", "~"),
    (r"\\textit\{([^}]*)\}", r"\1"),
    (r"\\textbf\{([^}]*)\}", r"\1"),
    (r"\\emph\{([^}]*)\}", r"\1"),
    (r"\\textrm\{([^}]*)\}", r"\1"),
    (r"\\mathrm\{([^}]*)\}", r"\1"),
    (r"\\url\{([^}]*)\}", r"\1"),
    (r"\\href\{[^}]*\}\{([^}]*)\}", r"\1"),
    (r"\\o\b", "o"),
    (r"\\O\b", "O"),
    (r"\\aa\b", "a"),
    (r"\\AA\b", "A"),
    (r"\\ae\b", "ae"),
    (r"\\AE\b", "AE"),
    (r"\\oe\b", "oe"),
    (r"\\OE\b", "OE"),
    (r"\\ss\b", "ss"),
    (r"\\l\b", "l"),
    (r"\\L\b", "L"),
]

_GREEK_MAP = {
    "α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "ε": "epsilon",
    "ζ": "zeta", "η": "eta", "θ": "theta", "ι": "iota", "κ": "kappa",
    "λ": "lambda", "μ": "mu", "ν": "nu", "ξ": "xi", "π": "pi",
    "ρ": "rho", "σ": "sigma", "τ": "tau", "φ": "phi", "χ": "chi",
    "ψ": "psi", "ω": "omega", "Δ": "delta", "Γ": "gamma", "Ω": "omega",
    "Σ": "sigma", "Π": "pi", "Φ": "phi", "Ψ": "psi", "Λ": "lambda",
}


def strip_latex(text: str) -> str:
    """Decode common LaTeX commands and strip protective braces while preserving content."""
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    for pat, repl in _LATEX_ACCENTS:
        s = re.sub(pat, repl, s)
    s = s.replace("---", "—").replace("--", "-")
    # Strip non-escaped curly braces iteratively
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff\u3400-\u4dbf]", text or ""))


def cjk_ratio(text: str) -> float:
    if not text:
        return 0.0
    letters = [ch for ch in text if not ch.isspace() and unicodedata.category(ch)[0] in ("L", "N")]
    if not letters:
        return 0.0
    cjk = sum(1 for ch in letters if "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf")
    return cjk / len(letters)


def detect_language(text: str) -> str:
    r = cjk_ratio(text)
    if r >= 0.30:
        return "zh"
    if r > 0.0:
        return "mixed"
    return "en"


def strip_diacritics(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def normalize_title(title: str) -> str:
    """Normalize a bibliographic title for fuzzy comparison."""
    s = strip_latex(title or "")
    s = strip_diacritics(s).lower()
    for g, name in _GREEK_MAP.items():
        s = s.replace(g.lower(), f" {name} ")
    s = s.replace("–", "-").replace("—", "-").replace("‐", "-").replace("-", " ")
    # Keep alphanumeric and CJK chars only
    s = re.sub(r"[^\w\u4e00-\u9fff]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def strip_subtitle(title: str) -> str:
    """Return main title before colon/em-dash subtitle separator if substantive."""
    parts = re.split(r"[:：—–]\s+", strip_latex(title or ""), maxsplit=1)
    if len(parts) == 2 and len(parts[0].strip()) >= 12:
        return parts[0].strip()
    return title or ""


def canonicalize_doi(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    s = strip_latex(str(raw)).strip()
    s = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", s, flags=re.I)
    s = re.sub(r"^doi\s*[:\s]+", "", s, flags=re.I)
    s = s.strip().rstrip(".,;)]}")
    if not s:
        return None
    m = re.search(r"(10\.\d{4,9}/[^\s\"'<>]+)", s)
    if m:
        return m.group(1).rstrip(".,;)]}").lower()
    return s.lower()


_DOI_STRICT_RE = re.compile(r"^10\.\d{4,9}/[-._;()/:A-Za-z0-9\[\]<>+]+$")
_DOI_PLACEHOLDER_PATTERNS = (
    re.compile(r"^10\.(?:0000|1234|9999|xxxx)/", re.I),
    re.compile(r"(?:fake|dummy|placeholder|example|todo|tbd|hallucinat)", re.I),
)


def validate_doi_syntax(doi: Optional[str]) -> Tuple[bool, Optional[str]]:
    """Return (is_valid, error_code_or_none)."""
    if not doi:
        return False, "missing_doi"
    canon = canonicalize_doi(doi)
    if not canon:
        return False, "empty_doi"
    if any(ch.isspace() for ch in canon):
        return False, "doi_contains_whitespace"
    if not _DOI_STRICT_RE.match(canon):
        return False, "doi_syntax_invalid"
    for pat in _DOI_PLACEHOLDER_PATTERNS:
        if pat.search(canon):
            return False, "doi_suspected_placeholder_or_fabricated"
    return True, None


def canonicalize_arxiv(raw: Optional[str]) -> Optional[str]:
    """Return version-stripped canonical arXiv ID (e.g. '2305.12345') or None."""
    if not raw:
        return None
    s = str(raw).strip()
    m = re.search(r"(?:arxiv\s*[:\s/]*|10\.48550/arxiv\.)(\d{4}\.\d{4,5})(?:v\d+)?", s, re.I)
    if m:
        return m.group(1).lower()
    m2 = re.search(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b", s)
    if m2 and ("arxiv" in s.lower() or "corr" in s.lower() or re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", s, re.I)):
        return m2.group(1).lower()
    m3 = re.search(r"arxiv\s*[:\s/]*([a-z\-]+/\d{7})(?:v\d+)?", s, re.I)
    if m3:
        return m3.group(1).lower()
    return None


def canonicalize_pmid(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    m = re.search(r"\b(\d{5,9})\b", str(raw))
    return m.group(1) if m else None


def canonicalize_pmcid(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    m = re.search(r"\b(PMC\d{5,9})\b", str(raw), re.I)
    return m.group(1).upper() if m else None


def extract_year(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw if 1500 <= raw <= 2100 else None
    s = str(raw)
    m = re.search(r"\b(1[6-9]\d{2}|20[0-3]\d)\b", s)
    return int(m.group(1)) if m else None


def normalize_pages(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    s = strip_latex(str(raw)).strip()
    s = re.sub(r"^(?:pp?\.?|pages?)\s*", "", s, flags=re.I)
    s = s.replace("—", "-").replace("–", "-").replace("−", "-").replace("--", "-")
    s = re.sub(r"\s*-\s*", "-", s)
    return s.strip(" .;,") or None


def validate_page_range(pages: Optional[str]) -> Tuple[bool, Optional[str]]:
    if not pages:
        return True, None
    m = re.fullmatch(r"(\d+)-(\d+)", pages.strip())
    if not m:
        # e-locators like e12345 or S12-S24 are valid
        return True, None
    start_s, end_s = m.group(1), m.group(2)
    start_i, end_i = int(start_s), int(end_s)
    if end_i < start_i:
        # Allow abbreviated end page like 112-20 -> 112-120
        if len(end_s) < len(start_s):
            expanded = int(start_s[: len(start_s) - len(end_s)] + end_s)
            if expanded >= start_i:
                return True, None
        return False, f"inverted_page_range:{pages}"
    return True, None


_SURNAME_PARTICLES = {
    "van", "von", "de", "del", "della", "der", "den", "la", "le", "da", "di", "du", "des", "st", "st.", "al", "el",
}
_CORPORATE_MARKERS = (
    "organization", "organisation", "committee", "institute", "association", "consortium",
    "commission", "ministry", "university", "council", "society", "group", "team", "standard",
    "国家", "委员会", "研究院", "研究所", "标准", "协会", "学会", "中心", "项目组", "课题组",
)
_ET_AL_TOKENS = {"et al", "et al.", "others", "等", "等人"}


def _get_surname_pinyin_map() -> Dict[str, List[str]]:
    return load_resource("doc_type_map.json").get("chinese_surname_pinyin", {})


def parse_author_name(raw: str) -> Optional[Dict[str, Any]]:
    """Parse a single author string into structured family/given/initials/pinyin metadata."""
    s = strip_latex(raw or "").strip(" ,;.")
    if not s or s.lower() in _ET_AL_TOKENS:
        return None
    low = s.lower()
    is_corp = (
        (raw.strip().startswith("{") and raw.strip().endswith("}"))
        or any(tok in low for tok in _CORPORATE_MARKERS)
    )
    if is_corp:
        return {
            "raw": s,
            "family": s,
            "given": "",
            "initials": "",
            "is_cjk": has_cjk(s),
            "is_corporate": True,
            "family_norm": re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", strip_diacritics(low)),
            "pinyin_candidates": [],
        }

    if has_cjk(s) and not re.search(r"[A-Za-z]{2,}", s):
        clean_cjk = re.sub(r"\s+", "", s)
        py_map = _get_surname_pinyin_map()
        family = clean_cjk[:2] if len(clean_cjk) >= 3 and clean_cjk[:2] in py_map else clean_cjk[:1]
        given = clean_cjk[len(family):]
        pinyins = list(py_map.get(family, []))
        return {
            "raw": clean_cjk,
            "family": family,
            "given": given,
            "initials": given,
            "is_cjk": True,
            "is_corporate": False,
            "family_norm": family,
            "pinyin_candidates": pinyins,
        }

    # Western name parsing
    family = ""
    given = ""
    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        family = parts[0]
        given = parts[1] if len(parts) > 1 else ""
    else:
        tokens = s.split()
        if len(tokens) == 1:
            family = tokens[0]
            given = ""
        elif (
            len(tokens) >= 2
            and re.fullmatch(r"[A-Z]{1,4}\.?", tokens[-1].replace(".", ""))
            and (tokens[0].isupper() or len(tokens) == 2)
            and not re.fullmatch(r"[A-Z]\.?", tokens[0])
        ):
            # Style like "VASWANI A" or "Zhang S." or "Li Ming" -> check if last token is initials
            if re.fullmatch(r"(?:[A-Z]\.?){1,3}", tokens[-1]) and (tokens[0].isupper() or "." in tokens[-1] or len(tokens[-1]) <= 2 and tokens[-1].isupper()):
                family = " ".join(tokens[:-1])
                given = tokens[-1]
            else:
                family = tokens[-1]
                given = " ".join(tokens[:-1])
        else:
            # Standard "First Middle [particle] Last"
            idx = len(tokens) - 1
            while idx > 1 and tokens[idx - 1].lower() in _SURNAME_PARTICLES:
                idx -= 1
            family = " ".join(tokens[idx:])
            given = " ".join(tokens[:idx])

    # Normalize ALL-CAPS western surname cleanly for display while keeping family_norm lowercase
    if family.isupper() and len(family) > 1:
        family_display = " ".join(
            w.lower() if w.lower() in _SURNAME_PARTICLES else w.capitalize()
            for w in family.split()
        )
    else:
        family_display = family

    # Compute initials
    initials_chars: List[str] = []
    if given:
        for tok in re.split(r"[\s\-]+", given.replace(".", " ").strip()):
            if not tok:
                continue
            if tok.isupper() and len(tok) <= 3 and len(given.split()) == 1:
                initials_chars.extend(list(tok))
            else:
                initials_chars.append(tok[0].upper())
    initials = "".join(initials_chars)
    family_norm = re.sub(r"[^a-z0-9]+", "", strip_diacritics(family_display).lower())

    return {
        "raw": s,
        "family": family_display,
        "given": given,
        "initials": initials,
        "is_cjk": False,
        "is_corporate": False,
        "family_norm": family_norm,
        "pinyin_candidates": [family_norm] if family_norm else [],
    }


def split_author_list(raw: Any) -> List[Dict[str, Any]]:
    """Split a BibTeX/RIS/CNKI/plain-text author field into structured author dicts."""
    if not raw:
        return []
    if isinstance(raw, list):
        out: List[Dict[str, Any]] = []
        for item in raw:
            if isinstance(item, dict) and "family" in item and "family_norm" in item:
                out.append(item)
            elif isinstance(item, dict) and ("family" in item or "literal" in item):
                if item.get("literal"):
                    p = parse_author_name("{" + str(item["literal"]) + "}")
                else:
                    fam = str(item.get("family", "")).strip()
                    giv = str(item.get("given", "")).strip()
                    p = parse_author_name(f"{fam}, {giv}" if giv else fam)
                if p:
                    out.append(p)
            else:
                out.extend(split_author_list(str(item)))
        return out

    s = str(raw).strip()
    if not s:
        return []

    # First check explicit BibTeX " and " or semicolons / Chinese enumeration comma
    if re.search(r"\s+and\s+", s) and not has_cjk(s):
        chunks = re.split(r"\s+and\s+", s)
    elif ";" in s or "；" in s:
        chunks = re.split(r"[;；]+", s)
    elif "、" in s:
        chunks = re.split(r"、+", s)
    elif has_cjk(s) and ("," in s or "，" in s):
        chunks = re.split(r"[,，]+", s)
    elif " & " in s:
        # APA style "Smith, J., & Doe, A."
        temp = s.replace(", & ", " ; ").replace(" & ", " ; ")
        if ";" in temp:
            chunks = []
            for seg in temp.split(";"):
                seg = seg.strip()
                if not seg:
                    continue
                # Split multiple "Last, F., Last2, F."
                sub = re.split(r"(?<=\.)\s*,\s*", seg)
                chunks.extend(sub)
        else:
            chunks = [s]
    elif s.count(",") >= 1:
        parts = [p.strip() for p in s.split(",") if p.strip()]
        # Distinguish "Smith, John" (1 author) from "VASWANI A, SHAZEER N, PARMAR N" (3 authors)
        if len(parts) == 2 and " " not in parts[0] and not re.fullmatch(r"[A-Z]{1,3}\.?", parts[1]):
            chunks = [s]
        elif all(len(p.split()) >= 2 for p in parts):
            chunks = parts
        elif len(parts) >= 4 and len(parts) % 2 == 0 and all(" " not in parts[i] for i in range(0, len(parts), 2)):
            chunks = [f"{parts[i]}, {parts[i+1]}" for i in range(0, len(parts), 2)]
        else:
            chunks = parts
    else:
        chunks = [s]

    parsed: List[Dict[str, Any]] = []
    for ch in chunks:
        p = parse_author_name(ch)
        if p:
            parsed.append(p)
    return parsed


def _char_bigrams(s: str) -> Set[str]:
    compact = s.replace(" ", "")
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


def title_similarity(t1: str, t2: str) -> float:
    """Compute robust normalized title similarity in [0, 1], accounting for subtitles."""
    n1 = normalize_title(t1)
    n2 = normalize_title(t2)
    if not n1 or not n2:
        return 0.0
    if n1 == n2:
        return 1.0

    def _pair_score(a: str, b: str) -> float:
        tok_a = set(a.split())
        tok_b = set(b.split())
        jacc = len(tok_a & tok_b) / max(1, len(tok_a | tok_b))
        bg_a = _char_bigrams(a)
        bg_b = _char_bigrams(b)
        dice = (2.0 * len(bg_a & bg_b)) / max(1, len(bg_a) + len(bg_b))
        seq = difflib.SequenceMatcher(None, a, b).ratio()
        return 0.45 * seq + 0.35 * dice + 0.20 * jacc

    base = _pair_score(n1, n2)
    m1 = normalize_title(strip_subtitle(t1))
    m2 = normalize_title(strip_subtitle(t2))
    if m1 and m2 and (m1 != n1 or m2 != n2):
        sub_score = _pair_score(m1, m2)
        if sub_score >= 0.94 and min(len(m1), len(m2)) >= 15:
            base = max(base, 0.92)
    return round(min(1.0, base), 4)


def _author_surname_tokens(author: Dict[str, Any]) -> Set[str]:
    toks: Set[str] = set()
    if author.get("family_norm"):
        toks.add(author["family_norm"])
    for py in author.get("pinyin_candidates") or []:
        if py:
            toks.add(py.lower())
    return toks


_SUPERSCRIPT_TRANS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻–—,，", "0123456789---,,")


def normalize_superscript_digits(text: str) -> str:
    """Convert Unicode superscript digits/dashes (e.g. '¹⁻³' or '¹˒²') to ASCII '1-3' / '1,2'."""
    if not text:
        return ""
    return text.replace("˒", ",").replace("、", ",").translate(_SUPERSCRIPT_TRANS)


def author_overlap(authors1: List[Dict[str, Any]], authors2: List[Dict[str, Any]]) -> Tuple[float, bool]:
    """Return (jaccard_overlap, first_author_matches) supporting CN/EN pinyin alignment."""
    if not authors1 or not authors2:
        return 0.0, False
    sets1 = [_author_surname_tokens(a) for a in authors1]
    sets2 = [_author_surname_tokens(a) for a in authors2]
    first_match = bool(sets1[0] & sets2[0])

    matched = 0
    used2: Set[int] = set()
    for s1 in sets1:
        for j, s2 in enumerate(sets2):
            if j not in used2 and (s1 & s2):
                matched += 1
                used2.add(j)
                break
    denom = max(1, len(sets1) + len(sets2) - matched)
    return round(matched / denom, 4), first_match


def extract_metadata_from_text_header(text: str) -> Dict[str, Any]:
    """Extract verifiable DOI, arXiv ID, year, volume/issue/pages from real local fulltext paper headers."""
    head = (text or "")[:3500]
    doi_m = re.search(r"(?:doi\s*[:\s]+|https?://(?:dx\.)?doi\.org/|\b)(10\.\d{4,9}/[^\s,;\"'<>)\]]+)", head, re.I)
    doi = canonicalize_doi(doi_m.group(1)) if doi_m else None
    doi_ok, _ = validate_doi_syntax(doi)
    arx = canonicalize_arxiv(head)
    # Extract publication year preferring explicit 'Published: YYYY' or copyright/journal line
    yr = None
    ym = re.search(r"(?:published|accepted|date|copyright|©|\bvol\.?|\bvolume)\D{0,25}((?:19|20)\d{2})\b", head, re.I)
    if ym:
        yr = int(ym.group(1))
    else:
        yr = extract_year(head)
    # Volume/issue/pages pattern e.g. "Vol. 46, No. 3, pp. 512-524" or "46(3): 512-524"
    vol, iss, pages = None, None, None
    vp1 = re.search(r"\b(?:vol(?:ume)?\.?\s*)(\d+)\s*(?:[,;]?\s*(?:no\.?|issue)\s*(\d+))?(?:[,;:]?\s*(?:pp?\.?\s*)(\d+\s*[-–—]\s*\d+))?", head, re.I)
    vp2 = re.search(r"\b(\d{1,4})\s*\((\d{1,3})\)\s*[:：,]\s*(\d{1,6}\s*[-–—]\s*\d{1,6})", head)
    if vp2:
        vol, iss, pages = vp2.group(1), vp2.group(2), normalize_pages(vp2.group(3))
    elif vp1:
        vol = vp1.group(1)
        iss = vp1.group(2)
        pages = normalize_pages(vp1.group(3)) if vp1.group(3) else None
    return {
        "doi": doi if doi_ok else None,
        "arxiv_id": arx,
        "year": yr,
        "volume": vol,
        "issue": iss,
        "pages": pages,
    }


def venues_match_bilingual(v1: str, v2: str) -> bool:
    if not v1 or not v2:
        return False
    n1 = normalize_title(v1)
    n2 = normalize_title(v2)
    if n1 == n2 or title_similarity(v1, v2) >= 0.85:
        return True
    aliases = load_resource("doc_type_map.json").get("bilingual_journal_aliases", [])
    for group in aliases:
        norm_group = {normalize_title(x) for x in group}
        if n1 in norm_group and n2 in norm_group:
            return True
    return False


def is_preprint_record(venue: Optional[str], doi: Optional[str], arxiv_id: Optional[str], doc_type: Optional[str]) -> bool:
    if doc_type == "preprint" or arxiv_id:
        return True
    rules = load_resource("dedup_rules.json").get("preprint_indicators", {})
    canon_doi = canonicalize_doi(doi) or ""
    for pref in rules.get("doi_prefixes", []):
        if canon_doi.startswith(pref.lower()):
            return True
    vlow = (venue or "").lower()
    for kw in rules.get("venue_keywords", []):
        if kw.lower() in vlow:
            return True
    return False


def map_source_type(
    raw_type: Optional[str],
    venue: Optional[str] = None,
    doi: Optional[str] = None,
    arxiv_id: Optional[str] = None,
    has_pub_locator: bool = False,
) -> Tuple[str, str]:
    """Map raw format doc type to (canonical_type, gbt_type_code)."""
    dtm = load_resource("doc_type_map.json")
    aliases = dtm.get("source_type_aliases", {})
    key = (raw_type or "").strip().lower().strip("[]")
    canonical = aliases.get(key, "misc")
    vlow = (venue or "").lower()
    venue_is_preprint = any(kw in vlow for kw in ("arxiv", "biorxiv", "medrxiv", "chemrxiv", "ssrn", "preprint", "corr"))
    if is_preprint_record(venue, doi, arxiv_id, canonical):
        if canonical in ("article", "inproceedings", "proceedings") and venue and not venue_is_preprint and (has_pub_locator or (doi and not is_preprint_record("", doi, None, None))):
            # Published journal/conference record that merely carries an arXiv eprint/DOI alias
            pass
        elif canonical in ("misc", "online", "preprint", "article"):
            canonical = "preprint"
    gbt_code = dtm.get("canonical_to_gbt", {}).get(canonical, "Z")
    return canonical, gbt_code


def detect_runtime_tools() -> Dict[str, Any]:
    """Probe available CLI & Python tools in the runtime environment."""
    return {
        "cli": {
            "pdftotext": shutil.which("pdftotext"),
            "pdftoppm": shutil.which("pdftoppm"),
            "soffice": shutil.which("soffice") or shutil.which("libreoffice"),
            "xelatex": shutil.which("xelatex"),
            "pdflatex": shutil.which("pdflatex"),
            "pandoc": shutil.which("pandoc"),
        },
        "python_modules": {
            "pypdf": importlib.util.find_spec("pypdf") is not None,
            "fitz": importlib.util.find_spec("fitz") is not None,
            "pdfplumber": importlib.util.find_spec("pdfplumber") is not None,
            "docx": importlib.util.find_spec("docx") is not None,
        },
    }


def extract_pdf_text_pages(pdf_path: Path) -> Tuple[List[Dict[str, Any]], str]:
    """Extract text page-by-page from a real PDF using best available backend."""
    if not pdf_path.exists():
        return [], "file_missing"
    # 1. PyMuPDF (fitz)
    if importlib.util.find_spec("fitz") is not None:
        try:
            import fitz  # type: ignore

            doc = fitz.open(str(pdf_path))
            if doc.is_encrypted:
                return [], "pdf_encrypted"
            pages = [{"page": i + 1, "text": doc[i].get_text("text")} for i in range(len(doc))]
            doc.close()
            return pages, "ok_fitz"
        except Exception as exc:
            last_err = f"fitz_error:{exc}"
    else:
        last_err = ""

    # 2. pypdf
    if importlib.util.find_spec("pypdf") is not None:
        try:
            import pypdf  # type: ignore

            reader = pypdf.PdfReader(str(pdf_path))
            if reader.is_encrypted:
                return [], "pdf_encrypted"
            pages = [{"page": i + 1, "text": (p.extract_text() or "")} for i, p in enumerate(reader.pages)]
            return pages, "ok_pypdf"
        except Exception as exc:
            last_err = f"pypdf_error:{exc}"

    # 3. pdftotext CLI
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        try:
            proc = subprocess.run(
                [pdftotext, "-layout", str(pdf_path), "-"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw_pages = proc.stdout.split("\f")
                pages = [
                    {"page": idx + 1, "text": txt}
                    for idx, txt in enumerate(raw_pages)
                    if txt.strip()
                ]
                return pages, "ok_pdftotext"
            last_err = f"pdftotext_rc_{proc.returncode}"
        except Exception as exc:
            last_err = f"pdftotext_error:{exc}"

    return [], last_err or "no_pdf_backend_available"


def extract_numbers_from_text(text: str) -> List[str]:
    """Extract significant scientific numeric literals (percentages, decimals, integers >= 2 digits or with units)."""
    if not text:
        return []
    # Match numbers with optional sign, decimals, percentages, scientific notation
    raw = re.findall(r"(?<![A-Za-z0-9_])[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][-+]?\d+)?%?", text)
    out: List[str] = []
    for tok in raw:
        clean = tok.replace(",", "")
        # Skip plain 4-digit years unless percentage/decimal
        if re.fullmatch(r"(?:19|20)\d{2}", clean):
            continue
        out.append(clean)
    return out
