# Arabic Root App

A FastAPI analyzer for extracting the most likely Arabic root letters from a word.

Architecture:

```txt
Client
  -> Python FastAPI analyzer
  -> CAMeL Tools / CALIMA MSA morphology database
```

## What it does

- Accepts an Arabic word.
- Runs a Python morphological analyzer backed by CAMeL Tools.
- Returns the most likely root plus alternatives, lemma, pattern, POS, confidence, and warnings.

## Requirements

- Docker + Docker Compose

The first build downloads the CAMeL MSA morphology database, around 40 MB, during the analyzer image build.

## Run

```bash
docker compose up --build
```

## API

Health:

```bash
curl http://localhost:8001/health
```

### Analyze one word

```bash
curl -X POST http://localhost:8001/analyze/root \
  -H 'Content-Type: application/json' \
  -d '{"word":"المستغفرين","context":"إن الله يحب المستغفرين بالأسحار"}'
```

### Batch

```bash
curl -X POST http://localhost:8001/analyze/roots \
  -H 'Content-Type: application/json' \
  -d '{"words":["استغفار","كاتب","مدارس","قال","دحرج"]}'
```

### Lexicon lookup

This endpoint analyzes the word, extracts the most likely root, then looks up matching rows in `lexicon.sqlite`.

```bash
curl -X POST http://localhost:8001/lexicon \
  -H 'Content-Type: application/json' \
  -d '{"word":"مصنوع"}'
```

## Example response

```json
{
  "input": "استغفار",
  "normalized": "استغفار",
  "root": "غفر",
  "lemma": "اِسْتِغْفار",
  "pattern": "اِسْتِفْعال",
  "pos": "noun",
  "confidence": 0.96,
  "needsContext": false,
  "candidates": [
    {
      "root": "غفر",
      "lemma": "اِسْتِغْفار",
      "pattern": "اِسْتِفْعال",
      "pos": "noun",
      "score": 0.96,
      "source": "camel"
    }
  ],
  "warnings": []
}
```

Exact feature names and values depend on the CAMeL morphology database output.

## Important accuracy note

For unvowelled isolated Arabic words, root extraction can be ambiguous. This app returns a confidence score and candidate list. For 99%-level behavior, you should add:

1. Sentence-level disambiguation.
2. A gold evaluation set.
3. Domain-specific override dictionaries.
4. Proper-noun / loanword handling.
5. Human review workflow for low-confidence cases.

## Local development without Docker

Analyzer:

```bash
cd analyzer
python3.10 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export CAMELTOOLS_DATA=$PWD/.camel_tools_data
camel_data -i morphology-db-msa-r13
uvicorn app.main:app --reload --host 0.0.0.0 --port 8001
```
