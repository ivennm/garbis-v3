#!/usr/bin/env bash
# Puts a GitHub (draft) release's app installers in data/updates/, where the installed apps update from
# (GET /updates/..., see main.py and app/src/main/updater.ts). Run it once the "Build installers" run for
# that tag is done:
#
#   tools/pull_release.sh v0.2.0
#
# Needs the GitHub CLI, logged in as you (the releases are drafts): sudo apt install gh && gh auth login
# Windows apps pick it up within a few hours (or at their next launch); Macs get a "Garbis update" notice.
set -euo pipefail

tag=${1:?usage: tools/pull_release.sh v0.2.0}
cd "$(dirname "$0")/.."
repo=$(git remote get-url origin | sed -E 's#.*github\.com[:/]##; s#\.git$##')
dest=${GARBIS_DATA_DIR:-data}/updates
mkdir -p "$dest"

tmp=$(mktemp -d "$dest/.incoming.XXXXXX")
trap 'rm -rf "$tmp"' EXIT

gh release download "$tag" --repo "$repo" --dir "$tmp" \
  --pattern '*.exe' --pattern '*.dmg' --pattern '*.zip' --pattern '*.blockmap' --pattern 'latest*.yml'

version=${tag#v}
found=0
for yml in latest.yml latest-mac.yml; do
  if [[ ! -f "$tmp/$yml" ]]; then
    echo "note: $tag has no $yml (that platform won't be offered this update)"
    continue
  fi
  if ! grep -q "^version: $version\$" "$tmp/$yml"; then
    echo "error: $yml in $tag isn't version $version" >&2
    exit 1
  fi
  found=1
done
[[ $found == 1 ]] || { echo "error: $tag has no latest.yml or latest-mac.yml (built before updates existed?)" >&2; exit 1; }

# Installers first, version files last: an app never sees a version whose installer isn't there yet.
# Old installers go; old .blockmap files stay (small, and they let Windows download only what changed).
find "$dest" -maxdepth 1 -type f \( -name '*.exe' -o -name '*.dmg' -o -name '*.zip' \) \
  ! -name "*$version*" -delete
for f in "$tmp"/*; do
  case $f in */latest*.yml) ;; *) mv -f "$f" "$dest/" ;; esac
done
mv -f "$tmp"/latest*.yml "$dest/"

echo "Garbis $version is now on the update server:"
ls -lh "$dest" | tail -n +2
