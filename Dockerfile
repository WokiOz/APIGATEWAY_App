# syntax=docker/dockerfile:1
FROM python:3.13-slim AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY apigw ./apigw
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=18007 \
    CONFIG_DIR=/code/config \
    CERTS_DIR=/code/certs \
    SECRETS_DIR=/code/secrets \
    FILES_DIR=/code/files \
    CACHE_DIR=/code/cache
COPY --from=build /install /usr/local
# Utilisateur sans privilèges : les dossiers montés (config, certs…) sont en lecture seule ;
# seul /code/cache (volume nommé, créé au bon propriétaire) est en écriture.
RUN groupadd --system --gid 10001 apigw \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin apigw \
 && mkdir -p /code/config /code/certs /code/secrets /code/files /code/cache \
 && chown -R apigw:apigw /code
WORKDIR /code
USER 10001:10001
EXPOSE 18007
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-m", "apigw.healthcheck"]
CMD ["python", "-m", "apigw"]
