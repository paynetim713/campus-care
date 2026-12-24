FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/app/.cache/hf \
    FASTEMBED_CACHE_PATH=/app/.cache/fastembed \
    HOST=0.0.0.0 \
    PORT=7860

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py agent.py rag.py tools.py ticket_db.py store.py tracer.py index.html eval.py eval_cases.json eval_report.json ./
COPY docs/ ./docs/

RUN python -c "from rag import HybridRAG; HybridRAG()"
RUN mkdir -p /app/data /app/.cache

EXPOSE 7860
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-7860}"]
