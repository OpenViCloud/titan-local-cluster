#!/usr/bin/env bash
# Makes the kubelet of the function cluster list every image of the machine in node.status.images. Without it the kubelet
# lists the 50 largest and drops the rest, and the function worker decides which runtime a machine has from that list
# (titan-ops features/ovc-function/design.md#runtimes): a runtime image of 0.8 MiB is the first to fall off, and the runtime
# is then reported NotFound while its image is on the machine.
#
# The setting is a KubeletConfiguration drop-in, which k3s merges into the kubelet's own configuration. A kubelet reads it
# when it starts, so a k3s that is running is restarted (its containers keep running: KillMode=process).
# `sudo bash function/host/node-images.sh` on a host that is already installed; install.sh runs it before k3s first starts.
# Last line: NODE_IMAGES_RESULT=CHANGED (written, k3s restarted if it ran) or ALREADY.
# KUBELET_DROPIN_DIR and NODE_IMAGES_NO_SYSTEMD=1 point it at a scratch directory with no root and no k3s, for the test.
set -euo pipefail

dir=${KUBELET_DROPIN_DIR:-/var/lib/rancher/k3s/agent/etc/kubelet.conf.d}
file=$dir/90-titan-node-images.conf
want='apiVersion: kubelet.config.k8s.io/v1beta1
kind: KubeletConfiguration
nodeStatusMaxImages: -1'

if [ -z "${NODE_IMAGES_NO_SYSTEMD:-}" ] && [ "$(id -u)" -ne 0 ]; then
  echo "run it as root: sudo bash $0" >&2
  exit 1
fi

mkdir -p "$dir"
if [ -f "$file" ] && [ "$(cat "$file")" = "$want" ]; then
  echo "NODE_IMAGES_RESULT=ALREADY"
  exit 0
fi
printf '%s\n' "$want" > "$file"
if [ -z "${NODE_IMAGES_NO_SYSTEMD:-}" ] && systemctl is-active --quiet k3s; then
  systemctl restart k3s
  for _ in $(seq 1 120); do
    k3s kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml get node -o name 2>/dev/null | grep -q node/ && break
    sleep 2
  done
  k3s kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml wait --for=condition=Ready node --all --timeout=300s
fi
echo "NODE_IMAGES_RESULT=CHANGED"
