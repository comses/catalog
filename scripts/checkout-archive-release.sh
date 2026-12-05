#!/usr/bin/env bash
# Run from the canonical host repository; the installed copy survives release checkouts.
set -euo pipefail
floor_ref=refs/catalog/archive-floor
main_ref=refs/remotes/origin/main

if [[ ${1:-} == --install ]]; then
    floor=${2:?approved full archive revision required}
    [[ $floor =~ ^[0-9a-f]{40}$ ]]
    git merge-base --is-ancestor "$floor" "$main_ref"
    git cat-file -e "$floor:catalog/archive_urls.py"

    dest="$HOME/.local/bin/catalog-checkout-archive"
    mkdir -p "$(dirname "$dest")"
    staged=$(mktemp "$dest.XXXXXX")
    trap 'rm -f "$staged"' EXIT
    install -m 0755 "$0" "$staged"
    if [[ $(git rev-parse --verify -q "$floor_ref") != "$floor" ]]; then
        # Create only. A different existing floor must survive any installation attempt.
        git update-ref "$floor_ref" "$floor" ""
    fi
    mv -T "$staged" "$dest"
    exit 0
fi

revision=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["catalog_revision"])' "${1:?release manifest required}")
git fetch origin "+refs/heads/main:$main_ref"
if ! [[ "$revision" =~ ^[0-9a-f]{40}$ ]] ||
    ! git merge-base --is-ancestor "$floor_ref" "$revision" ||
    ! git merge-base --is-ancestor "$revision" "$main_ref" ||
    ! git cat-file -e "$revision:catalog/archive_urls.py"; then
    echo "Refusing release outside the configured archive history on origin/main" >&2
    exit 1
fi
exec git checkout --detach "$revision"
