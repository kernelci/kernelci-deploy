#!/usr/bin/env bash
# Install the tested Linux x86-64 toolchain for the next GitHub Actions step.
# SPDX-License-Identifier: LGPL-2.1-only
set -euo pipefail

[[ "$(uname -sm)" == "Linux x86_64" ]]
: "${RUNNER_TEMP:?}" "${GITHUB_PATH:?}"
tools="$(mktemp -d "$RUNNER_TEMP/kernelci-helm.XXXXXXXX")"
cd "$tools"

download() {
    local url="$1" file="$2" digest="$3"
    curl --fail --silent --show-error --location --retry 3 --proto '=https' "$url" -o "$file"
    printf '%s  %s\n' "$digest" "$file" | sha256sum --check
}

download https://get.helm.sh/helm-v3.22.1-linux-amd64.tar.gz helm.tgz \
    896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea
tar -xzf helm.tgz --strip-components=1 linux-amd64/helm
download https://dl.k8s.io/release/v1.36.6/bin/linux/amd64/kubectl kubectl \
    29818b6729dc9262b692307470d0558d027725e738be5dd47c760261868a2634
download https://github.com/mikefarah/yq/releases/download/v4.54.3/yq_linux_amd64 yq \
    129534601871538efe0ba4c5e62a34fb1d5f469bcb975c4fddeb467d82974973
chmod +x helm kubectl yq
./helm version --short
./kubectl version --client
./yq --version
printf '%s\n' "$tools" >> "$GITHUB_PATH"
