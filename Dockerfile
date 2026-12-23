FROM python:3.12-slim-bookworm AS wheels
WORKDIR /build
COPY requirements.lock .
RUN python -m pip wheel --no-cache-dir --wheel-dir=/wheels -r requirements.lock

FROM python:3.12-slim-bookworm
LABEL org.opencontainers.image.source="https://github.com/reem-for-Iraqi/Telyx"
STOPSIGNAL SIGINT
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app TELYX_KEY_FILE=/keys/session.key HOME=/state
WORKDIR /app
COPY requirements.lock .
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    python -m pip install --no-index --no-cache-dir --find-links=/wheels -r requirements.lock && python -m pip check
RUN groupadd --gid 10001 telyx && useradd -M -u 10001 -g telyx -d /state telyx && \
    install -d -m 0700 -o telyx -g telyx /state /keys
COPY config.py main.py login.py prepare.py messages.json messages.en.json ./
COPY database/ database/
COPY managers/ managers/
COPY handlers/ handlers/
COPY utils/ utils/
COPY docker/entrypoint.sh /app/entrypoint.sh
WORKDIR /state
USER 10001:10001
ENTRYPOINT ["sh", "/app/entrypoint.sh"]
CMD ["python", "/app/main.py"]
