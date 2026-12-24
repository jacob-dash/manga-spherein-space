# manga.spherein.space in the sphere k3s cluster (sphere-server/k8s/apps/manga). Data in PostgreSQL (sphere_pg.py).
# Build: bash scripts/apply-manga.sh in sphere-server/k8s. Only the files listed below go into the image.
# The base is pinned by digest (checked current on 2026-12-10). It gets Debian and Python security fixes only when
# the digest is moved: look it up about monthly (Docker Hub, tag 3.13-slim-trixie, or `buildah pull` + inspect).
FROM docker.io/library/python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1     SPHERE_LOG_STDOUT=1 MANGAVIEWER_BIND=0.0.0.0 MANGAVIEWER_DATA=/data
WORKDIR /app
COPY requirements.txt ./
RUN pip install --require-hashes --only-binary=:all: -r requirements.txt && rm -rf /root/.cache
COPY server.py sphere_auth.py sphere_errors.py sphere_kit.py sphere_pg.py sphere_search.py search_model.bin ./
COPY web ./web
RUN python -m compileall -q /app
USER 10001:10001
EXPOSE 8799
CMD ["python", "server.py"]
# Build identity for /healthz (scripts/build.sh in sphere-server/k8s passes it). It changes with every build, so it
# comes last and busts no cached layer.
ARG SPHERE_BUILD
ENV SPHERE_BUILD=$SPHERE_BUILD
