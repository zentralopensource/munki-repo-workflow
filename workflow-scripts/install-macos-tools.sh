#!/bin/bash
# Install AutoPkg and/or Munki at pinned versions, checked against their
# SHA-256, when missing (hosted runners). A runner that has them (the Mac
# mini, managed at its own pinned versions) keeps what it has: never a
# downgrade with sudo in the middle of a job.
#
#   install-macos-tools.sh autopkg munki
set -euo pipefail

AUTOPKG_VERSION=2.9.0
AUTOPKG_URL=https://github.com/autopkg/autopkg/releases/download/v2.9.0/autopkg-2.9.0.pkg
AUTOPKG_SHA256=b858161c4fe20429127a0429cdf1e6e1e2cca66b1b5ec2f81a2b98933b0a66f2
MUNKI_VERSION=7.3.0.5808
MUNKI_URL=https://github.com/macadmins/munki-builds/releases/download/v7.3.0.5808/munkitools-7.3.0.5808.pkg
MUNKI_SHA256=4ed826bd32811ef54524a10300f66c9af4c9fdd8c243ada146d468485e1bffcc

install_pkg() {  # name url sha256
  local pkg
  pkg="$(mktemp -d)/$1.pkg"
  curl -fsSL --retry 3 -o "$pkg" "$2"
  echo "$3  $pkg" | shasum -a 256 -c -
  sudo installer -pkg "$pkg" -target /
  rm -f "$pkg"
}

for tool in "$@"; do
  case "$tool" in
    autopkg)
      if [ -x /usr/local/bin/autopkg ]; then
        echo "AutoPkg $(/usr/local/bin/autopkg version 2>/dev/null) already installed (pinned: $AUTOPKG_VERSION)"
      else
        install_pkg autopkg "$AUTOPKG_URL" "$AUTOPKG_SHA256"
      fi ;;
    munki)
      if [ -x /usr/local/munki/makepkginfo ]; then
        echo "Munki $(/usr/local/munki/managedsoftwareupdate --version 2>/dev/null) already installed (pinned: $MUNKI_VERSION)"
      else
        install_pkg munki "$MUNKI_URL" "$MUNKI_SHA256"
      fi ;;
    *) echo "unknown tool: $tool" >&2; exit 1 ;;
  esac
done
