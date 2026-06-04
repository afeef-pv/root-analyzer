from __future__ import annotations

import html
import math
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from xml.etree import ElementTree

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

try:
    from camel_tools.morphology.analyzer import Analyzer
    from camel_tools.morphology.database import MorphologyDB
except Exception as exc:  # pragma: no cover - import error is surfaced by /health
    Analyzer = None  # type: ignore
    MorphologyDB = None  # type: ignore
    CAMEL_IMPORT_ERROR = exc
else:
    CAMEL_IMPORT_ERROR = None

APP_VERSION = "1.0.0"
APP_DIR = Path(__file__).resolve().parent
LEXICON_DB_CANDIDATES = (
    Path(os.environ["LEXICON_DB_PATH"]).expanduser()
    if os.environ.get("LEXICON_DB_PATH")
    else None,
    APP_DIR.parent / "lexicon.sqlite",
    APP_DIR.parent.parent / "lexicon.sqlite",
)
ARABIC_LETTERS_RE = re.compile(r"[\u0600-\u06FF]")
DIACRITICS_RE = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED]")
TATWEEL = "\u0640"

# Normalize presentation noise, not morphology-bearing letters such as hamza.
LIGHT_NORMALIZE_MAP = str.maketrans(
    {
        TATWEEL: "",
        "\u200f": "",
        "\u200e": "",
        "\ufeff": "",
        "ك": "ك",
        "ک": "ك",
        "ي": "ي",
        "ی": "ي",
    }
)
MATCH_NORMALIZE_MAP = str.maketrans(
    {
        "ٱ": "ا",
        "ى": "ي",
        "ة": "ه",
    }
)
NON_ARABIC_RE = re.compile(r"[^\u0600-\u06FF]+")
ROOT_PLACEHOLDER = "#"
ROOT_PLACEHOLDER_LETTERS = {
    "initial": ("و", "ي", "ا", "أ"),
    "medial": ("و", "ي", "ا", "أ", "ى"),
    "final": ("ى", "و", "ي", "ا", "أ"),
}

NO_ROOT_VALUES = {
    "",
    "0",
    "o",
    "na",
    "n/a",
    "none",
    "null",
    "no_root",
    "no-root",
    "noanalysis",
    "no_analysis",
    "noan",
    "noan_prop",
}


class AnalyzeOptions(BaseModel):
    returnCandidates: bool = True
    strict: bool = False


class RootRequest(BaseModel):
    word: str = Field(..., min_length=1, max_length=120)
    context: Optional[str] = Field(None, max_length=2000)
    options: AnalyzeOptions = Field(default_factory=AnalyzeOptions)

    @field_validator("word")
    @classmethod
    def word_must_be_one_token(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("word is required")
        if any(ch.isspace() for ch in cleaned):
            raise ValueError("word must be a single token; pass sentence context in the context field")
        return cleaned


class BatchRootRequest(BaseModel):
    words: list[str] = Field(..., min_length=1, max_length=50)
    context: Optional[str] = Field(None, max_length=2000)
    options: AnalyzeOptions = Field(default_factory=AnalyzeOptions)

    @field_validator("words")
    @classmethod
    def words_must_be_tokens(cls, words: list[str]) -> list[str]:
        cleaned: list[str] = []
        for word in words:
            token = word.strip()
            if not token:
                raise ValueError("words cannot contain empty values")
            if any(ch.isspace() for ch in token):
                raise ValueError(f"word must be one token: {word!r}")
            cleaned.append(token)
        return cleaned


@dataclass(frozen=True)
class Candidate:
    root: str
    lemma: Optional[str]
    pattern: Optional[str]
    pos: Optional[str]
    score: float
    source: str
    diac: Optional[str]
    stem: Optional[str]
    analysisIndex: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "lemma": self.lemma,
            "pattern": self.pattern,
            "pos": self.pos,
            "score": round(self.score, 4),
            "source": self.source,
            "diac": self.diac,
            "stem": self.stem,
            "analysisIndex": self.analysisIndex,
        }


