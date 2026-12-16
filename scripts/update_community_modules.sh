#!/usr/bin/env bash
# Regenerates src/odoo_liberate/community_modules/<version>.txt: every module shipped with
# Odoo Community (odoo/odoo addons + odoo/addons, plus odoo/design-themes, which the official
# Docker image also ships). Needs an authenticated `gh` CLI.
# Usage: scripts/update_community_modules.sh 17.0 18.0 19.0
set -euo pipefail
dest="$(cd "$(dirname "$0")/.." && pwd)/src/odoo_liberate/community_modules"
mkdir -p "$dest"
subtree() { gh api "repos/$1/git/trees/$2" --jq ".tree[] | select(.path==\"$3\") | .sha"; }
dirs() { gh api "repos/$1/git/trees/$2" --jq '.tree[] | select(.type=="tree") | .path'; }
for v in "$@"; do
  odoo_sha=$(gh api "repos/odoo/odoo/commits/$v" --jq .sha)
  themes_sha=$(gh api "repos/odoo/design-themes/commits/$v" --jq .sha)
  {
    echo "# Odoo Community $v modules: odoo/odoo@$odoo_sha + odoo/design-themes@$themes_sha"
    {
      dirs odoo/odoo "$(subtree odoo/odoo "$odoo_sha" addons)"
      dirs odoo/odoo "$(subtree odoo/odoo "$(subtree odoo/odoo "$odoo_sha" odoo)" addons)"
      dirs odoo/design-themes "$themes_sha"
    } | sort -u
  } > "$dest/$v.txt"
  echo "$v: $(grep -vc '^#' "$dest/$v.txt") modules"
done
