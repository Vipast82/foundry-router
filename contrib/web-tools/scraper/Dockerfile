# Botasaurus, for scrapers written for one site and run again and again. Not an MCP server.
#
# Runs as the container's root, which compose.yaml leaves without a single capability, so the
# results in ./scraper/output belong to whoever owns that folder on a default install.
FROM python:3.12-slim-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium xvfb \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
WORKDIR /work
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python"]
