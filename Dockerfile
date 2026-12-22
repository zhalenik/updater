# syntax=docker/dockerfile:1
FROM python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt && pip check \
 && groupadd -g 10251 updater && useradd --uid 10251 --gid 10251 --system --no-create-home --shell /usr/sbin/nologin updater
COPY VERSION manage.py ./
COPY catalog/ ./catalog/
COPY core/ ./core/
COPY templates/ ./templates/
COPY static/ ./static/
COPY legal/ ./legal/
COPY --chmod=755 deploy/entrypoint.sh /entrypoint.sh
# Only ephemeral build keys. Nothing from the deployment is needed for asset fingerprints.
RUN /entrypoint.sh assets && test -s /app/staticfiles/staticfiles.json
ARG REVISION=local
ENV REVISION=$REVISION
USER 10251:10251
EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
CMD ["web"]
