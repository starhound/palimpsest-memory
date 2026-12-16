#!/bin/sh
# Run only the disposable Linux two-UID fixture. No user/group creation.
set -eu
: "${PALIMPSEST_REVIEW_PY_ROOT:?Provide a relocatable Python root (bin/python3 and lib)}"
: "${PALIMPSEST_REVIEW_PLAYWRIGHT_PATH:?Provide a Playwright site-packages directory for that interpreter}"
repo=$(pwd -P)
work=$(mktemp -d "$repo/.review-isolation-XXXXXXXX")
trap 'rmdir "$work"' EXIT HUP INT TERM
sudo -n /usr/bin/unshare --mount --net --pid --fork --kill-child --propagation private /bin/sh -eu -c '
    repo=$1; root=$2; py=$3; pw=$4
    ip link set lo up
    mount -t tmpfs -o mode=0755 tmpfs "$root"
    for d in usr etc etc/fonts etc/ssl opt opt/google opt/google/chrome dev proc tmp app rt pw; do
        mkdir -p "$root/$d"
    done
    chmod 1777 "$root/tmp"
    ln -s usr/bin "$root/bin"
    ln -s usr/lib "$root/lib"
    ln -s usr/lib64 "$root/lib64"
    for d in /usr /etc/fonts /etc/ssl /opt/google/chrome; do
        mount --bind "$d" "$root$d"
        mount -o remount,bind,ro "$root$d"
    done
    mount -t proc proc "$root/proc"
    mount -t tmpfs -o mode=0755 tmpfs "$root/dev"
    for d in null zero random urandom; do
        touch "$root/dev/$d"; mount --bind "/dev/$d" "$root/dev/$d"
    done
    ln -s /proc/self/fd "$root/dev/fd"
    mkdir -m 1777 "$root/dev/shm"
    mount --bind "$repo" "$root/app"; mount -o remount,bind,ro "$root/app"
    mount --bind "$py" "$root/rt"; mount -o remount,bind,ro "$root/rt"
    mount --bind "$pw" "$root/pw"; mount -o remount,bind,ro "$root/pw"
    exec chroot "$root" /usr/bin/env -i PATH=/usr/bin:/bin PYTHONPATH=/app \
        PYTHONDONTWRITEBYTECODE=1 PALIMPSEST_DISPOSABLE_NAMESPACE=1 \
        /bin/sh -c "cd /app && exec /rt/bin/python3 -m tests.protected_review_dashboard_isolated run"
' _ "$repo" "$work" "$PALIMPSEST_REVIEW_PY_ROOT" "$PALIMPSEST_REVIEW_PLAYWRIGHT_PATH"
