# Arabic Root App

A working two-service app for extracting the most likely Arabic root letters from a word.

Architecture:

```txt
Browser / Client
  -> Node.js API gateway
  -> Python FastAPI analyzer
  -> CAMeL Tools / CALIMA MSA morphology database
```

## What it does

- Accepts an Arabic word.
- Calls a Python morphological analyzer backed by CAMeL Tools.
- Returns the most likely root plus alternatives, lemma, pattern, POS, confidence, and warnings.
- Exposes a tiny browser UI at `http://localhost:3105`.

## Why two services?

Node is kept as the product/API layer. Python owns the Arabic morphology engine because CAMeL Tools is a Python NLP package.

## Requirements

- Docker + Docker Compose

The first build downloads the CAMeL MSA morphology database, around 40 MB, during the analyzer image build.

## Run

```bash
docker compose up --build
```

Open:

```txt
http://localhost:3105
```

## API

### Analyze one word

```bash
curl -X POST http://localhost:3105/api/root \
  -H 'Content-Type: application/json' \
  -d '{"word":"المستغفرين","context":"إن الله يحب المستغفرين بالأسحار"}'
```

### Call analyzer directly

```bash
curl -X POST http://localhost:8005/analyze/root \
  -H 'Content-Type: application/json' \
  -d '{"word":"استغفار"}'
```

### Batch

```bash
curl -X POST http://localhost:3105/api/roots \
  -H 'Content-Type: application/json' \
  -d '{"words":["استغفار","كاتب","مدارس","قال","دحرج"]}'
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
uvicorn app.main:app --reload --host 0.0.0.0 --port 8005
```

Node API:

```bash
cd api
npm install
ANALYZER_URL=http://localhost:8005 npm run dev
```
