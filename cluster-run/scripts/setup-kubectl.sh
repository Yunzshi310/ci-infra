#!/usr/bin/env bash
set -eo pipefail

echo "::group::Check kubectl and install if needed"
# Prefer /opt/bin/kubectl, preinstalled by the cluster and mounted via hostPath.
if [ -x /opt/bin/kubectl ]; then
  export PATH="/opt/bin:$PATH"
  echo "/opt/bin" >> "$GITHUB_PATH"
  echo "✓ kubectl is available via hostPath: /opt/bin/kubectl"
  kubectl version --client 2>/dev/null || true
elif command -v kubectl >/dev/null 2>&1; then
  echo "✓ kubectl is already installed; skipping installation: $(command -v kubectl)"
else
  echo "kubectl not found; downloading and installing"
  stable_version="$(curl -L -s --connect-timeout 5 --max-time 15 https://dl.k8s.io/release/stable.txt 2>/dev/null || echo 'v1.31.0')"
  official_url="https://dl.k8s.io/release/${stable_version}/bin/linux/amd64/kubectl"
  echo "Downloading version ${stable_version} from ${official_url}"
  download_ok=false
  for attempt in 1 2 3; do
    echo "Attempt #${attempt}..."
    if curl --fail -L --connect-timeout 10 --max-time 120 --retry 2 -o /tmp/kubectl "${official_url}"; then
      download_ok=true
      break
    fi
    echo "Download failed; retrying in 5s..."
    sleep 5
  done
  if [ "$download_ok" != "true" ]; then
    echo "::error::kubectl download failed after 3 retries"
    exit 1
  fi
  # Verify that the download is an ELF binary, not an HTML error page.
  if ! file /tmp/kubectl | grep -q ELF; then
    echo "::error::Downloaded file is not a valid ELF binary"
    file /tmp/kubectl
    head -c 200 /tmp/kubectl
    exit 1
  fi
  chmod +x /tmp/kubectl
  if install -m 0755 /tmp/kubectl /usr/local/bin/kubectl 2>/dev/null; then
    echo "✓ Installed to /usr/local/bin/kubectl"
  else
    mkdir -p "$HOME/.local/bin"
    mv /tmp/kubectl "$HOME/.local/bin/kubectl"
    echo "$HOME/.local/bin" >> "$GITHUB_PATH"
    export PATH="$HOME/.local/bin:$PATH"
    echo "✓ /usr/local/bin is not writable; installed to $HOME/.local/bin/kubectl and added to GITHUB_PATH"
  fi
fi
echo "--- kubectl version (client) ---"
kubectl version --client 2>&1 || true
echo "--- kubectl version (server) ---"
timeout --signal=KILL 10s kubectl version 2>&1 || echo "(server version unavailable)"
echo "::endgroup::"
