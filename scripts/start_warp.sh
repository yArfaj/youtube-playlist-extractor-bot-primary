#!/usr/bin/env bash
# Start Cloudflare WARP (free) on a GitHub runner as a local SOCKS5 proxy on
# 127.0.0.1:40000, for YouTube downloads (services/youtube_download.py).
# Proxy mode leaves the runner's own network untouched. Retries, because a
# single apt mirror hiccup must not cost the user their download.
set -u
for attempt in 1 2 3; do
  {
    curl -fsSL https://pkg.cloudflareclient.com/pubkey.gpg |
      sudo gpg --yes --dearmor --output /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg &&
    echo "deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ $(lsb_release -cs) main" |
      sudo tee /etc/apt/sources.list.d/cloudflare-client.list >/dev/null &&
    # Refresh every list: WARP's dependencies come from Ubuntu's mirrors.
    sudo apt-get update -qq &&
    sudo apt-get install -y -qq --no-install-recommends cloudflare-warp >/dev/null &&
    { warp-cli --accept-tos registration show >/dev/null 2>&1 ||
      warp-cli --accept-tos registration new; } &&
    warp-cli --accept-tos mode proxy &&
    warp-cli --accept-tos connect
  } && exit 0
  echo "WARP attempt $attempt failed; retrying"
  sleep 3
done
exit 1
