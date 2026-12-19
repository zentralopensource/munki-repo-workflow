#!/bin/zsh
# Shared AutoPkg prefs for the experiments: the fixture overrides, this
# repo's shared processors, and the community recipe repos the fixtures'
# parent recipes come from. Writes experiments/work/prefs.plist; nothing
# outside the work dir is changed except AutoPkg's usual recipe repo clones
# in ~/Library/AutoPkg/RecipeRepos.
set -euo pipefail

HERE=${0:A:h}
ROOT=${HERE:h}
W=$HERE/work
P=$W/prefs.plist
mkdir -p $W

plutil -create xml1 $P
plutil -insert MUNKI_REPO -string "$W/munki_repo" $P
plutil -insert FAIL_RECIPES_WITHOUT_TRUST_INFO -bool true $P
plutil -insert RECIPE_OVERRIDE_DIRS -array $P
plutil -insert RECIPE_OVERRIDE_DIRS.0 -string "$HERE/fixtures/RecipeOverrides" $P
plutil -insert RECIPE_SEARCH_DIRS -array $P
plutil -insert RECIPE_SEARCH_DIRS.0 -string "$ROOT/src/munki_repo_workflow/autopkg_recipes" $P
plutil -insert RECIPE_SEARCH_DIRS.1 -string "$HERE/s3-uploader/recipes" $P

# Parent recipes of the fixtures (dockutil, AppCleaner, Shottr). repo-add
# clones or updates them; offline it fails and leaves them out of the search
# path, so existing clones are added explicitly afterwards.
REPOS=(jessepeterson-recipes jleggat-recipes haircut-recipes)
autopkg repo-add --prefs $P $REPOS || echo "repo-add failed (offline?), using existing clones"
i=$(plutil -extract RECIPE_SEARCH_DIRS raw $P)
for r in $REPOS; do
  d=~/Library/AutoPkg/RecipeRepos/com.github.autopkg.$r
  if [[ -d $d ]] && ! plutil -p $P | grep -q "\"$d\""; then
    plutil -insert RECIPE_SEARCH_DIRS.$i -string $d $P
    i=$((i + 1))
  fi
done
for r in $HERE/fixtures/RecipeOverrides/*.recipe; do
  autopkg verify-trust-info --prefs $P ${r:t:r}
done
