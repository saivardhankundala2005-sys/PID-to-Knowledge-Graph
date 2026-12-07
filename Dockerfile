FROM python:3.12-slim

WORKDIR /app

COPY skills/pid-to-kg/scripts/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz')" || exit 1

CMD ["python", "skills/pid-to-kg/scripts/studio.py", "--host", "0.0.0.0", "--port", "8765", "--no-browser"]
