#!/usr/bin/env bash
# Wochenlauf der CI: letztes Release vX.Y.Z auschecken und dessen Dockerfile
# auf das Basisabbild von main heben. Schreibt die Abbild-Tags (:X.Y.Z, :X.Y)
# nach $GITHUB_OUTPUT; ohne Release bleibt die Ausgabe leer.
set -euo pipefail

name="ghcr.io/${GITHUB_REPOSITORY_OWNER,,}/rtsp2jpeg"
tag="$(git tag --list 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 || true)"
if [[ -z "$tag" ]]; then
    echo "Kein Release-Tag vX.Y.Z gefunden, nichts neu zu bauen."
    exit 0
fi

basis_main="$(grep -m 1 '^FROM ' Dockerfile)"
git checkout --quiet --detach "refs/tags/$tag"
basis_release="$(grep -m 1 '^FROM ' Dockerfile)"

# Nur der Digest darf sich unterscheiden: Ein Sprung auf eine andere
# Python-Linie gehoert in ein neues Release.
if [[ "${basis_main%@*}" == "${basis_release%@*}" ]]; then
    awk -v neu="$basis_main" '!fertig && /^FROM / { print neu; fertig = 1; next } { print }' \
        Dockerfile > Dockerfile.neu
    mv Dockerfile.neu Dockerfile
else
    echo "::warning::$tag nutzt ${basis_release%@*}, main ${basis_main%@*}: Basisabbild bleibt, neues Release noetig."
fi

version="${tag#v}"
{
    echo "tags<<ENDE"
    echo "$name:$version"
    echo "$name:${version%.*}"
    echo "ENDE"
} >> "$GITHUB_OUTPUT"
