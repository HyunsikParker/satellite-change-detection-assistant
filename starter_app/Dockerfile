FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 MPLCONFIGDIR=/tmp/matplotlib
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*
RUN groupadd --system app && useradd --system --gid app --home-dir /app --create-home app
WORKDIR /app
COPY starter_app/requirements.txt ./
RUN python -m pip install --no-cache-dir --requirement requirements.txt
COPY --chown=app:app starter_app/app ./app
COPY --chown=app:app data ./data
COPY --chown=app:app schemas ./schemas
COPY --chown=app:app sites ./sites
COPY --chown=app:app reference_geometry ./reference_geometry
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD ["python","-c","import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
CMD ["python","-m","uvicorn","app.server:app","--host","0.0.0.0","--port","8000","--no-server-header"]
