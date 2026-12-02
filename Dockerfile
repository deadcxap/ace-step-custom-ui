FROM python:3.12-slim AS base
WORKDIR /srv/panel
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg util-linux \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
COPY app/ app/
COPY docs/song_brief_prompt.md docs/song_brief_runware.md docs/lyric_review_prompt.md docs/
COPY docs/v1.5.0/request-examples.txt docs/v1.5.0/style-presets.md docs/v1.5.0/
RUN pip install --no-cache-dir .

FROM base AS test
COPY tests/ tests/
RUN pip install --no-cache-dir '.[test]'
CMD ["python", "-m", "pytest", "-q", "-o", "cache_dir=/tmp/pytest-cache"]

FROM base AS panel
RUN useradd --system --uid 10001 --no-create-home panel \
    && install -d -o panel -g panel /data
COPY --chmod=0555 deploy/entrypoint.sh /usr/local/bin/panel-entrypoint
ARG PANEL_BUILD_VERSION
ARG PANEL_BUILD_COMMIT
ENV PANEL_BUILD_VERSION=${PANEL_BUILD_VERSION} PANEL_BUILD_COMMIT=${PANEL_BUILD_COMMIT}
ENTRYPOINT ["/usr/local/bin/panel-entrypoint"]
EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-proxy-headers"]
