FROM python:3.13-slim

LABEL org.opencontainers.image.title="SNS Urgências" \
      org.opencontainers.image.description="Daily email briefing of which SNS emergency departments are open, restricted or closed" \
      org.opencontainers.image.source="https://github.com/xhico/SNSUrgencias" \
      org.opencontainers.image.licenses="MIT" \
      maintainer="xhico"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Lisbon \
    SNS_STATE_DIR=/data

WORKDIR /app

# Nothing to install: the project is standard library only, which is why
# there is no requirements.txt and no pip step here.
COPY *.py ./

# Run unprivileged; /data is the only path that needs to be writable.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin sns \
    && mkdir -p /data \
    && chown -R sns:sns /data /app
USER sns

VOLUME ["/data"]

# The idle loop touches the heartbeat every 15 minutes while it waits for the
# next briefing, so a stale file means the loop has stalled or died, not
# merely that it is between briefings.
HEALTHCHECK --interval=10m --timeout=10s --start-period=5m --retries=3 \
    CMD python3 -c "import os,sys,time; p=os.environ.get('SNS_STATE_DIR','/data')+'/heartbeat'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p) < 3*3600 else 1)"

ENTRYPOINT ["python3", "SNSUrgencias.py"]
