# syntax=docker/dockerfile:1
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml ./
COPY emojify ./emojify

# Bake the git commit into the image so the logs show exactly what's running.
# Uses the GIT_SHA build arg if given, otherwise reads .git from the build context.
ARG GIT_SHA=
RUN --mount=type=bind,target=/src \
    sha="${GIT_SHA:-$(python /src/emojify/version.py /src)}" && \
    echo "${sha:-unknown}" > emojify/GIT_SHA && \
    pip install --no-cache-dir . && \
    useradd --system --uid 10001 emojify

USER emojify
CMD ["python", "-m", "emojify"]
