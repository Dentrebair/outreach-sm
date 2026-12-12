# Dentrebair on Railway (D-065, D-070). One service: `dentrebair serve --host 0.0.0.0 --with-worker` serves the pages and
# runs the worker (sending, research tasks, the hourly LinkedIn step) in a thread; `dentrebair worker` still runs it
# alone. The source stays in /app because the app reads config/, prompts/, frontend/ and migrations/ next to it, and
# the worker runs tests/ before live sending.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH" REACHER_BINARY=/usr/local/bin/check_if_email_exists

# Reacher (free email checks), the static Linux build of the version tested locally; the checksum pins the file.
ARG REACHER_VERSION=v0.11.11
ARG REACHER_SHA256=cec854bc3beebe3a35b378c3907b4a3dcea8db2c69020bd13ce6b11df8f144e8
ADD https://github.com/reacherhq/check-if-email-exists/releases/download/${REACHER_VERSION}/check_if_email_exists-x86_64-unknown-linux-musl.tar.gz /tmp/reacher.tgz
RUN echo "${REACHER_SHA256}  /tmp/reacher.tgz" | sha256sum -c - \
 && tar -xzf /tmp/reacher.tgz -C /usr/local/bin check_if_email_exists \
 && chmod 0755 /usr/local/bin/check_if_email_exists && rm /tmp/reacher.tgz

RUN pip install --no-cache-dir uv==0.13.14

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
# The locked dependencies, plus the dev group: pytest runs the control tests that gate live sending.
RUN uv sync --frozen --no-cache
COPY . .

RUN useradd --create-home --uid 10001 app && chown -R app /app
USER app

CMD ["dentrebair", "serve", "--host", "0.0.0.0", "--with-worker"]
