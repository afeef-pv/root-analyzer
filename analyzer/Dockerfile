FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV CAMELTOOLS_DATA=/opt/camel_tools_data
ENV LEXICON_DB_PATH=/app/lexicon.sqlite

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    cmake \
    libboost-all-dev \
    curl \
  && rm -rf /var/lib/apt/lists/*

COPY analyzer/requirements.txt .

# Install CPU-only torch first, so pip does not pull Nvidia CUDA wheels.
RUN pip install --no-cache-dir \
    --index-url https://download.pytorch.org/whl/cpu \
    torch

RUN pip install --no-cache-dir -r requirements.txt

RUN mkdir -p /opt/camel_tools_data \
    && camel_data -i morphology-db-msa-r13 \
    && ls -la /opt/camel_tools_data \
    && test -f /opt/camel_tools_data/catalogue.json

COPY analyzer/app ./app
COPY lexicon.sqlite ./lexicon.sqlite

EXPOSE 8001

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8001"]
