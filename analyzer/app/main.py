from __future__ import annotations

import html
import math
import os
import re
import sqlite3
from collections import defaultdict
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


def light_normalize(word: str) -> str:
    return DIACRITICS_RE.sub("", word.strip()).translate(LIGHT_NORMALIZE_MAP)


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
        canonical = canonicalize_root(root)
        roots_to_try = [root] if canonical == root else [canonical, root]

        with sqlite3.connect(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            rows: list[sqlite3.Row] = []
            seen_ids: set[int] = set()
            for lookup_root in roots_to_try:
                for row in connection.execute(
                    "select * from entry e where root = ? order by nodenum asc, id asc",
                    (lookup_root,),
                ):
                    if row["id"] not in seen_ids:
                        seen_ids.add(row["id"])
                        rows.append(row)

        entries: list[dict[str, Any]] = []
        for row in rows:
            entry = dict(row)
            entry["explanation"] = xml_to_explanation(entry.get("xml"))
            entries.append(entry)
        return entries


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

    analysis = engine.analyze(request)
    root = analysis.get("root")
    entries = lexicon.lookup_root(root) if root else []

    return {
        "input": analysis["input"],
        "normalized": analysis["normalized"],
        "root": root,
        "analysis": analysis,
        "lexicon": {
            "count": len(entries),
            "entries": entries,
        },
        "warnings": analysis["warnings"],
    }
