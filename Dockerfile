FROM postgres:16-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-psycopg2 python3-aiohttp \
    && rm -rf /var/lib/apt/lists/*

RUN groupmod -g 1000 postgres \
    && usermod -u 1000 -g postgres postgres \
    && chown -R postgres:postgres /var/lib/postgresql /var/run/postgresql

ENV PGHOST=/var/run/postgresql \
    PGUSER=postgres \
    PGDATABASE=portrun \
    PGDATA=/var/lib/postgresql/data/cluster \
    PORT=8080 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY server.py world.json neon.json polar.json ./
COPY entrypoint.sh /usr/local/bin/start-game

USER postgres
EXPOSE 8080
STOPSIGNAL SIGTERM
ENTRYPOINT ["/bin/bash", "/usr/local/bin/start-game"]