@dataclass(frozen=True)
class LexiconLookupResult:
    root: Optional[str]
    raw_root: Optional[str]
    entries: list[dict[str, Any]]
    searched_roots: list[str]
    alternative_roots: list[dict[str, Any]]


def light_normalize(word: str) -> str:
    return DIACRITICS_RE.sub("", word.strip()).translate(LIGHT_NORMALIZE_MAP)


def match_normalize(value: Any) -> str:
    if value is None:
        return ""
    text = light_normalize(str(value)).translate(MATCH_NORMALIZE_MAP)
    return NON_ARABIC_RE.sub("", text)


def clean_feature(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"na", "none", "null", "_"}:
        return None
    return text


def canonicalize_root(root: str) -> str:
    """Collapse geminate triliteral roots to the lexicon's two-letter form.

    CAMeL returns roots like ``خصص`` for verbs such as ``خصّ``; the lexicon stores
    the same root as ``خص``.
    """
    if len(root) == 3 and root[1] == root[2]:
        return root[:2]
    return root


def clean_root(value: Any) -> Optional[str]:
    root = clean_feature(value)
    if not root:
        return None
    compact = re.sub(r"[\s_+\-./]+", "", root)
    if compact.lower() in NO_ROOT_VALUES:
        return None
    return canonicalize_root(compact)


def unique_in_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            unique.append(value)
    return unique


def placeholder_letters(index: int, root_length: int) -> tuple[str, ...]:
    if index == 0:
        return ROOT_PLACEHOLDER_LETTERS["initial"]
    if index == root_length - 1:
        return ROOT_PLACEHOLDER_LETTERS["final"]
    return ROOT_PLACEHOLDER_LETTERS["medial"]


def expand_root_placeholders(root: str) -> list[str]:
    """Expand CAMeL's weak/hamzated radical placeholder to lexicon spellings."""
    canonical = canonicalize_root(root)
    if ROOT_PLACEHOLDER not in canonical:
        return unique_in_order([canonical, root])

    variants = [""]
    root_length = len(canonical)
    for index, char in enumerate(canonical):
        replacements = placeholder_letters(index, root_length) if char == ROOT_PLACEHOLDER else (char,)
        variants = [prefix + replacement for prefix in variants for replacement in replacements]

    return unique_in_order([canonicalize_root(variant) for variant in variants])


def is_probably_backoff(analysis: dict[str, Any]) -> bool:
    source = str(analysis.get("source", "")).lower()
    bw = str(analysis.get("bw", "")).lower()
    lex = str(analysis.get("lex", "")).lower()
    return "backoff" in source or "noan" in source or "noan" in bw or lex.startswith("noan")


def candidate_score(analysis: dict[str, Any], root: str, rank: int, total: int) -> float:
    score = 0.35

    # CAMeL returns analyses ordered by its analyzer. Preserve that signal softly.
    if total > 1:
        score += 0.18 * (1.0 - (rank / max(total - 1, 1)))
    else:
        score += 0.18

    if len(root) in (3, 4):
        score += 0.15
    elif len(root) == 2:
        # Doubled roots can sometimes surface compactly; do not discard them.
        score += 0.07

    if clean_feature(analysis.get("lex")):
        score += 0.08
    if clean_feature(analysis.get("pattern")) or clean_feature(analysis.get("patternStem")):
        score += 0.08
    if clean_feature(analysis.get("pos")):
        score += 0.06
    if clean_feature(analysis.get("diac")):
        score += 0.04

    if is_probably_backoff(analysis):
        score -= 0.20

    pos = str(analysis.get("pos", "")).lower()
    if "noun_prop" in pos or "proper" in pos:
        score -= 0.10

    return min(max(score, 0.01), 0.99)


