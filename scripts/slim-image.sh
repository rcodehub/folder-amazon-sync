#!/bin/sh
# Runs once while the Docker image is built (see the Dockerfile), as its last apk step.
#
# Removes Alpine packages that Folder-Amazon-Sync never uses, so the image doesn't carry them
# or their vulnerabilities. apk itself won't remove libraries that python3 or libheif declare as
# dependencies (python3 links every optional module's library), so this deletes each package's
# files and its entry in apk's database, like `apk del` would. What stays is still registered,
# so scanners still check it. Packages that aren't installed are skipped. The package manager
# itself goes last, so the finished image can't install anything.
set -eu

REMOVE="
sqlite-libs readline libncursesw libpanelw ncurses-terminfo-base
libbz2 xz-libs libffi mpdecimal libexpat gdbm python3-ndbm
libheif-dav1d libdav1d
ssl_client musl-utils scanelf
apk-tools libapk alpine-keys
"

db=/lib/apk/db/installed
present=""
for p in $REMOVE; do
    if grep -qx "P:$p" "$db"; then present="$present $p"; fi
done
[ -n "$present" ] || { echo "slim-image: nothing to remove"; exit 0; }

# every file of those packages, from apk's own list (paths without the leading /)
list=$(mktemp)
for p in $present; do
    apk info -qL "$p" | grep -v -e '^$' -e ' contains:$' >> "$list" || true
done
while IFS= read -r f; do
    rm -f "/$f"
done < "$list"
rm -f "$list"

# drop their entries from apk's database (blocks separated by blank lines) and from world
awk -v drop="$present" '
    BEGIN { n = split(drop, a, " "); for (i = 1; i <= n; i++) gone[a[i]] = 1 }
    /^$/  { if (!skip && block != "") printf "%s\n", block; block = ""; skip = 0; next }
          { block = block $0 "\n"; if ($0 ~ /^P:/ && (substr($0, 3) in gone)) skip = 1 }
    END   { if (!skip && block != "") printf "%s\n", block }
' "$db" > "$db.new"
mv "$db.new" "$db"
for p in $present; do
    sed -i "/^$p\$/d" /etc/apk/world
done
rm -rf /etc/apk/keys /var/cache/apk/* /usr/share/apk

echo "slim-image: removed$present"
