#!/usr/bin/env bash
# Check every licence text the repository ships under deploy/third-party-licences/
# inside each built release image given. In every image the copy must be a
# regular file, not a symlink, owned 0:0 with mode 0444, under folders that are
# 0:0 0755 and not symlinks, and byte-identical to the tracked text when read as
# the image's default user. Each failed check prints one line naming the image,
# the path and the property.
#
# Usage: bash scripts/cicd/check_shipped_licences.sh IMAGE [IMAGE...]
# An empty IMAGE stands for a registry the run did not push and is passed over;
# every other IMAGE is checked, and at least one must be given.
# Exit: 0 every text checked in every image; 1 a check failed; 2 usage. A docker
# failure exits with docker's own status.
set -euo pipefail
# cd prints the folder it finds through CDPATH, which would corrupt repo_root.
unset CDPATH

images=()
for arg in "$@"; do
    if [ -n "$arg" ]; then
        images+=("$arg")
    fi
done
if [ "${#images[@]}" -eq 0 ]; then
    echo "usage: bash $0 IMAGE [IMAGE...] (no image given)" >&2
    exit 2
fi
repo_root=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
licences=deploy/third-party-licences
dest=/usr/share/doc/elspeth/third-party

# Runs inside the image under its /bin/sh, as the image's default user.
check_licence=$(
    cat <<'SH'
set -eu
f=$1
want=$2
image=$3
fail() { printf 'licence check: %s: %s: %s\n' "$image" "$1" "$2" >&2; exit 1; }
folder() {
    test ! -L "$1" || fail "$1" "folder is a symlink"
    test -d "$1" || { test -e "$1" && fail "$1" "not a folder"; } || fail "$1" "folder is absent"
}
# Folders first, from the top down, so a failure names the folder that
# causes it rather than reporting the text as absent.
for dir in /usr /usr/share /usr/share/doc; do
    folder "$dir"
    test -x "$dir" || fail "$dir" "folder is not searchable by the runtime user"
done
dir=/usr/share/doc
rest=${f#/usr/share/doc/}
rest=${rest%/*}
set -f
IFS=/
for part in $rest; do
    dir=$dir/$part
    folder "$dir"
    found=$(stat -c '%u:%g:%a' "$dir")
    test "$found" = "0:0:755" || fail "$dir" "folder is $found, expected 0:0:755"
done
test -e "$f" || test -L "$f" || fail "$f" "absent"
test ! -L "$f" || fail "$f" "a symlink, expected a regular file"
test -f "$f" || fail "$f" "not a regular file"
found=$(stat -c '%u:%g:%a' "$f")
case $found in
    0:0:444) ;;
    0:0:*) fail "$f" "mode ${found##*:}, expected 444" ;;
    *) fail "$f" "owner ${found%:*}, expected 0:0" ;;
esac
actual=$(sha256sum "$f") || fail "$f" "unreadable by the runtime user"
# GNU sha256sum prefixes the digest with a backslash when it escapes a name.
actual=${actual#\\}
actual=${actual%% *}
test "$actual" = "$want" || fail "$f" "sha256 $actual, expected $want"
SH
)

cd -- "$repo_root"
if [ ! -d "$licences" ] || [ -L "$licences" ]; then
    echo "licence check: $licences is not a folder in the checkout" >&2
    exit 1
fi

# Names are read one per line below and passed to docker as text, so refuse
# any name with a byte outside printable ASCII (a newline would split a name;
# invalid UTF-8 may not survive the trip). The C locale makes the range a byte
# range. Command substitution under set -e stops here if find fails.
odd_names=$(LC_ALL=C find "$licences" -name '*[! -~]*' -printf x)
if [ -n "$odd_names" ]; then
    echo "licence check: a name under $licences holds a byte outside printable ASCII" >&2
    exit 1
fi
listing=$(find "$licences" ! -type d | LC_ALL=C sort)

# Check the whole checkout before any image.
sources=()
digests=()
while IFS= read -r src; do
    [ -n "$src" ] || continue
    if [ -L "$src" ] || [ ! -f "$src" ]; then
        echo "licence check: $src: not a regular file in the checkout" >&2
        exit 1
    fi
    want=$(sha256sum <"$src")
    sources+=("$src")
    digests+=("${want%% *}")
done <<<"$listing"
if [ "${#sources[@]}" -eq 0 ]; then
    echo "licence check: no licence text was checked under $licences" >&2
    exit 1
fi

for image in "${images[@]}"; do
    for i in "${!sources[@]}"; do
        src=${sources[$i]}
        echo "Checking $src in $image" >&2
        docker run --rm --read-only --network none --entrypoint /bin/sh "$image" \
            -c "$check_licence" sh "$dest/${src#"$licences"/}" "${digests[$i]}" "$image"
    done
    python3 -m scripts.cicd.native_notices.check "$image"
    # One line per image checked, so the log shows which images were covered.
    echo "Checked ${#sources[@]} licence text(s) in $image" >&2
done
