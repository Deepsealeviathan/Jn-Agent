FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AGENT_HOME=/data \
    AGENT_USAGE_LOG=/data/usage.jsonl \
    AGENT_HOST=0.0.0.0 \
    AGENT_PORT=8010

RUN apk add --no-cache ca-certificates tzdata \
 && addgroup -g 10001 -S agent \
 && adduser -u 10001 -S -G agent -h /app -s /sbin/nologin agent \
 && mkdir -p /app /data \
 && chown -R agent:agent /app /data

WORKDIR /app
COPY agent.py runtime.py server.py ui.html models.json ./

USER agent
VOLUME ["/data"]
EXPOSE 8010

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python3 -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('AGENT_PORT','8010')+'/healthz',timeout=3)"

CMD ["python3", "server.py", "--auto"]
