FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py extract_token.py extract_token_remote.py get_token.py ./

RUN mkdir -p /app/data \
    && useradd -r -u 1000 -d /app appuser \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 19090

ENV PROXY_PORT=19090
ENV CDP_URL=http://host.docker.internal:9222

CMD ["python", "server.py"]
