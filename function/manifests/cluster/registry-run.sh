#!/bin/sh
# The registry's process (registry.yaml): free the room of deleted images, serve until GC_AT (seconds after 00:00 UTC),
# and again, every day. The API only takes a manifest off: its blobs go by `registry garbage-collect`, which may delete a
# blob a push is writing, so it runs only while nothing is served
# (titan-ops features/ovc-function/design.md#code-storage). A push cut by the stop fails and can be sent again.
set -u
root=${RUN_ROOT:-/var/lib/registry}/docker/registry/v2/repositories/fn
config=${RUN_CONFIG:-/etc/docker/registry/config.yml}
server=""
stopping=""
trap 'stopping=1; [ -z "$server" ] || kill -TERM "$server" 2>/dev/null' TERM INT

free_room() {
  # A function's repository (fn/<tenant>/<function>) with no manifest, its last one deleted or its push never ended: the
  # API keeps its directory and the catalog its name. A runtime's repository is never touched.
  removed=0
  for repository in "$root"/*/*/; do
    [ -d "$repository" ] || continue
    [ -z "$(find "$repository" -path '*/_manifests/revisions/*' -name link)" ] || continue
    rm -rf "$repository" && removed=$((removed + 1))
  done
  for tenant in "$root"/*/; do rmdir "$tenant" 2>/dev/null; done
  echo "registry-run: $removed empty function repositories removed"
  if output=$(registry garbage-collect "$config" 2>&1); then
    echo "registry-run: garbage-collect: $(echo "$output" | grep 'blobs marked')"
  else
    # Served all the same: a registry that keeps too much beats none.
    echo "registry-run: garbage-collect failed: $(echo "$output" | tail -n 5)" >&2
  fi
}

while [ -z "$stopping" ]; do
  free_room
  [ -z "$stopping" ] || break
  now=$(date +%s)
  seconds=$(((GC_AT - now % 86400 + 86400) % 86400))
  [ "$seconds" -gt 0 ] || seconds=86400
  timeout "$seconds" registry serve "$config" &
  server=$!
  wait "$server"
  status=$?
  if [ -n "$stopping" ]; then
    wait "$server"
    break
  fi
  # Ended before its time: the kubelet starts the container again, with its backoff.
  if [ "$(date +%s)" -lt $((now + seconds)) ]; then
    echo "registry-run: the registry ended by itself with status $status" >&2
    [ "$status" -ne 0 ] || status=1
    exit "$status"
  fi
done
