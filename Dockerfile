# alpine:3.25 (3.25.1), pinned by multi-arch index digest. Update both tag and digest together.
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e

# apk upgrade: the digest pin freezes base packages (zlib, musl, ...), security fixes from the
# Alpine repo only arrive with an upgrade at build time. Build with --pull --no-cache.
# heif-thumbnailer + libheif-libde265: HEIC previews on the Conflicts tab (decoding only).
#
# Then everything Folder-Amazon-Sync never uses is removed, so it can't carry vulnerabilities:
# - libraries Alpine's python3 links for modules the app doesn't import (sqlite3, readline,
#   curses, dbm, bz2, lzma, ctypes, decimal's C part, xml/expat), with those extension modules;
# - libheif's AVIF decoder (dav1d): browsers show AVIF themselves, only HEIC is converted;
# - the package manager and tools only needed while building (apk-tools, musl-utils, ...).
# tests/test_image_slim.py keeps the list in step with the app's imports; CI checks the image.
RUN apk upgrade --no-cache \
    && apk add --no-cache python3 tzdata heif-thumbnailer libheif-libde265 \
    && addgroup -S -g 10001 app \
    && adduser -S -D -H -u 10001 -G app -s /sbin/nologin app \
    && mkdir -p /data \
    && chown app:app /data \
    && chmod 700 /data \
    && py="$(python3 -c 'import sys; print(f"/usr/lib/python{sys.version_info[0]}.{sys.version_info[1]}")')" \
    && rm -rf "$py"/sqlite3 "$py"/curses "$py"/dbm "$py"/ctypes "$py"/xml "$py"/ensurepip "$py"/idlelib \
              "$py"/tkinter "$py"/turtledemo "$py"/lib2to3 \
    && rm -f "$py"/lib-dynload/_sqlite3.* "$py"/lib-dynload/readline.* "$py"/lib-dynload/_curses* \
             "$py"/lib-dynload/_dbm.* "$py"/lib-dynload/_gdbm.* "$py"/lib-dynload/_bz2.* \
             "$py"/lib-dynload/_lzma.* "$py"/lib-dynload/_ctypes* "$py"/lib-dynload/_decimal.* \
             "$py"/lib-dynload/pyexpat.* "$py"/lib-dynload/_elementtree.* \
    && apk del --no-cache --force-broken-world \
           python3-ndbm gdbm sqlite-libs readline libncursesw libpanelw ncurses-terminfo-base \
           libbz2 xz-libs libffi mpdecimal libexpat libheif-dav1d libdav1d \
           musl-utils scanelf ssl_client \
    && apk del --no-cache --force-broken-world apk-tools libapk alpine-keys \
    && python3 -c "import ssl, zlib, gzip, zipfile, hashlib, uuid, json, csv, http.server, urllib.request, zoneinfo; zoneinfo.ZoneInfo('America/New_York')"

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
