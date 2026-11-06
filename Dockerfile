# The API the Power Automate flows call (see power-platform/README.md).
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr poppler-utils \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY config ./config
COPY data/master ./data/master
COPY power-platform/copilot ./power-platform/copilot
COPY scripts/download_tessdata.py ./scripts/
# editable install so the package finds config/ and data/ next to it
RUN pip install --no-cache-dir -e . && python scripts/download_tessdata.py && useradd -m qra && chown -R qra /app
USER qra
EXPOSE 8000
# QRA_API_KEY must be set at runtime (Key Vault); without it the API only answers localhost.
# Optional: AZURE_OPENAI_ENDPOINT / AZURE_OPENAI_KEY / AZURE_OPENAI_DEPLOYMENT for LLM summaries.
CMD ["uvicorn", "qra.api:app", "--host", "0.0.0.0", "--port", "8000"]
