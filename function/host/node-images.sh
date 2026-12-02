#!/usr/bin/env bash
# Makes the kubelet of the function cluster list every image of the machine in node.status.images. Without it the kubelet
# lists the 50 largest and drops the rest, and the function worker decides which runtime a machine has from that list
# (titan-ops features/ovc-function/design.md#runtimes): a runtime image of 0.8 MiB is the first to fall off, and the runtime
# is then reported NotFound while its image is on the machine.
#
# The setting is a KubeletConfiguration drop-in, which k3s merges into the kubelet's own configuration. A kubelet reads it
# when it starts, so a k3s that is running is restarted (measured on the dev host: the containers keep running, the worker
# pod does not restart). The script then asks the kubelet itself (its configz endpoint, through the API server) until it
# reports nodeStatusMaxImages -1: a Ready node can be a stale Ready, so Ready proves nothing about the new kubelet. When the
# kubelet does not report it in time, or the restart fails, the old drop-in is put back (or the new one removed), k3s is
# started again, and the script exits 1 (an old file that already said the same is removed, not put back). The calls to k3s are
# bounded one by one: a request timeout on kubectl, `timeout 300` on the restart (the loop adds up the calls). A restart that
# hits the 300 s leaves k3s `activating` (the systemd job is not cancelled): the script rolls back and exits 1 anyway; check
# `systemctl is-active k3s` and run it again.
# `sudo bash function/host/node-images.sh` on a host that is already installed; install.sh runs it before k3s first starts.
# Last line: NODE_IMAGES_RESULT=CHANGED (written; k3s restarted and the kubelet reports the setting, if k3s ran) or ALREADY
# (the file is right and, if k3s runs, the kubelet reports the setting).
# Test hooks: KUBELET_DROPIN_DIR (the drop-in directory), NODE_IMAGES_NO_SYSTEMD=1 (never touch k3s), NODE_IMAGES_SKIP_ROOT_CHECK=1
# (the root check only), NODE_IMAGES_WAIT_TRIES and NODE_IMAGES_WAIT_SLEEP (how long to wait for the kubelet).
set -euo pipefail

dir=${KUBELET_DROPIN_DIR:-/var/lib/rancher/k3s/agent/etc/kubelet.conf.d}
file=$dir/90-titan-node-images.conf
want='apiVersion: kubelet.config.k8s.io/v1beta1
kind: KubeletConfiguration
nodeStatusMaxImages: -1'
kubeconfig=/etc/rancher/k3s/k3s.yaml
tries=${NODE_IMAGES_WAIT_TRIES:-120}
nap=${NODE_IMAGES_WAIT_SLEEP:-2}

if [ -z "${NODE_IMAGES_SKIP_ROOT_CHECK:-}" ] && [ "$(id -u)" -ne 0 ]; then
  echo "run it as root: sudo bash $0" >&2
  exit 1
fi

# Running means active, activating or reloading: `is-active` is not zero while the unit is activating (k3s waits for READY with no
# start timeout), and a kubelet that is still starting may already have read its configuration. A failed or stopping k3s is not
# running here: install.sh starts it itself, and a restart of a failed unit would abort the repair of a broken k3s. (A k3s that
# crash-loops under Restart=always reports `activating`, so it counts as running: the restart fails, the script rolls back (it waits
# for the kubelet only when the restart itself succeeded) and exits 1.) A k3s that is not running is not started and not checked:
# the k3s that starts later reads the file, and the last line is CHANGED, which then means the file is written.
k3s_running() {
  [ -z "${NODE_IMAGES_NO_SYSTEMD:-}" ] || return 1
  case "$(systemctl is-active k3s 2>/dev/null || true)" in
    active|activating|reloading) return 0 ;;
  esac
  return 1
}
kubelet_has_it() {
  local node
  node=$(k3s kubectl --kubeconfig "$kubeconfig" --request-timeout=10s get node -o jsonpath='{.items[0].metadata.name}' 2>/dev/null) || return 1
  [ -n "$node" ] || return 1
  local configz
  # Captured, not piped into `grep -q`: under pipefail a grep that exits at the first match can make the pipeline fail (SIGPIPE).
  configz=$(k3s kubectl --kubeconfig "$kubeconfig" --request-timeout=10s get --raw "/api/v1/nodes/$node/proxy/configz" 2>/dev/null) || return 1
  grep -q '"nodeStatusMaxImages":-1[,}]' <<<"$configz"
}

mkdir -p "$dir"
running=0
if k3s_running; then running=1; fi
if [ -f "$file" ] && [ "$(cat "$file")" = "$want" ] && { [ "$running" = 0 ] || kubelet_has_it; }; then
  echo "NODE_IMAGES_RESULT=ALREADY"
  exit 0
fi

had=0
backup=$(mktemp)
new=""
trap 'rm -f "$backup" "$new"' EXIT
if [ -f "$file" ]; then cp "$file" "$backup"; had=1; fi
new=$(mktemp "$dir/.90-titan-node-images.XXXXXX")
printf '%s\n' "$want" > "$new"
chmod 0644 "$new"
mv -f "$new" "$file"

if [ "$running" = 1 ]; then
  ok=1
  timeout 300 systemctl restart k3s || ok=0
  if [ "$ok" = 1 ]; then
    ok=0
    for _ in $(seq 1 "$tries"); do
      if kubelet_has_it; then ok=1; break; fi
      sleep "$nap"
    done
  fi
  if [ "$ok" = 0 ]; then
    echo "ERROR: k3s did not restart, or its kubelet does not report nodeStatusMaxImages -1: the old drop-in is put back and k3s is started again" >&2
    # An old file that says something else goes back; a file that already said this (and did not work) is not kept.
    if [ "$had" = 1 ] && [ "$(cat "$backup")" != "$want" ]; then cp "$backup" "$file"; else rm -f "$file"; fi
    timeout 300 systemctl restart k3s || true
    exit 1
  fi
fi
echo "NODE_IMAGES_RESULT=CHANGED"
