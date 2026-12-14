FROM python:3.12-slim

# Impor runtime: pure Python, no build step. Bump the tag below to pin a version.
ADD https://github.com/Everett131113/impor-lang/archive/refs/heads/main.tar.gz /tmp/impor.tar.gz
RUN tar -xzf /tmp/impor.tar.gz -C /opt \
 && mv /opt/impor-lang-main /opt/impor \
 && rm /tmp/impor.tar.gz

WORKDIR /app
COPY server.py /app/server.py

ENV IMPOR_ROOT=/opt/impor \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# stdio transport: run with `docker run -i --rm impor-mcp`
ENTRYPOINT ["python", "-u", "/app/server.py"]