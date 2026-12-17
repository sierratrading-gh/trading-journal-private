# Standalone container image for the Sierra Chart `.scid` & `TradeActivityLogs` providers.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --gid 1001 provider && \
    useradd --uid 1001 --gid provider --shell /bin/sh --create-home provider

WORKDIR /opt/sierrachart-provider

COPY pyproject.toml README.md /opt/sierrachart-provider/
COPY src /opt/sierrachart-provider/src

RUN pip install --no-cache-dir ".[fast]" && \
    mkdir -p /data/sierrachart /data/sierrachart-activity /data/state && \
    chown -R provider:provider /opt/sierrachart-provider /data

USER provider

CMD ["python3", "-m", "sierrachart_provider.market_data_daemon", "--help"]
