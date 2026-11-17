#!/bin/zsh
# Prepare a throwaway work dir for the sparse-cache experiment:
# AutoPkg 3.0.0 from source (no system install), a curl wrapper that logs
# transfers, and prefs pointing CACHE_DIR / MUNKI_REPO into the work dir.
# Requires: uv, git, and experiments/setup.sh already run (prefs + recipe repos).
set -euo pipefail

HERE=${0:A:h}
REPO_ROOT=${HERE:h:h}
W=${WORKDIR:-$HERE/work}
mkdir -p $W/cache $W/reports $W/munki_repo/{pkgs,pkgsinfo,catalogs,manifests,icons}

[[ -d $W/autopkg-3.0.0 ]] || git clone -q --depth 1 --branch v3.0.0 https://github.com/autopkg/autopkg.git $W/autopkg-3.0.0
[[ -d $W/venv ]] || uv venv -q -p 3.12 $W/venv
uv pip install -q -p $W/venv/bin/python appdirs certifi lxml pyyaml xattr pyobjc-core pyobjc-framework-Cocoa

# curl wrapper: log status, bytes and whether a conditional request was sent,
# via curl's %output{} so AutoPkg's parsing of stdout is unaffected (curl >= 8.3).
cat > $W/curl-logged <<EOF
#!/bin/zsh
cond=no; for a in "\$@"; do [[ \$a == If-None-Match:* || \$a == If-Modified-Since:* ]] && cond=yes; done
exec /usr/bin/curl -w "%output{>>$W/curl.log}%{http_code}\t%{size_download}\tcond=\$cond\t%{url_effective}\n" "\$@"
EOF
chmod +x $W/curl-logged

cp $REPO_ROOT/experiments/work/prefs.plist $W/prefs.plist
plutil -replace CACHE_DIR -string "$W/cache" $W/prefs.plist
plutil -replace MUNKI_REPO -string "$W/munki_repo" $W/prefs.plist
plutil -replace CURL_PATH -string "$W/curl-logged" $W/prefs.plist

cat > $W/ap3 <<EOF
#!/bin/zsh
export AUTOPKG_RECIPE_MAP_PATH=$W/recipe_map.json
verb=\$1; shift
exec $W/venv/bin/python -E -s $W/autopkg-3.0.0/Code/autopkg "\$verb" --prefs $W/prefs.plist "\$@"
EOF
chmod +x $W/ap3
$W/ap3 version
