FROM python:3.12-slim

# Local OCR engine (Tesseract + English data). Optional Gemini REST summary uses stdlib urllib.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data CASE_ROOT=/app/case-packs
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY eval ./eval
COPY answer-key ./answer-key
COPY case_summary.schema.json ./

RUN useradd --uid 1000 --create-home analyst && mkdir -p /app/data /app/outputs && chown -R analyst /app/data /app/outputs
USER analyst
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
