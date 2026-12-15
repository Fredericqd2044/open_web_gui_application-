FROM python:3.12-slim AS runtime

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./

# 8000: internal chat API (Docker network only). 8001: account-linking page
# (publish on 127.0.0.1 only). 8010: .dat upload API (Docker network only,
# reached through the Open WebUI gateway). One process on purpose: credentials live in memory.
EXPOSE 8000 8001 8010

# Liveness of the internal API (python only: the slim image has no curl).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/', timeout=4).status == 200 else 1)"]

USER nobody

CMD ["python", "server.py"]


# Test image: `docker build --target test -t cloudmr-adapter:test . && docker run --rm cloudmr-adapter:test`
FROM runtime AS test
USER root
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY pytest.ini .
COPY tests/ tests/
USER nobody
CMD ["python", "-m", "pytest", "-q"]


# Default target stays the runtime image (no tests, no dev dependencies).
FROM runtime
