# Secret Santa, with the email question relay. Standard library only, so there's nothing to install.
FROM python:3.13-alpine
LABEL app=secret-santa \
      org.opencontainers.image.source=https://github.com/superdupa11/secret-santa \
      org.opencontainers.image.description="Secret Santa draw with anonymous email questions and wish lists"

# Time zones, so TZ works: wish list reminders only go out during the local day.
RUN apk add --no-cache tzdata

WORKDIR /app
COPY app.py santa.py mailer.py relay.py store.py index.html ./

# 99:100 is nobody:users, the owner Unraid gives app data. A named volume at /data takes this
# folder's owner; a host folder mounted there needs chown 99:100 first.
RUN mkdir -p /data && chown 99:100 /data
USER 99:100

ENV HOST=0.0.0.0 \
    PORT=8765 \
    DATA_DIR=/data \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
VOLUME /data
EXPOSE 8765

HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8765'), timeout=4)"

CMD ["python", "app.py"]