def choose_pattern(analysis: dict[str, Any]) -> Optional[str]:
    for key in ("pattern", "patternStem", "stem_pattern"):
        value = clean_feature(analysis.get(key))
        if value:
            return value
    return None


def compact_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def xml_to_explanation(xml: Optional[str]) -> Optional[str]:
    if not xml:
        return None

    try:
        root = ElementTree.fromstring(xml)
        text = "".join(root.itertext())
    except ElementTree.ParseError:
        text = re.sub(r"<[^>]+>", " ", xml)

    return compact_text(html.unescape(text))


def resolve_lexicon_db_path() -> Path:
    for candidate in LEXICON_DB_CANDIDATES:
        if candidate and candidate.exists():
            return candidate
    searched = ", ".join(str(path) for path in LEXICON_DB_CANDIDATES if path)
    raise FileNotFoundError(f"lexicon.sqlite not found; searched: {searched}")


class LexiconRepository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def lookup_root(self, root: str) -> list[dict[str, Any]]:
        return self.lookup_root_with_resolution(root).entries

    def lookup_root_with_resolution(self, root: str, forms: list[str] | None = None) -> LexiconLookupResult:
        roots_to_search = expand_root_placeholders(root)
        rows_by_root = self._fetch_entries_by_roots(roots_to_search)
        normalized_forms = self._normalize_forms(forms or [])
        ranked_roots = self._rank_roots(
            {
                lookup_root: {
                    "baseScore": 0.0,
                    "sourceRoot": root,
                    "forms": normalized_forms,
                }
                for lookup_root in roots_to_search
            },
            rows_by_root,
        )
        if not ranked_roots:
            return LexiconLookupResult(
                root=None,
                raw_root=root,
                entries=[],
                searched_roots=roots_to_search,
                alternative_roots=[],
            )

        best_root = ranked_roots[0]["root"]
        return LexiconLookupResult(
            root=best_root,
            raw_root=root if best_root != root else None,
            entries=rows_by_root[best_root],
            searched_roots=roots_to_search,
            alternative_roots=ranked_roots[:8],
        )

    def lookup_analysis(self, analysis: dict[str, Any]) -> LexiconLookupResult:
        raw_root = clean_root(analysis.get("root"))
        root_options: dict[str, dict[str, Any]] = {}
        request_forms = self._analysis_forms(analysis)
        candidates = analysis.get("candidates") or []

        if not candidates and raw_root:
            candidates = [
                {
                    "root": raw_root,
                    "score": analysis.get("confidence", 0.0),
                    "lemma": analysis.get("lemma"),
                    "pattern": analysis.get("pattern"),
                    "pos": analysis.get("pos"),
                }
            ]

        for index, candidate in enumerate(candidates[:20]):
            source_root = clean_root(candidate.get("root"))
            if not source_root:
                continue

            forms = set(request_forms)
            forms.update(self._candidate_forms(candidate))
            candidate_score_value = self._safe_float(candidate.get("score"))
            if index == 0:
                candidate_score_value += 0.02
            pos = str(candidate.get("pos") or "").lower()
            if pos == "verb":
                candidate_score_value += 0.18
            elif pos.startswith("verb"):
                candidate_score_value += 0.02
            if ROOT_PLACEHOLDER in source_root:
                candidate_score_value += 0.08

            for lookup_root in expand_root_placeholders(source_root):
                current = root_options.get(lookup_root)
                if current is None:
                    root_options[lookup_root] = {
                        "baseScore": candidate_score_value,
                        "sourceRoot": source_root,
                        "forms": set(forms),
                    }
                else:
                    if candidate_score_value > current["baseScore"]:
                        current["baseScore"] = candidate_score_value
                        current["sourceRoot"] = source_root
                        current["forms"] = set(forms)
                    elif math.isclose(candidate_score_value, current["baseScore"], abs_tol=0.0001):
                        current["forms"].update(forms)

        roots_to_search = list(root_options)
        rows_by_root = self._fetch_entries_by_roots(roots_to_search)
        ranked_roots = self._rank_roots(root_options, rows_by_root)
        if not ranked_roots:
            return LexiconLookupResult(
                root=None,
                raw_root=raw_root,
                entries=[],
                searched_roots=roots_to_search,
                alternative_roots=[],
            )

        best_root = ranked_roots[0]["root"]
        return LexiconLookupResult(
            root=best_root,
            raw_root=raw_root if raw_root != best_root else None,
            entries=rows_by_root[best_root],
            searched_roots=roots_to_search,
            alternative_roots=ranked_roots[:8],
        )

    def _fetch_entries_by_roots(self, roots: list[str]) -> dict[str, list[dict[str, Any]]]:
        rows_by_root = {root: [] for root in roots}
        if not roots:
            return rows_by_root

        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.row_factory = sqlite3.Row
            seen_ids: set[int] = set()
            for lookup_root in roots:
                for row in connection.execute(
                    "select * from entry e where root = ? order by nodenum asc, id asc",
                    (lookup_root,),
                ):
                    if row["id"] in seen_ids:
                        continue
                    seen_ids.add(row["id"])
                    entry = dict(row)
                    entry["explanation"] = xml_to_explanation(entry.get("xml"))
                    rows_by_root[lookup_root].append(entry)

        return rows_by_root

    def _rank_roots(
        self,
        root_options: dict[str, dict[str, Any]],
        rows_by_root: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        ranked: list[dict[str, Any]] = []
        for lookup_root, option in root_options.items():
            entries = rows_by_root.get(lookup_root, [])
            if not entries:
                continue
            forms = option.get("forms", set())
            score = float(option.get("baseScore", 0.0)) + self._lexicon_evidence_score(
                lookup_root,
                entries,
                forms,
            )
            ranked.append(
                {
                    "root": lookup_root,
                    "sourceRoot": option.get("sourceRoot"),
                    "entryCount": len(entries),
                    "score": round(score, 4),
                }
            )

        ranked.sort(key=lambda item: (item["score"], item["entryCount"]), reverse=True)
        return ranked

    def _lexicon_evidence_score(
        self,
        root: str,
        entries: list[dict[str, Any]],
        forms: set[str],
    ) -> float:
        count_boost = min(0.24, 0.07 * math.log1p(len(entries)))
        form_boost = self._entry_form_match_score(entries, forms)
        root_boost = 0.06 if match_normalize(root) in forms else 0.0
        return count_boost + form_boost + root_boost

    def _entry_form_match_score(self, entries: list[dict[str, Any]], forms: set[str]) -> float:
        best = 0.0
        cleaned_forms = {form for form in forms if len(form) >= 2}
        for entry in entries:
            entry_forms = {
                match_normalize(entry.get("word")),
                match_normalize(entry.get("headword")),
                match_normalize(entry.get("bareword")),
            }
            for form in cleaned_forms:
                for entry_form in entry_forms:
                    if not entry_form:
                        continue
                    if form == entry_form:
                        best = max(best, 0.16)
                    elif entry_form.startswith(form) or form.startswith(entry_form):
                        best = max(best, 0.14)
                    elif len(form) >= 3 and (form in entry_form or entry_form in form):
                        best = max(best, 0.08)
        return best

    def _analysis_forms(self, analysis: dict[str, Any]) -> set[str]:
        return self._normalize_forms(
            [
                analysis.get("input"),
                analysis.get("normalized"),
            ]
        )

    def _candidate_forms(self, candidate: dict[str, Any]) -> set[str]:
        return self._normalize_forms(
            [
                candidate.get("lemma"),
                candidate.get("diac"),
                candidate.get("stem"),
            ]
        )

    def _normalize_forms(self, values: list[Any]) -> set[str]:
        return {normalized for value in values if (normalized := match_normalize(value))}

    @staticmethod
    def _safe_float(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0


class ArabicRootEngine:
    def __init__(self) -> None:
        if CAMEL_IMPORT_ERROR is not None:
            raise RuntimeError(f"Failed to import camel_tools: {CAMEL_IMPORT_ERROR}")
        if MorphologyDB is None or Analyzer is None:
            raise RuntimeError("camel_tools is unavailable")

        db = MorphologyDB.builtin_db(flags="a")
        self.analyzer = Analyzer(db, cache_size=50000)
        self.features = sorted(self.analyzer.all_feats())

    def analyze(self, request: RootRequest) -> dict[str, Any]:
        normalized = light_normalize(request.word)
        warnings: list[str] = []

        if not ARABIC_LETTERS_RE.search(normalized):
            warnings.append("Input does not appear to contain Arabic letters.")

        analyses = self.analyzer.analyze(normalized)
        candidates = self._build_candidates(analyses)

        if not candidates:
            return {
                "input": request.word,
                "normalized": normalized,
                "root": None,
                "lemma": None,
                "pattern": None,
                "pos": None,
                "confidence": 0.0,
                "needsContext": True,
                "candidates": [],
                "analysisCount": len(analyses),
                "warnings": warnings + ["No reliable root candidate returned by the morphology analyzer."],
            }

        best = candidates[0]
        second_score = candidates[1].score if len(candidates) > 1 else 0.0
        margin = best.score - second_score
        confidence = self._calibrate_confidence(best.score, margin, len(candidates), bool(request.context))
        needs_context = confidence < 0.82 or len({candidate.root for candidate in candidates[:5]}) > 1

        return {
            "input": request.word,
            "normalized": normalized,
            "root": best.root,
            "lemma": best.lemma,
            "pattern": best.pattern,
            "pos": best.pos,
            "confidence": round(confidence, 4),
            "needsContext": needs_context,
            "candidates": [candidate.as_dict() for candidate in candidates] if request.options.returnCandidates else [],
            "analysisCount": len(analyses),
            "warnings": warnings,
        }

    def analyze_batch(self, request: BatchRootRequest) -> dict[str, Any]:
        results = [
            self.analyze(
                RootRequest(word=word, context=request.context, options=request.options)
            )
            for word in request.words
        ]
        return {"count": len(results), "results": results}

    def _build_candidates(self, analyses: list[dict[str, Any]]) -> list[Candidate]:
        grouped: dict[tuple[str, Optional[str], Optional[str], Optional[str]], Candidate] = {}
        root_popularity: dict[str, int] = defaultdict(int)
        total = len(analyses)

        for index, analysis in enumerate(analyses):
            if is_probably_backoff(analysis):
                continue
            root = clean_root(analysis.get("root"))
            if not root:
                continue

            lemma = clean_feature(analysis.get("lex"))
            pattern = choose_pattern(analysis)
            pos = clean_feature(analysis.get("pos"))
            score = candidate_score(analysis, root, index, total)
            source = "camel-backoff" if is_probably_backoff(analysis) else "camel"
            candidate = Candidate(
                root=root,
                lemma=lemma,
                pattern=pattern,
                pos=pos,
                score=score,
                source=source,
                diac=clean_feature(analysis.get("diac")),
                stem=clean_feature(analysis.get("stem")),
                analysisIndex=index,
            )
            key = (root, lemma, pattern, pos)
            current = grouped.get(key)
            if current is None or candidate.score > current.score:
                grouped[key] = candidate
            root_popularity[root] += 1

        candidates = []
        for candidate in grouped.values():
            popularity_boost = 0.03 * math.log1p(root_popularity[candidate.root])
            candidates.append(
                Candidate(
                    root=candidate.root,
                    lemma=candidate.lemma,
                    pattern=candidate.pattern,
                    pos=candidate.pos,
                    score=min(candidate.score + popularity_boost, 0.99),
                    source=candidate.source,
                    diac=candidate.diac,
                    stem=candidate.stem,
                    analysisIndex=candidate.analysisIndex,
                )
            )

        candidates.sort(key=lambda item: item.score, reverse=True)
        return candidates[:20]

    @staticmethod
    def _calibrate_confidence(score: float, margin: float, candidate_count: int, has_context: bool) -> float:
        confidence = score
        if margin >= 0.20:
            confidence += 0.05
        elif margin < 0.05 and candidate_count > 1:
            confidence -= 0.10
        if candidate_count > 8:
            confidence -= 0.05
        if has_context:
            # Placeholder boost: the current engine accepts context but does not yet run full sentence disambiguation.
            # Keeping this small prevents false certainty.
            confidence += 0.02
        return min(max(confidence, 0.01), 0.99)


app = FastAPI(
    title="Arabic Root Analyzer",
    version=APP_VERSION,
    description="Arabic root extraction service backed by CAMeL Tools morphology analysis.",
)

engine: ArabicRootEngine | None = None
startup_error: str | None = None
lexicon: LexiconRepository | None = None
lexicon_error: str | None = None


@app.on_event("startup")
def startup() -> None:
    global engine, startup_error, lexicon, lexicon_error
    try:
        engine = ArabicRootEngine()
        startup_error = None
    except Exception as exc:
        engine = None
        startup_error = str(exc)

    try:
        lexicon = LexiconRepository(resolve_lexicon_db_path())
        lexicon_error = None
    except Exception as exc:
        lexicon = None
        lexicon_error = str(exc)


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": engine is not None and lexicon is not None,
        "service": "arabic-root-analyzer",
        "version": APP_VERSION,
        "camelLoaded": engine is not None,
        "startupError": startup_error,
        "lexiconLoaded": lexicon is not None,
        "lexiconPath": str(lexicon.db_path) if lexicon else None,
        "lexiconError": lexicon_error,
        "featureCount": len(engine.features) if engine else 0,
    }


@app.post("/analyze/root")
def analyze_root(request: RootRequest) -> dict[str, Any]:
    if engine is None:
        raise HTTPException(status_code=503, detail=f"Analyzer not ready: {startup_error}")
    return engine.analyze(request)


@app.post("/analyze/roots")
def analyze_roots(request: BatchRootRequest) -> dict[str, Any]:
    if engine is None:
        raise HTTPException(status_code=503, detail=f"Analyzer not ready: {startup_error}")
    return engine.analyze_batch(request)


@app.post("/lexicon")
def lookup_lexicon(request: RootRequest) -> dict[str, Any]:
    if engine is None:
        raise HTTPException(status_code=503, detail=f"Analyzer not ready: {startup_error}")
    if lexicon is None:
        raise HTTPException(status_code=503, detail=f"Lexicon not ready: {lexicon_error}")

    analysis_request = request
    if not request.options.returnCandidates:
        analysis_request = request.model_copy(
            update={
                "options": AnalyzeOptions(
                    returnCandidates=True,
                    strict=request.options.strict,
                )
            }
        )

    analysis = engine.analyze(analysis_request)
    lookup = lexicon.lookup_analysis(analysis)
    root = lookup.root or analysis.get("root")
    entries = lookup.entries
    if lookup.root and lookup.root != analysis.get("root"):
        analysis = {**analysis, "rawRoot": analysis.get("root"), "root": lookup.root}
    if not request.options.returnCandidates:
        analysis = {**analysis, "candidates": []}

    return {
        "input": analysis["input"],
        "normalized": analysis["normalized"],
        "root": root,
        "rawRoot": lookup.raw_root,
        "analysis": analysis,
        "lexicon": {
            "count": len(entries),
            "searchedRoots": lookup.searched_roots,
            "alternativeRoots": lookup.alternative_roots,
            "entries": entries,
        },
        "warnings": analysis["warnings"],
    }
