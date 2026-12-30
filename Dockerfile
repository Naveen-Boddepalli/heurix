# ==============================================================================
# Dockerfile for Heurix (hx) - Deterministic Codebase Scanner & YAML Synthesizer
# ==============================================================================
FROM python:3.12-alpine AS builder

WORKDIR /app

# Install build tools
RUN pip install --no-cache-dir --upgrade pip setuptools wheel

# Copy project files
COPY pyproject.toml README.md ./
COPY src ./src

# Build wheel package
RUN pip wheel --no-deps --no-build-isolation --no-cache-dir -w /app/dist .

# ==============================================================================
# Production Runtime Stage (Alpine: about a third of the Debian image's size)
# ==============================================================================
FROM python:3.12-alpine AS runner

LABEL org.opencontainers.image.title="Heurix" \
      org.opencontainers.image.description="Deterministic Codebase Scanner & Automated YAML Synthesizer" \
      org.opencontainers.image.url="https://github.com/Naveen-Boddepalli/heurix" \
      org.opencontainers.image.source="https://github.com/Naveen-Boddepalli/heurix" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/home/heurix/.local/bin:${PATH}"

# Install git for repo detection & create non-root user
RUN apk add --no-cache git ca-certificates && \
    adduser -D -u 10001 heurix

# Copy wheel from builder and install, with Jinja2 for repositories that have their own templates
COPY --from=builder /app/dist/*.whl /tmp/
RUN pip install --no-cache-dir --no-compile "$(ls /tmp/heurix-*.whl)[templates]" && \
    rm -rf /tmp/*.whl

# Setup workspace mount target
USER heurix
WORKDIR /workspace
RUN hx --version

# Default entrypoint is hx CLI
ENTRYPOINT ["hx"]
CMD ["--help"]
