#!/bin/sh
set -eu
umask 077
cd /app
case "$1" in
  assets)
    umask 022
    export SECRET_KEY="$(python -c 'import secrets;print(secrets.token_urlsafe(64))')"
    export VAULT_KEY="$(python -c 'from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())')"
    export POSTGRES_HOST=unused PARSER_URL=http://unused
    exec python manage.py collectstatic --noinput -v 0 ;;
  web)
    python manage.py migrate --noinput
    exec gunicorn core.wsgi:application --bind 0.0.0.0:8000 --workers 2 --threads 3 --timeout 95 \
        --graceful-timeout 35 --keep-alive 5 --max-requests 1500 --max-requests-jitter 200 \
        --worker-tmp-dir /tmp --error-logfile - --log-level warning ;;
  worker) exec python manage.py process ;;
  mail) exec python manage.py process --mail ;;
  parser) exec python -B -m catalog.server ;;
  health)
    exec python -c 'import urllib.request as u; r=u.Request("http://127.0.0.1:8000/health/",headers={"Host":"updater.zhvakin.space","X-Forwarded-Proto":"https"}); assert u.urlopen(r,timeout=4).status==200' ;;
  *) exec "$@" ;;
esac
