FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY nightwatch nightwatch
COPY NIGHT_WATCH_SPEC.md .
ENV PORT=8000
# Exactly one worker: all night state lives in this process's memory.
CMD uvicorn nightwatch.app:app --host 0.0.0.0 --port ${PORT} --workers 1
