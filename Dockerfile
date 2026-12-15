# alpine:3.24, pinned by multi-arch index digest. Update both tag and digest together.
FROM alpine:3.24@sha256:3f4d6b32e26703c6082839234f43769d5046b3ac7c910033911d1e71d8cd630a

# apk upgrade: the digest pin freezes base packages (zlib, musl, ...), security fixes from the
# Alpine repo only arrive with an upgrade at build time. Build with --pull --no-cache.
# heif-thumbnailer + libheif-libde265: HEIC previews on the Conflicts tab (decoding only).
RUN apk upgrade --no-cache \
    && apk add --no-cache python3 tzdata \
    && apk add --no-cache heif-thumbnailer libheif-libde265 \
    && addgroup -S -g 10001 app \
    && adduser -S -D -H -u 10001 -G app -s /sbin/nologin app \
    && mkdir -p /data \
    && chown app:app /data \
    && chmod 700 /data

WORKDIR /app
COPY VERSION CHANGELOG.md src/folder_sync.py src/dashboard.py entrypoint.sh ./
# static/ holds the dashboard page and the vendored @ui-sdk/web browser bundle (Apache-2.0)
COPY src/static ./static
RUN chmod 0755 entrypoint.sh && chmod 0644 VERSION folder_sync.py dashboard.py \
    && chmod -R a+rX,go-w static

ENV STATE_DIR=/data \
    SOURCE_DIR=/photos \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER 10001:10001
VOLUME ["/data"]
# Mount the folder to back up at /photos (read/write for two-way sync; read-only works for one-way backup)
# Dashboard (DASHBOARD=false turns it off; DASHBOARD_PORT changes the port)
EXPOSE 8080

# Only meaningful with the dashboard; with DASHBOARD=false or RUN_ONCE=true it reports healthy.
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python3", "-c", "import os,sys,urllib.request as u;d=os.environ.get('DASHBOARD','true').lower();o=os.environ.get('RUN_ONCE','false').lower();sys.exit(0) if d in ('0','false','no','off') or o in ('1','true','yes') else u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:%s/healthz'%os.environ.get('DASHBOARD_PORT','8080'),timeout=4)"]

ENTRYPOINT ["./entrypoint.sh"]
