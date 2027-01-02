#!/usr/bin/env python3
"""The function cluster of function/ (k3s + Kata `fc` + Knative + registry + log store on the Ubuntu dev host).

What must hold without the cluster: the manifests render, nothing floats (every image in manifests/ is a digest, every downloaded
release manifest still has the SHA-256 pinned in function/manifests/pins.txt), the Kata RuntimeClass carries our own
overhead and not kata-deploy's, the cluster takes none of the host ports Lima's VMs hold, and the scripts stop before
they write anything when the host cannot run it (no KVM, not x86_64, too little RAM) or when kubectl points at another
cluster. What needs the cluster (a function answering, scale to zero) is function/verify.sh.

Run:  python3 tests/test_function_cluster.py     (needs kubectl, ruby and network: the Knative manifests are
      release assets of knative/serving and knative-extensions/net-kourier)

Ubuntu only, as the function cluster: on macOS the scripts meet BSD sed and no /proc/meminfo, so the whole file skips.
"""
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request


def setUpModule():
    if sys.platform == "darwin":
        raise unittest.SkipTest("the function cluster runs on Ubuntu only: its scripts use GNU sed and /proc/meminfo")


REPO = pathlib.Path(__file__).resolve().parent.parent
FUNCTION = REPO / "function"
CLUSTER = FUNCTION / "manifests" / "cluster"
REGISTRY_RUN = CLUSTER / "registry-run.sh"
WORKER = FUNCTION / "manifests" / "worker"
CRDS = FUNCTION / "manifests" / "crds"
LOGS = FUNCTION / "manifests" / "logs"
PUBLIC = FUNCTION / "manifests" / "public"
PINS = FUNCTION / "manifests" / "pins.txt"
INSTALL = FUNCTION / "host" / "install.sh"
NODE_IMAGES = FUNCTION / "host" / "node-images.sh"
UNINSTALL = FUNCTION / "host" / "uninstall.sh"
UP = FUNCTION / "up.sh"
VERIFY = FUNCTION / "verify.sh"
RUNTIMES_VERIFY = FUNCTION / "runtimes-verify.sh"

# Host ports of Lima's two VMs (docs/topology.md#network), and 5000, which another program held when this was measured.
LIMA_PORTS = {6443, 10250, 10255, 8080, 8443, 9100, 8472, 5000}
KATA_DEPLOY_DEFAULT_OVERHEAD = ("250m", "130Mi")


def render(path):
    out = subprocess.run(["kubectl", "kustomize", str(path)], capture_output=True, text=True, check=True).stdout
    as_json = subprocess.run(
        ["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_stream(STDIN.read).compact)"],
        input=out, capture_output=True, text=True, check=True).stdout
    return json.loads(as_json)


def images_of(obj):
    """Every container image an object names: pod specs, and the ConfigMap keys Knative reads an image from."""
    found = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "image" and isinstance(value, str):
                    found.append(value)
                elif key.endswith("-image") and isinstance(value, str):
                    found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(obj)
    return found


class RenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cluster = render(CLUSTER)
        cls.crds = render(CRDS)
        cls.worker = render(WORKER)
        cls.logs = render(LOGS)
        cls.public = render(PUBLIC)

    def test_kata_fc_runtimeclass_is_ours(self):
        rc = [o for o in self.cluster if o["kind"] == "RuntimeClass" and o["metadata"]["name"] == "kata-fc"]
        self.assertEqual(len(rc), 1, "one RuntimeClass kata-fc")
        rc = rc[0]
        self.assertEqual(rc["handler"], "kata-fc")
        fixed = rc["overhead"]["podFixed"]
        self.assertNotEqual((fixed["cpu"], fixed["memory"]), KATA_DEPLOY_DEFAULT_OVERHEAD,
                            "kata-deploy's default overhead (250m, 130Mi) allows only 11 pods on 6 CPUs")
        self.assertEqual(rc["scheduling"]["nodeSelector"], {"katacontainers.io/kata-runtime": "true"})

    def test_runtimeclassname_is_enabled_in_knative(self):
        features = [o for o in self.cluster if o["kind"] == "ConfigMap" and o["metadata"]["name"] == "config-features"]
        self.assertEqual(features[0]["data"]["kubernetes.podspec-runtimeclassname"], "enabled")

    def test_knative_gives_a_revision_two_minutes_to_start(self):
        deployment = [o for o in self.cluster if o["kind"] == "ConfigMap" and o["metadata"]["name"] == "config-deployment"]
        self.assertEqual(len(deployment), 1)
        self.assertEqual(deployment[0]["data"]["progress-deadline"], "120s")
        self.assertIn("queue-sidecar-image", deployment[0]["data"], "the patch replaced what the release sets")

    def test_kourier_stays_inside_the_host(self):
        svc = [o for o in self.cluster if o["kind"] == "Service" and o["metadata"]["name"] == "kourier"]
        self.assertEqual(svc[0]["spec"]["type"], "ClusterIP", "Kourier has no address outside the cluster: a function is reached through the host")

    def test_no_image_floats(self):
        seen = 0
        for obj in self.cluster + self.crds + self.worker + self.logs + self.public:
            for image in images_of(obj):
                seen += 1
                self.assertIn("@sha256:", image, f"{obj['kind']}/{obj['metadata']['name']}: {image}")
                self.assertNotIn(":latest", image)
        self.assertGreater(seen, 8, "Knative's four Deployments, queue-proxy, Kourier, Envoy and the registry")

    def test_envoy_is_pinned_by_digest(self):
        envoy = [i for o in self.cluster for i in images_of(o) if "envoyproxy/envoy" in i]
        self.assertTrue(envoy, "net-kourier's gateway runs Envoy")
        for image in envoy:
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")
            self.assertNotIn("-latest", image, "net-kourier 1.24.0 names envoy:v1.37-latest, a floating tag")

    def test_the_function_worker_is_one_pod_reaching_the_control_plane_on_the_host(self):
        deploy = [o for o in self.worker if o["kind"] == "Deployment"]
        self.assertEqual(len(deploy), 1)
        self.assertEqual(deploy[0]["spec"]["replicas"], 1, "two workers would report each runtime twice")
        self.assertEqual(deploy[0]["spec"]["strategy"]["type"], "Recreate")
        spec = deploy[0]["spec"]["template"]["spec"]
        self.assertTrue(spec["hostNetwork"], "the dev control plane is at the host's 127.0.0.1:8080 only (docs/network.md)")
        self.assertIn({"ip": "127.0.0.1", "hostnames": ["api.localhost"]}, spec["hostAliases"])
        container = spec["containers"][0]
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env["CP_BASE_URL"], "http://api.localhost:8080")
        self.assertEqual(env["FUNCTION_CLUSTER_ID"], "local-function")
        port = int(env["HEALTH_ADDR"].rsplit(":", 1)[1])
        self.assertNotIn(port, LIMA_PORTS)
        self.assertEqual(container["livenessProbe"]["httpGet"]["port"], port)
        self.assertEqual(container["envFrom"], [{"secretRef": {"name": "function-worker-secrets"}}])
        self.assertEqual(spec["serviceAccountName"], "function-worker")

    def test_the_function_worker_has_full_rights_on_what_it_makes_for_a_function_and_runs_pods_in_its_namespace_only(self):
        roles = {o["metadata"]["name"]: o for o in self.worker if o["kind"] in ("ClusterRole", "Role")}
        cluster_wide = {(g, r): set(rule["verbs"]) for rule in roles["titan-function-worker"]["rules"]
                        for g in rule["apiGroups"] for r in rule["resources"]}
        of_a_function = {"get", "list", "create", "patch", "delete", "deletecollection"}
        self.assertEqual(cluster_wide, {
            ("", "nodes"): {"list"},
            ("", "pods"): {"list"},
            ("", "namespaces"): {"create", "patch"},
            ("", "serviceaccounts"): {"create", "patch"},
            ("", "resourcequotas"): {"create", "patch"},
            ("", "limitranges"): {"create", "patch"},
            ("networking.k8s.io", "networkpolicies"): {"create", "patch"},
            ("", "secrets"): of_a_function,
            ("serving.knative.dev", "services"): of_a_function,
            ("serving.knative.dev", "revisions"): of_a_function,
            ("serving.knative.dev", "domainmappings"): of_a_function,
            ("networking.internal.knative.dev", "clusterdomainclaims"): of_a_function,
            ("batch", "cronjobs"): of_a_function,
            ("batch", "jobs"): of_a_function,
        }, "every kind made for a function can be listed and deleted, so nothing of a deleted one stays; no namespace is deleted, nothing watched, no pod written outside the worker's namespace")
        pulls = roles["function-worker-pulls"]
        self.assertEqual(pulls["metadata"]["namespace"], "titan-function-system")
        self.assertEqual(pulls["rules"][0]["resources"], ["pods"])
        self.assertEqual(set(pulls["rules"][0]["verbs"]), {"get", "create", "patch", "deletecollection"})

    def test_the_worker_writes_the_log_store_on_the_hosts_loopback(self):
        deploy = [o for o in self.worker if o["kind"] == "Deployment"][0]
        env = {e["name"]: e.get("value") for e in deploy["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["VICTORIALOGS_URL"], "http://127.0.0.1:9428")
        self.assertNotIn("VICTORIALOGS_PASSWORD", env, "the password comes with the token, from the Secret")

    def test_the_log_store_keeps_seven_days_on_the_hosts_loopback_behind_basic_auth(self):
        # (titan-ops features/ovc-function/design.md#function-logs)
        deploy = [o for o in self.logs if o["kind"] == "Deployment" and o["metadata"]["name"] == "victorialogs"]
        self.assertEqual(len(deploy), 1)
        spec = deploy[0]["spec"]["template"]["spec"]
        self.assertTrue(spec["hostNetwork"])
        container = spec["containers"][0]
        self.assertIn("-httpListenAddr=127.0.0.1:9428", container["args"])
        self.assertIn("-retentionPeriod=7d", container["args"])
        self.assertIn("-envflag.enable", container["args"])
        auth = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in container["env"]}
        self.assertEqual(auth, {
            "httpAuth_username": {"name": "victorialogs-auth", "key": "VICTORIALOGS_USERNAME"},
            "httpAuth_password": {"name": "victorialogs-auth", "key": "VICTORIALOGS_PASSWORD"},
        })
        self.assertEqual(deploy[0]["spec"]["strategy"], {"type": "Recreate"})

    def test_vector_ships_only_the_functions_containers_of_tenant_namespaces_as_one_stream_per_function(self):
        config = [o for o in self.logs if o["kind"] == "ConfigMap" and o["metadata"]["name"] == "vector"][0]["data"]["vector.yaml"]
        as_json = subprocess.run(["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load(STDIN.read))"],
                                 input=config, capture_output=True, text=True, check=True).stdout
        vector = json.loads(as_json)
        source = vector["sources"]["pods"]
        self.assertEqual(source["include_paths_glob_patterns"], ["/var/log/pods/t-*_*/**"])
        self.assertLessEqual(source["glob_minimum_cooldown_ms"], 1000, "a cron run's pod lives seconds")
        remap = vector["transforms"]["function"]["source"]
        for needed in ('"user-container"', '"function"', '"titan/tenant-id"', '"titan/function-id"', '"titan/version-id"'):
            self.assertIn(needed, remap)
        sink = vector["sinks"]["victorialogs"]
        self.assertEqual(sink["uri"], "http://127.0.0.1:9428/insert/jsonline?_stream_fields=titan_tenant_id,titan_function_id&_msg_field=_msg&_time_field=_time")
        self.assertEqual(sink["auth"], {"strategy": "basic", "user": "SECRET[store.VICTORIALOGS_USERNAME]",
                                        "password": "SECRET[store.VICTORIALOGS_PASSWORD]"})
        self.assertEqual(vector["secret"], {"store": {"type": "directory", "path": "/etc/vector-store"}})
        daemonset = [o for o in self.logs if o["kind"] == "DaemonSet"][0]["spec"]["template"]["spec"]
        self.assertIn({"name": "store", "secret": {"secretName": "victorialogs-auth"}}, daemonset["volumes"])
        self.assertIn({"name": "store", "mountPath": "/etc/vector-store", "readOnly": True}, daemonset["containers"][0]["volumeMounts"])
        self.assertNotIn("${", config, "the store's pair comes from the Secret's files, not from a variable")
        roles = {o["metadata"]["name"]: o for o in self.logs if o["kind"] == "ClusterRole"}
        rules = {(g, r): set(rule["verbs"]) for rule in roles["titan-function-vector"]["rules"]
                 for g in rule["apiGroups"] for r in rule["resources"]}
        self.assertEqual(rules, {("", "pods"): {"get", "list", "watch"}, ("", "namespaces"): {"get", "list", "watch"},
                                 ("", "nodes"): {"get", "list", "watch"}}, "Vector reads, never writes")

    def test_the_connector_is_two_pods_in_a_namespace_of_its_own_and_takes_its_token_from_a_secret_the_repo_does_not_hold(self):
        kinds = {o["kind"] for o in self.public}
        self.assertEqual(kinds, {"Namespace", "Deployment", "NetworkPolicy"}, "a Secret here would put the token in git")
        namespaces = {o["metadata"]["name"] for o in self.public if o["kind"] == "Namespace"}
        self.assertEqual(namespaces, {"titan-function-public"}, "not titan-function-system: that one holds the control plane's token")
        deploy = [o for o in self.public if o["kind"] == "Deployment"][0]
        self.assertEqual(deploy["metadata"]["namespace"], "titan-function-public")
        self.assertEqual(deploy["spec"]["replicas"], 2, "one rolling must not close the way in")
        spec = deploy["spec"]["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        container = spec["containers"][0]
        self.assertEqual(container["env"], [{"name": "TUNNEL_TOKEN",
                                             "valueFrom": {"secretKeyRef": {"name": "cloudflared-tunnel-token", "key": "token"}}}])
        self.assertNotIn("--token", container["args"], "the token is in the environment, not in argv (`ps` and the pod spec show argv)")
        self.assertIn("--no-autoupdate", container["args"])
        self.assertEqual(container["args"][container["args"].index("--edge-ip-version") + 1], "4",
                         "the NetworkPolicy opens 7844 over IPv4 only")
        self.assertEqual(container["readinessProbe"]["httpGet"]["port"], 2000)
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(container["securityContext"]["capabilities"], {"drop": ["ALL"]})

    def test_the_connector_may_reach_kourier_the_dns_and_the_edge_and_nothing_reaches_it(self):
        policy = [o for o in self.public if o["kind"] == "NetworkPolicy"]
        self.assertEqual(len(policy), 1)
        spec = policy[0]["spec"]
        self.assertEqual(spec["podSelector"], {"matchLabels": {"app": "cloudflared"}})
        self.assertEqual(sorted(spec["policyTypes"]), ["Egress", "Ingress"])
        self.assertEqual(spec["ingress"], [], "no rule means no ingress: a policy type with no rules denies it")
        for rule in spec["egress"]:
            self.assertTrue(rule.get("ports"), "an egress rule with no ports opens every port")
        by_target = {}
        for rule in spec["egress"]:
            to, = rule["to"]
            ports = sorted((p["protocol"], p["port"]) for p in rule["ports"])
            by_target["edge" if "ipBlock" in to else to["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]] = (to, ports)
        self.assertEqual(set(by_target), {"kube-system", "kourier-system", "edge"})
        self.assertEqual(by_target["kube-system"][1], [("TCP", 53), ("UDP", 53)])
        self.assertEqual(by_target["edge"][1], [("TCP", 7844), ("UDP", 7844)])
        self.assertEqual(by_target["edge"][0]["ipBlock"]["cidr"], "0.0.0.0/0", "IPv4 only, like --edge-ip-version 4")
        self.assertEqual(set(by_target["edge"][0]["ipBlock"]["except"]),
                         {"10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16"},
                         "the cluster's pods and services (10/8 here, 100.96.0.0/15 on prd), the nodes and the metadata address")
        kourier = [o for o in self.cluster if o["kind"] == "Service" and o["metadata"]["name"] == "kourier"][0]["spec"]
        http_port = [p for p in kourier["ports"] if p["port"] == 80][0]["targetPort"]
        to, ports = by_target["kourier-system"]
        self.assertEqual(ports, [("TCP", http_port)], "the rule names the pod's port, the Service's 80 is not it")
        self.assertEqual(to["podSelector"]["matchLabels"], kourier["selector"])

    def test_registry_is_ours_and_local(self):
        deploy = [o for o in self.cluster if o["kind"] == "Deployment" and o["metadata"]["name"] == "registry"]
        self.assertEqual(len(deploy), 1)
        spec = deploy[0]["spec"]["template"]["spec"]
        self.assertTrue(spec["hostNetwork"])
        env = {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}
        self.assertEqual(env["REGISTRY_HTTP_ADDR"], "127.0.0.1:5100")
        self.assertEqual(env["REGISTRY_STORAGE_DELETE_ENABLED"], "true", "the control plane deletes the image of a version it drops")

    def test_the_registry_frees_its_room_every_night_before_it_serves(self):
        spec = [o for o in self.cluster if o["kind"] == "Deployment" and o["metadata"]["name"] == "registry"][0]["spec"]["template"]["spec"]
        container = spec["containers"][0]
        self.assertEqual(container["command"], ["/bin/sh", "/etc/registry-run/registry-run.sh"])
        self.assertEqual({e["name"]: e.get("value") for e in container["env"]}["GC_AT"], "68400")
        self.assertEqual(container["readinessProbe"]["httpGet"], {"host": "127.0.0.1", "port": 5100, "path": "/v2/"})
        name = [v for v in spec["volumes"] if v["name"] == "run"][0]["configMap"]["name"]
        script = [o for o in self.cluster if o["kind"] == "ConfigMap" and o["metadata"]["name"] == name]
        self.assertEqual(script[0]["data"]["registry-run.sh"], REGISTRY_RUN.read_text())

    def test_function_urls_carry_no_namespace(self):
        network = [o for o in self.cluster if o["kind"] == "ConfigMap" and o["metadata"]["name"] == "config-network"][0]
        self.assertEqual(network["data"]["domain-template"], "{{.Name}}.{{.Domain}}")

    def test_the_worker_knows_the_clusters_ranges(self):
        deploy = [o for o in self.worker if o["kind"] == "Deployment"][0]
        env = {e["name"]: e.get("value") for e in deploy["spec"]["template"]["spec"]["containers"][0]["env"]}
        # The ranges install.sh gives k3s on a host with IPv6.
        installed = INSTALL.read_text()
        self.assertIn("--cluster-cidr=10.42.0.0/16,fd42:42::/56", installed)
        self.assertEqual(env["POD_CIDRS"], "10.42.0.0/16,fd42:42::/56")
        self.assertEqual(env["SERVICE_CIDRS"], "10.43.0.0/16,fd43:43::/112")
        self.assertIn("--service-cidr=10.43.0.0/16,fd43:43::/112", installed)
        self.assertTrue(env["NODE_CIDRS"].startswith("192.168.0.0/24,"))


class RegistryRunTest(unittest.TestCase):
    """registry-run.sh with a stand-in `registry` that writes what it was asked into a file."""

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.calls = self.dir / "calls"
        self.calls.write_text("")
        self.fn = self.dir / "data/docker/registry/v2/repositories/fn"
        self.fake("serve) exec sleep 60;;")

    def fake(self, serve, collect='garbage-collect) echo "3 blobs marked, 2 blobs and 0 manifests eligible for deletion";;'):
        binary = self.dir / "registry"
        binary.write_text(f'#!/bin/sh\necho "$1" >> {self.calls}\ncase "$1" in\n{collect}\n{serve}\nesac\n')
        binary.chmod(0o755)

    def repository(self, tenant, function, has_manifest):
        digest = self.fn / tenant / function / "_manifests/revisions/sha256/abc"
        digest.mkdir(parents=True)
        if has_manifest:
            (digest / "link").write_text("sha256:abc")
        return self.fn / tenant / function

    def start(self, in_seconds):
        env = {"PATH": f"{self.dir}:/usr/bin:/bin", "RUN_ROOT": str(self.dir / "data"),
               "GC_AT": str((int(time.time()) + in_seconds) % 86400)}
        process = subprocess.Popen(["sh", str(REGISTRY_RUN)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.kill)
        return process

    def wait_for_calls(self, count):
        deadline = time.time() + 10
        while time.time() < deadline:
            calls = self.calls.read_text().split()
            if len(calls) >= count:
                return calls
            time.sleep(0.05)
        self.fail(f"calls after 10 s: {self.calls.read_text().split()}")

    def test_an_empty_repository_goes_and_one_with_a_manifest_stays(self):
        empty, alone, kept = self.repository("t1", "f1", False), self.repository("t2", "f2", False), self.repository("t1", "f3", True)
        process = self.start(in_seconds=3600)
        self.assertEqual(self.wait_for_calls(2), ["garbage-collect", "serve"])
        process.terminate()
        output, _ = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, output)
        self.assertTrue((kept / "_manifests/revisions/sha256/abc/link").exists())
        self.assertFalse(empty.exists())
        self.assertFalse(alone.parent.exists(), "a tenant with no repository left goes too")
        self.assertIn("2 empty function repositories removed", output)
        self.assertIn("3 blobs marked", output)

    def test_at_the_hour_it_stops_serving_collects_and_serves_again(self):
        process = self.start(in_seconds=2)
        self.assertEqual(self.wait_for_calls(4), ["garbage-collect", "serve", "garbage-collect", "serve"])
        self.assertIsNone(process.poll())

    def test_a_registry_that_ends_by_itself_ends_the_container(self):
        self.fake("serve) exit 0;;")
        process = self.start(in_seconds=3600)
        output, _ = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 1, output)

    def test_a_failed_collection_is_said_and_it_serves_all_the_same(self):
        self.fake("serve) exec sleep 60;;", "garbage-collect) echo broken; exit 1;;")
        process = self.start(in_seconds=3600)
        self.assertEqual(self.wait_for_calls(2), ["garbage-collect", "serve"])
        process.terminate()
        output, _ = process.communicate(timeout=10)
        self.assertIn("garbage-collect failed: broken", output)


class PinsTest(unittest.TestCase):
    def pins(self):
        out = {}
        for line in PINS.read_text().splitlines():
            if line.strip() and not line.startswith("#"):
                digest, url = line.split(None, 1)
                out[url.strip()] = digest
        return out

    def test_every_remote_resource_is_pinned(self):
        wanted = set()
        for kustomization in (CLUSTER / "kustomization.yaml", CRDS / "kustomization.yaml"):
            wanted |= set(re.findall(r"^\s*-\s*(https://\S+)", kustomization.read_text(), re.MULTILINE))
        self.assertTrue(wanted)
        self.assertEqual(wanted, set(self.pins()), "pins.txt lists exactly the URLs the kustomizations download")
        for url in wanted:
            self.assertRegex(url, r"/download/knative-v1\.24\.0/", "pinned to one release tag")

    def test_each_download_matches_its_sha256(self):
        for url, digest in self.pins().items():
            with urllib.request.urlopen(url) as response:
                body = response.read()
            self.assertEqual(hashlib.sha256(body).hexdigest(), digest, url)


class ScriptTest(unittest.TestCase):
    def test_scripts_exist_and_parse(self):
        for script in (INSTALL, UNINSTALL, UP, VERIFY, RUNTIMES_VERIFY):
            self.assertTrue(script.exists(), script)
            subprocess.run(["bash", "-n", str(script)], check=True)

    def test_install_is_what_the_design_asks(self):
        text = INSTALL.read_text()
        for needle in ("--secrets-encryption", "--https-listen-port 6444", "--kubelet-arg=port=10350",
                       "--flannel-backend=host-gw", "snapshotter: \"devmapper\"", "version: 4.4.0",
                       "devpool", "INSTALL_K3S_VERSION"):
            self.assertIn(needle, text)
        self.assertRegex(text, r"runtimeClasses:\s*\n\s*enabled: false", "the RuntimeClass is function/manifests'")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r"ufw|iptables|nft ", "the firewall is not touched")

    def test_k3s_kubectl_and_secrets_encrypt_name_our_cluster(self):
        # `k3s secrets-encrypt` defaults to port 6443, which is titan-k3s's (Lima) API on this host, and `k3s kubectl`
        # follows $KUBECONFIG when it is set (sudo -E): each names its server or kubeconfig.
        seen = 0
        for script in (INSTALL, UNINSTALL):
            for number, line in enumerate(script.read_text().splitlines(), 1):
                if re.search(r"\bk3s secrets-encrypt\b", line):
                    seen += 1
                    self.assertIn("--server https://127.0.0.1:6444", line, f"{script.name}:{number}")
                if re.search(r"\bk3s kubectl\b", line):
                    seen += 1
                    self.assertIn("--kubeconfig /etc/rancher/k3s/k3s.yaml", line, f"{script.name}:{number}")
        self.assertGreaterEqual(seen, 8)

    def test_runtimes_verify_talks_to_the_function_cluster_only(self):
        # the cluster's own kubeconfig is in `kc`; a bare kubectl would follow the default context, which is titan-k3s's
        text = RUNTIMES_VERIFY.read_text()
        self.assertRegex(text, r"kc=\(kubectl --kubeconfig \"\$kubeconfig\"\)")
        for number, line in enumerate(text.splitlines(), 1):
            code = line.split("   #")[0]  # a trailing comment may name kubectl
            if code.lstrip().startswith("#"):
                continue
            self.assertNotRegex(code, r"(?<![\w\[\"{$-])kubectl (?!--kubeconfig)(?!&)(?!>)", f"runtimes-verify.sh:{number}: {line}")
        self.assertIn("jsonpath={.clusters[0].cluster.server}')\" = https://127.0.0.1:6444", text, "it compares the server kubectl will use with the function cluster's")
        self.assertNotRegex(text, r"\bsudo\b(?!\.)", "no sudo")

    def test_the_runtime_samples_answer_in_the_shape_the_script_reads(self):
        # runtimes-verify.sh matches one body shape (`case` patterns on `kernel=`, ` uid=1000 `, ` fnwrite=denied tmpwrite=ok `,
        # ` path=/some/path fn=f-sample version=v-sample left=<digits>`): each sample says these fields in this order
        order = ("hello ", "kernel=", " uid=", " fnwrite=", " tmpwrite=", " path=", " fn=", " version=", " left=")
        for lang, name in (("python", "main.py"), ("node", "index.mjs"), ("go", "main.go")):
            text = (FUNCTION / "sample" / "runtimes" / lang / name).read_text()
            body = text[text.index("hello " + lang):]
            at = [body.index(token.replace("hello ", "hello " + lang) if token == "hello " else token) for token in order]
            self.assertEqual(at, sorted(at), f"{lang}/{name}: fields out of order")
            for needle in ("CRON-EVENT ", "sample failure", "sample cron failure", "x-runtime"):
                self.assertIn(needle, text, f"{lang}/{name}: {needle}")
        script = RUNTIMES_VERIFY.read_text()
        for pattern in ('"hello $lang kernel="*', '*" uid=1000 "*', '*" fnwrite=denied tmpwrite=ok "*', '" path=/some/path fn=f-sample version=v-sample left="'):
            self.assertIn(pattern, script)

    def test_runtimes_verify_wants_a_full_sha(self):
        for sha in ("main", "c9a2d77", "../x", "a b", "x&scope=repository:o/r:pull", "C9A2D7746BD30C418F7BC0AFB2FD61AF16F3F7B1"):
            # a kubeconfig that is not there: if the sha guard ever regressed, this must not go on against the real cluster
            out = subprocess.run(["bash", str(RUNTIMES_VERIFY), sha], capture_output=True, text=True,
                                 env={**os.environ, "FN_KUBECONFIG": "/nonexistent/kubeconfig"})
            self.assertEqual(out.returncode, 1, sha)
            self.assertIn("40-hex", out.stderr, sha)

    def test_runtimes_verify_refuses_a_kubeconfig_that_points_elsewhere(self):
        with tempfile.TemporaryDirectory() as work:
            bad = pathlib.Path(work, "kubeconfig")
            bad.write_text("apiVersion: v1\nkind: Config\ncurrent-context: c\nclusters:\n- name: c\n  cluster: {server: 'https://127.0.0.1:6443'}\n"
                           "contexts:\n- name: c\n  context: {cluster: c, user: u}\nusers:\n- name: u\n  user: {}\n")
            out = subprocess.run(["bash", str(RUNTIMES_VERIFY), "a" * 40], capture_output=True, text=True, env={**os.environ, "FN_KUBECONFIG": str(bad)})
            self.assertEqual(out.returncode, 1)
            self.assertIn("does not point at the function cluster", out.stderr)

    def test_the_cronjob_and_the_job_are_deleted_by_separate_commands(self):
        # `kubectl delete cronjob A job B` reads B as a cronjob and leaves the Job: a second run then finds a stale one
        for number, line in enumerate(RUNTIMES_VERIFY.read_text().splitlines(), 1):
            code = line.split("   #")[0]
            if "delete" in code and not code.lstrip().startswith("#"):
                self.assertFalse(re.search(r"delete cronjob \S+ job\b", code), f"runtimes-verify.sh:{number}")

    def test_copy_image_checks_digests_without_assert_and_reads_both_registries(self):
        text = (FUNCTION / "sample" / "copy_image.py").read_text()
        self.assertNotRegex(text, r"(?m)^\s*assert\b", "python -O strips asserts: a digest check must not be one")
        self.assertIn("https://ghcr.io/token", text)
        self.assertIn("auth.docker.io", text)

    def test_scripts_replace_an_old_log(self):
        # a log left by an earlier run may belong to the user: root cannot write over it in /tmp (fs.protected_regular)
        for script in (INSTALL, UNINSTALL):
            self.assertRegex(script.read_text(), r'rm -f "\$LOG"', script.name)

    # node.status.images lists the 50 largest images of a machine unless the kubelet is told otherwise, and the function
    # worker decides which runtime a machine has from that list (titan-ops features/ovc-function/design.md#runtimes): a
    # runtime image of 0.8 MiB falls off it as soon as the machine holds 50 larger ones.
    def run_node_images(self, directory, **env):
        # No root and no k3s: the two checks that need them are switched off.
        return subprocess.run(["bash", str(NODE_IMAGES)], capture_output=True, text=True,
                              env={**os.environ, "KUBELET_DROPIN_DIR": str(directory), "NODE_IMAGES_NO_SYSTEMD": "1",
                                   "NODE_IMAGES_SKIP_ROOT_CHECK": "1", **env})

    def fake_k3s_host(self, root, active=True, restart_fails=False, state_word=None):
        # Stand-ins for systemctl and k3s on PATH. The fake kubelet reports the setting (configz) only when the drop-in says it
        # AND `systemctl restart k3s` ran at some point (each test runs the script once): a kubelet reads its drop-ins when it starts.
        bin_dir = pathlib.Path(root) / "bin"
        state = pathlib.Path(root) / "state"
        bin_dir.mkdir()
        state.mkdir()
        dropin_dir = pathlib.Path(root) / "dropin"
        (bin_dir / "systemctl").write_text(f"""#!/bin/bash
echo "systemctl $*" >> {state}/calls
case "$1" in
  is-active) echo {state_word or ('active' if active else 'inactive')}; {'exit 0' if (active and not state_word) else 'exit 3'} ;;
  restart) {'exit 1' if restart_fails else f'touch {state}/restarted; exit 0'} ;;
esac
""")
        (bin_dir / "k3s").write_text(f"""#!/bin/bash
echo "k3s $*" >> {state}/calls
case "$*" in
  *"get node -o jsonpath"*) echo fake ;;
  *"get --raw"*"/configz") if [ -e {state}/restarted ] && grep -q '^nodeStatusMaxImages: -1$' {dropin_dir}/90-titan-node-images.conf 2>/dev/null; then
      echo '{{"kubeletconfig":{{"nodeStatusMaxImages":-1}}}}'; else echo '{{"kubeletconfig":{{"nodeStatusMaxImages":50}}}}'; fi ;;
  *) exit 0 ;;
esac
""")
        for f in (bin_dir / "systemctl", bin_dir / "k3s"):
            f.chmod(0o755)
        return bin_dir, state, dropin_dir

    def run_node_images_on_fake_k3s(self, bin_dir, dropin_dir, **env):
        return subprocess.run(["bash", str(NODE_IMAGES)], capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "KUBELET_DROPIN_DIR": str(dropin_dir),
                                   "NODE_IMAGES_SKIP_ROOT_CHECK": "1", "NODE_IMAGES_WAIT_TRIES": "3", "NODE_IMAGES_WAIT_SLEEP": "0.05",
                                   **env})

    def test_node_images_lifts_the_kubelets_limit_in_a_drop_in_and_only_once(self):
        with tempfile.TemporaryDirectory() as directory:
            first = self.run_node_images(directory)
            dropin = pathlib.Path(directory) / "90-titan-node-images.conf"
            text = dropin.read_text()
            dropin_stat = dropin.stat().st_mtime_ns
            second = self.run_node_images(directory)

            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn("NODE_IMAGES_RESULT=CHANGED", first.stdout)
            self.assertIn("kind: KubeletConfiguration", text)
            self.assertRegex(text, r"(?m)^nodeStatusMaxImages: -1$")
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertIn("NODE_IMAGES_RESULT=ALREADY", second.stdout)
            self.assertEqual(dropin.stat().st_mtime_ns, dropin_stat, "a drop-in that is already right is not written again")
            self.assertEqual([p.name for p in pathlib.Path(directory).iterdir()], ["90-titan-node-images.conf"],
                             "no temporary file is left behind (the drop-in is written by rename)")

    def test_node_images_replaces_a_drop_in_that_says_another_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            dropin = pathlib.Path(directory) / "90-titan-node-images.conf"
            dropin.write_text("apiVersion: kubelet.config.k8s.io/v1beta1\nkind: KubeletConfiguration\nnodeStatusMaxImages: 100\n")

            result = self.run_node_images(directory)

            self.assertIn("NODE_IMAGES_RESULT=CHANGED", result.stdout)
            self.assertRegex(dropin.read_text(), r"(?m)^nodeStatusMaxImages: -1$")
            self.assertNotIn("100", dropin.read_text())

    def test_node_images_needs_root(self):
        if os.geteuid() == 0:
            self.skipTest("the check is for a user who is not root")
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(["bash", str(NODE_IMAGES)], capture_output=True, text=True,
                                    env={**os.environ, "KUBELET_DROPIN_DIR": directory})

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("sudo", result.stderr)
            self.assertEqual(list(pathlib.Path(directory).iterdir()), [], "nothing is written before the root check")

    def test_node_images_skipping_the_systemd_part_does_not_skip_the_root_check(self):
        if os.geteuid() == 0:
            self.skipTest("the check is for a user who is not root")
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(["bash", str(NODE_IMAGES)], capture_output=True, text=True,
                                    env={**os.environ, "KUBELET_DROPIN_DIR": directory, "NODE_IMAGES_NO_SYSTEMD": "1"})

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(list(pathlib.Path(directory).iterdir()), [])

    def test_node_images_restarts_a_running_k3s_and_waits_for_the_kubelet_to_report_the_setting(self):
        with tempfile.TemporaryDirectory() as root:
            bin_dir, state, dropin_dir = self.fake_k3s_host(root)

            result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("NODE_IMAGES_RESULT=CHANGED", result.stdout)
            calls = (state / "calls").read_text()
            self.assertEqual(calls.count("systemctl restart k3s"), 1)
            self.assertIn("/configz", calls, "the script asks the kubelet, not only the Node object (its Ready can be stale)")

    def test_node_images_does_not_restart_a_k3s_that_is_not_running(self):
        with tempfile.TemporaryDirectory() as root:
            bin_dir, state, dropin_dir = self.fake_k3s_host(root, active=False)

            result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

            self.assertIn("NODE_IMAGES_RESULT=CHANGED", result.stdout)
            self.assertNotIn("systemctl restart", (state / "calls").read_text())
            self.assertTrue((dropin_dir / "90-titan-node-images.conf").exists())

    def test_node_images_is_not_already_while_the_running_kubelet_does_not_have_it(self):
        # The file is right but the kubelet was never restarted after it was written (an earlier run died on the restart).
        with tempfile.TemporaryDirectory() as root:
            bin_dir, state, dropin_dir = self.fake_k3s_host(root)
            dropin_dir.mkdir()
            (dropin_dir / "90-titan-node-images.conf").write_text(
                "apiVersion: kubelet.config.k8s.io/v1beta1\nkind: KubeletConfiguration\nnodeStatusMaxImages: -1\n")

            result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

            self.assertIn("NODE_IMAGES_RESULT=CHANGED", result.stdout)
            self.assertEqual((state / "calls").read_text().count("systemctl restart k3s"), 1)

    def test_node_images_puts_the_old_file_back_when_the_restart_fails(self):
        with tempfile.TemporaryDirectory() as root:
            bin_dir, state, dropin_dir = self.fake_k3s_host(root, restart_fails=True)
            dropin_dir.mkdir()
            old = "apiVersion: kubelet.config.k8s.io/v1beta1\nkind: KubeletConfiguration\nnodeStatusMaxImages: 100\n"
            (dropin_dir / "90-titan-node-images.conf").write_text(old)

            result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("NODE_IMAGES_RESULT=", result.stdout)
            self.assertIn("ERROR", result.stderr)
            self.assertEqual((dropin_dir / "90-titan-node-images.conf").read_text(), old)
            self.assertEqual((state / "calls").read_text().count("systemctl restart k3s"), 2, "k3s is started again with the old file")
            self.assertNotIn("/configz", (state / "calls").read_text(), "a restart that failed is not waited on")

    def test_node_images_removes_the_file_it_wrote_when_the_kubelet_never_reports_it(self):
        with tempfile.TemporaryDirectory() as root:
            bin_dir, state, dropin_dir = self.fake_k3s_host(root)
            # a kubelet that ignores the file: configz never says -1
            (bin_dir / "k3s").write_text("#!/bin/bash\ncase \"$*\" in *configz) echo '{\"kubeletconfig\":{\"nodeStatusMaxImages\":50}}';; *'get node -o jsonpath'*) echo fake;; esac\n")

            result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ERROR", result.stderr)
            self.assertFalse((dropin_dir / "90-titan-node-images.conf").exists(), "no file left that the kubelet does not honour")

    def test_node_images_treats_a_k3s_that_is_starting_or_reloading_as_running(self):
        # `systemctl is-active` is not zero while the unit is activating (k3s waits for READY with no start timeout): the kubelet may
        # already have read its configuration, so the script restarts it as for any running k3s.
        for word in ("activating", "reloading"):
            with self.subTest(state=word), tempfile.TemporaryDirectory() as root:
                bin_dir, state, dropin_dir = self.fake_k3s_host(root, state_word=word)

                result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

                self.assertIn("NODE_IMAGES_RESULT=CHANGED", result.stdout)
                self.assertEqual((state / "calls").read_text().count("systemctl restart k3s"), 1)

    def test_node_images_does_not_start_a_k3s_that_is_failed_or_being_stopped(self):
        # install.sh starts k3s itself; a node-images.sh that restarted a failed unit would abort the repair of a broken k3s.
        for word in ("failed", "deactivating", "inactive", "unknown"):
            with self.subTest(state=word), tempfile.TemporaryDirectory() as root:
                bin_dir, state, dropin_dir = self.fake_k3s_host(root, state_word=word)

                result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("NODE_IMAGES_RESULT=CHANGED", result.stdout)
                self.assertNotIn("systemctl restart", (state / "calls").read_text())
                self.assertTrue((dropin_dir / "90-titan-node-images.conf").exists())

    def test_node_images_removes_a_file_the_kubelet_does_not_honour_even_when_the_file_was_already_right(self):
        with tempfile.TemporaryDirectory() as root:
            bin_dir, state, dropin_dir = self.fake_k3s_host(root)
            dropin_dir.mkdir()
            (dropin_dir / "90-titan-node-images.conf").write_text(
                "apiVersion: kubelet.config.k8s.io/v1beta1\nkind: KubeletConfiguration\nnodeStatusMaxImages: -1\n")
            (bin_dir / "k3s").write_text("#!/bin/bash\ncase \"$*\" in *configz) echo '{\"kubeletconfig\":{\"nodeStatusMaxImages\":50}}';; *'get node -o jsonpath'*) echo fake;; esac\n")

            result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((dropin_dir / "90-titan-node-images.conf").exists(), "putting back the same file would keep a setting that does not work")

    def test_node_images_does_not_take_minus_ten_for_minus_one(self):
        with tempfile.TemporaryDirectory() as root:
            bin_dir, state, dropin_dir = self.fake_k3s_host(root)
            (bin_dir / "k3s").write_text("#!/bin/bash\ncase \"$*\" in *configz) echo '{\"kubeletconfig\":{\"nodeStatusMaxImages\":-10}}';; *'get node -o jsonpath'*) echo fake;; esac\n")

            result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

            self.assertNotEqual(result.returncode, 0)

    def test_node_images_bounds_its_calls_to_k3s(self):
        code = "\n".join(line for line in NODE_IMAGES.read_text().splitlines() if not line.lstrip().startswith("#"))

        self.assertEqual(code.count("--request-timeout="), code.count("kubectl --kubeconfig"), "every kubectl call has a request timeout")
        self.assertGreater(code.count("systemctl restart k3s"), 0)
        self.assertEqual(code.count("systemctl restart k3s"), len(re.findall(r"timeout \d+ systemctl restart k3s", code)),
                         "every restart is bounded")

    def test_node_images_leaves_no_temporary_file_when_the_rename_fails(self):
        with tempfile.TemporaryDirectory() as root:
            bin_dir, state, dropin_dir = self.fake_k3s_host(root, active=False)
            (bin_dir / "mv").write_text("#!/bin/bash\nexit 1\n")
            (bin_dir / "mv").chmod(0o755)

            result = self.run_node_images_on_fake_k3s(bin_dir, dropin_dir)

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(list(dropin_dir.iterdir()), [], "the temporary file does not stay in the kubelet's directory")

    def test_node_images_parses(self):
        subprocess.run(["bash", "-n", str(NODE_IMAGES)], check=True)

    def test_install_lifts_the_limit_before_k3s_first_starts(self):
        code = "\n".join(line for line in INSTALL.read_text().splitlines() if not line.lstrip().startswith("#"))

        self.assertIn("node-images.sh", code)
        self.assertLess(code.index("node-images.sh"), code.index("get.k3s.io"), "the kubelet reads it when it starts")

    def test_install_log_is_not_chowned(self):
        # root cannot append to a file another user owns in /tmp (fs.protected_regular): tee failed on it.
        self.assertNotRegex(INSTALL.read_text(), r"chown .*\$LOG")

    def test_cluster_ports_do_not_meet_limas(self):
        text = INSTALL.read_text() + CLUSTER.joinpath("registry.yaml").read_text() + LOGS.joinpath("victorialogs.yaml").read_text()
        ports = set(map(int, re.findall(r"(?:https-listen-port|kubelet-arg=port=|127\.0\.0\.1:)\s*(\d{4,5})", text)))
        self.assertTrue({6444, 10350, 5100, 9428} <= ports, ports)
        self.assertFalse(ports & LIMA_PORTS, ports & LIMA_PORTS)

    def run_script(self, script, env, stub_kubectl=False, args=(), stdin=None):
        with tempfile.TemporaryDirectory() as work:
            full = {"PATH": os.environ["PATH"], "HOME": work, **env}
            if stub_kubectl:
                bin_dir = pathlib.Path(work, "bin")
                bin_dir.mkdir()
                calls = pathlib.Path(work, "calls")
                stub = bin_dir / "kubectl"
                stub.write_text(f"#!/bin/bash\necho \"$@\" >> {calls}\nexit 0\n")
                stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
                full["PATH"] = f"{bin_dir}:{full['PATH']}"
                full["FN_KUBECTL"] = "kubectl"
            result = subprocess.run(["bash", str(script), *args], capture_output=True, text=True, env=full, cwd=work,
                                    input=stdin)
            written = pathlib.Path(work, "calls").read_text() if pathlib.Path(work, "calls").exists() else ""
            return result, written

    def meminfo(self, work, available_kib, swap_total=4194300, swap_free=4194300):
        path = pathlib.Path(work, "meminfo")
        path.write_text(f"MemTotal: 15777388 kB\nMemAvailable: {available_kib} kB\nSwapTotal: {swap_total} kB\nSwapFree: {swap_free} kB\n")
        return str(path)

    def test_install_stops_without_kvm(self):
        with tempfile.TemporaryDirectory() as work:
            result, _ = self.run_script(INSTALL, {"FN_KVM_DEVICE": f"{work}/no-kvm", "FN_MACHINE": "x86_64",
                                                  "HOST_MEMINFO": self.meminfo(work, 8000000), "FN_DRY_GATES": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("/dev/kvm", result.stderr + result.stdout)

    def test_install_stops_off_x86(self):
        with tempfile.TemporaryDirectory() as work:
            kvm = pathlib.Path(work, "kvm")
            kvm.write_text("")
            result, _ = self.run_script(INSTALL, {"FN_KVM_DEVICE": str(kvm), "FN_MACHINE": "aarch64",
                                                  "HOST_MEMINFO": self.meminfo(work, 8000000), "FN_DRY_GATES": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("x86_64", result.stderr + result.stdout)

    def test_install_stops_when_host_memory_is_low(self):
        with tempfile.TemporaryDirectory() as work:
            kvm = pathlib.Path(work, "kvm")
            kvm.write_text("")
            result, _ = self.run_script(INSTALL, {"FN_KVM_DEVICE": str(kvm), "FN_MACHINE": "x86_64",
                                                  "HOST_MEMINFO": self.meminfo(work, 1048576), "FN_DRY_GATES": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HOST_MEMORY=LOW", result.stdout + result.stderr)

    def test_install_gates_pass_on_a_good_host(self):
        with tempfile.TemporaryDirectory() as work:
            kvm = pathlib.Path(work, "kvm")
            kvm.write_text("")
            result, _ = self.run_script(INSTALL, {"FN_KVM_DEVICE": str(kvm), "FN_MACHINE": "x86_64",
                                                  "HOST_MEMINFO": self.meminfo(work, 4800000), "FN_DRY_GATES": "1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("GATES_OK", result.stdout)

    def test_up_refuses_another_cluster(self):
        with tempfile.TemporaryDirectory() as work:
            kubeconfig = pathlib.Path(work, "kubeconfig")
            kubeconfig.write_text("apiVersion: v1\nclusters:\n- cluster: {server: 'https://127.0.0.1:6443'}\n  name: x\n")
            result, calls = self.run_script(UP, {"FN_KUBECONFIG": str(kubeconfig), "HOST_MEMINFO": self.meminfo(work, 8000000)},
                                            stub_kubectl=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("6444", result.stderr + result.stdout)
        self.assertNotIn("apply", calls, "nothing is applied to titan-k3s's API")

    def test_up_stops_when_host_memory_is_low(self):
        with tempfile.TemporaryDirectory() as work:
            kubeconfig = pathlib.Path(work, "kubeconfig")
            kubeconfig.write_text("apiVersion: v1\nclusters:\n- cluster: {server: 'https://127.0.0.1:6444'}\n  name: x\n")
            result, calls = self.run_script(UP, {"FN_KUBECONFIG": str(kubeconfig), "HOST_MEMINFO": self.meminfo(work, 1048576)},
                                            stub_kubectl=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HOST_MEMORY=LOW", result.stdout + result.stderr)
        self.assertNotIn("apply", calls)

    def test_up_applies_crds_then_the_rest_then_the_logs_and_their_secret_then_the_worker_and_its_secret(self):
        with tempfile.TemporaryDirectory() as work:
            kubeconfig = pathlib.Path(work, "kubeconfig")
            kubeconfig.write_text("apiVersion: v1\nclusters:\n- cluster: {server: 'https://127.0.0.1:6444'}\n  name: x\n")
            secrets = pathlib.Path(work, "secrets.env")
            secrets.write_text("TITAN_DB_PASSWORD=x\nINTERNAL_TOKEN=tok-9f3a\nFUNCTION_LOGS_PASSWORD=logs-7c1e\n")
            result, calls = self.run_script(UP, {"FN_KUBECONFIG": str(kubeconfig), "HOST_MEMINFO": self.meminfo(work, 8000000),
                                                 "FN_SECRETS_ENV": str(secrets)}, stub_kubectl=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        applies = [line for line in calls.splitlines() if " apply " in f" {line} "]
        self.assertEqual(len(applies), 6, calls)
        self.assertIn("manifests/crds", applies[0])
        self.assertIn("manifests/cluster", applies[1])
        self.assertIn("manifests/logs", applies[2])
        self.assertTrue(applies[3].endswith("-f -"), "the log store's Secret is applied from stdin")
        self.assertIn("manifests/worker", applies[4])
        self.assertTrue(applies[5].endswith("-f -"), "the worker's Secret is applied from stdin")
        for line in applies:
            self.assertIn("--server-side", line)
        self.assertNotIn("tok-9f3a", calls, "the token never reaches argv")
        self.assertNotIn("logs-7c1e", calls, "the log store's password never reaches argv")
        self.assertIn("victorialogs-auth --from-env-file=/dev/stdin", calls)
        self.assertIn("function-worker-secrets --from-env-file=/dev/stdin", calls)
        for line in calls.splitlines():
            self.assertIn(str(kubeconfig), line, "every call names the function cluster's kubeconfig, never the default")

    def test_up_public_applies_the_connector_after_the_worker_and_its_token_goes_through_stdin(self):
        token = "eyJhIjoiYWJjIiwidCI6IjEifQ=="
        with tempfile.TemporaryDirectory() as work:
            kubeconfig = pathlib.Path(work, "kubeconfig")
            kubeconfig.write_text("apiVersion: v1\nclusters:\n- cluster: {server: 'https://127.0.0.1:6444'}\n  name: x\n")
            secrets = pathlib.Path(work, "secrets.env")
            secrets.write_text("INTERNAL_TOKEN=tok-9f3a\nFUNCTION_LOGS_PASSWORD=logs-7c1e\n")
            result, calls = self.run_script(UP, {"FN_KUBECONFIG": str(kubeconfig), "HOST_MEMINFO": self.meminfo(work, 8000000),
                                                 "FN_SECRETS_ENV": str(secrets)}, stub_kubectl=True, args=("--public",),
                                            stdin=f"TUNNEL_TOKEN={token}\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        applies = [line for line in calls.splitlines() if " apply " in f" {line} "]
        self.assertEqual(len(applies), 8, calls)
        self.assertIn("manifests/worker", applies[4])
        self.assertIn("manifests/public", applies[6])
        self.assertTrue(applies[7].endswith("-f -"), "the connector's Secret is applied from stdin")
        self.assertIn("-n titan-function-public create secret generic cloudflared-tunnel-token --from-env-file=/dev/stdin", calls)
        self.assertIn("-n titan-function-public rollout status deploy/cloudflared", calls)
        self.assertNotIn(token, calls + result.stdout + result.stderr, "the tunnel's token never reaches argv or the output")
        self.assertNotIn("TUNNEL_TOKEN", calls)

    def test_up_public_reads_a_token_that_ends_in_equals_signs_whole(self):
        # base64 padding, one sign or two: `IFS== read key value` drops a single trailing one. The stub kubectl keeps
        # what it was given on stdin.
        for token in ("eyJhIjoiYWJj+/ZGVmIn0=", "eyJhIjoiYWJj+/ZGVmIn0==", "eyJhIjoiYWJjZGVm"):
            self.check_up_public_keeps(token)
        self.check_up_public_keeps("eyJhIjoiYWJjZGVm=", eol="\r\n")
        self.check_up_public_keeps("eyJhIjoiYWJjZGVm=", eol="")   # the last line has no newline

    def check_up_public_keeps(self, token, eol="\n"):
        with tempfile.TemporaryDirectory() as work:
            kubeconfig = pathlib.Path(work, "kubeconfig")
            kubeconfig.write_text("apiVersion: v1\nclusters:\n- cluster: {server: 'https://127.0.0.1:6444'}\n  name: x\n")
            secrets = pathlib.Path(work, "secrets.env")
            secrets.write_text("INTERNAL_TOKEN=tok-9f3a\nFUNCTION_LOGS_PASSWORD=logs-7c1e\n")
            bin_dir = pathlib.Path(work, "bin")
            bin_dir.mkdir()
            kept = pathlib.Path(work, "stdin-of-create")
            stub = bin_dir / "kubectl"
            stub.write_text(f"#!/bin/bash\ncase \"$*\" in *cloudflared-tunnel-token*) cat > {kept} ;; esac\nexit 0\n")
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
            result = subprocess.run(
                ["bash", str(UP), "--public"], capture_output=True, text=True, cwd=work, input=f"TUNNEL_TOKEN={token}{eol}",
                env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": work, "FN_KUBECTL": "kubectl", "FN_KUBECONFIG": str(kubeconfig),
                     "HOST_MEMINFO": self.meminfo(work, 8000000), "FN_SECRETS_ENV": str(secrets)})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(kept.read_bytes(), f"token={token}\n".encode())

    def test_up_public_without_a_token_on_stdin_or_with_an_unknown_option_applies_nothing(self):
        with tempfile.TemporaryDirectory() as work:
            kubeconfig = pathlib.Path(work, "kubeconfig")
            kubeconfig.write_text("apiVersion: v1\nclusters:\n- cluster: {server: 'https://127.0.0.1:6444'}\n  name: x\n")
            secrets = pathlib.Path(work, "secrets.env")
            secrets.write_text("INTERNAL_TOKEN=tok-9f3a\nFUNCTION_LOGS_PASSWORD=logs-7c1e\n")
            env = {"FN_KUBECONFIG": str(kubeconfig), "HOST_MEMINFO": self.meminfo(work, 8000000), "FN_SECRETS_ENV": str(secrets)}
            empty, empty_calls = self.run_script(UP, env, stub_kubectl=True, args=("--public",), stdin="")
            other, other_calls = self.run_script(UP, env, stub_kubectl=True, args=("--public",), stdin="INTERNAL_TOKEN=x\n")
            unknown, unknown_calls = self.run_script(UP, env, stub_kubectl=True, args=("--publik",), stdin="")
        for result, calls in ((empty, empty_calls), (other, other_calls), (unknown, unknown_calls)):
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("apply", calls, "nothing is applied before the token is known")
        self.assertIn("TUNNEL_TOKEN", empty.stderr)
        self.assertIn("TUNNEL_TOKEN", other.stderr)
        self.assertIn("--publik", unknown.stderr)

    def test_up_without_public_leaves_the_connector_out(self):
        with tempfile.TemporaryDirectory() as work:
            kubeconfig = pathlib.Path(work, "kubeconfig")
            kubeconfig.write_text("apiVersion: v1\nclusters:\n- cluster: {server: 'https://127.0.0.1:6444'}\n  name: x\n")
            secrets = pathlib.Path(work, "secrets.env")
            secrets.write_text("INTERNAL_TOKEN=tok-9f3a\nFUNCTION_LOGS_PASSWORD=logs-7c1e\n")
            result, calls = self.run_script(UP, {"FN_KUBECONFIG": str(kubeconfig), "HOST_MEMINFO": self.meminfo(work, 8000000),
                                                 "FN_SECRETS_ENV": str(secrets)}, stub_kubectl=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("titan-function-public", calls)
        self.assertNotIn("manifests/public", calls)

    def test_up_without_the_internal_token_applies_nothing(self):
        with tempfile.TemporaryDirectory() as work:
            kubeconfig = pathlib.Path(work, "kubeconfig")
            kubeconfig.write_text("apiVersion: v1\nclusters:\n- cluster: {server: 'https://127.0.0.1:6444'}\n  name: x\n")
            result, calls = self.run_script(UP, {"FN_KUBECONFIG": str(kubeconfig), "HOST_MEMINFO": self.meminfo(work, 8000000),
                                                 "FN_SECRETS_ENV": str(pathlib.Path(work, "absent.env"))}, stub_kubectl=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("INTERNAL_TOKEN", result.stderr)
        self.assertNotIn("apply", calls)

    def test_up_without_the_log_stores_password_applies_nothing(self):
        with tempfile.TemporaryDirectory() as work:
            kubeconfig = pathlib.Path(work, "kubeconfig")
            kubeconfig.write_text("apiVersion: v1\nclusters:\n- cluster: {server: 'https://127.0.0.1:6444'}\n  name: x\n")
            secrets = pathlib.Path(work, "secrets.env")
            secrets.write_text("INTERNAL_TOKEN=tok-9f3a\n")
            result, calls = self.run_script(UP, {"FN_KUBECONFIG": str(kubeconfig), "HOST_MEMINFO": self.meminfo(work, 8000000),
                                                 "FN_SECRETS_ENV": str(secrets)}, stub_kubectl=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FUNCTION_LOGS_PASSWORD", result.stderr)
        self.assertNotIn("apply", calls)


class RuntimesVerifyHarness(unittest.TestCase):
    """runtimes-verify.sh run against stubs of kubectl, curl, go and python3 (the stub python3 only fakes the two image scripts),
    so what it does to the cluster is what the test reads from the stub's log: no cluster is touched."""

    def setUp(self):
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="rv-harness-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.work, ignore_errors=True))
        self.bin = self.work / "bin"
        self.bin.mkdir()
        self.log = self.work / "kubectl.log"
        real_python = __import__("shutil").which("python3")
        stubs = {
            "kubectl": f'''#!/bin/bash
echo "$*" >> {self.log}
case "$*" in
  *"config view"*) echo https://127.0.0.1:6444 ;;
  *"apply -f -"*) f=apply-$(date +%s%N).yaml; cat > {self.work}/.$f; mv {self.work}/.$f {self.work}/$f ;;  # whole once its name shows
  *"get svc kourier"*) echo 10.0.0.1 ;;
  *"create namespace"*) echo "apiVersion: v1" ;;
esac
exit 0
''',
            "curl": '''#!/bin/bash
case "$*" in
  *"/v2/"|*"/v2/ "*) exit 0 ;;
  *"/manifests/"*) echo '{"config": {"digest": "sha256:cfg"}}' ;;
  *"/blobs/"*) echo '{"os": "linux", "architecture": "amd64", "config": {"User": "1000:1000"}}' ;;
esac
''',
            "go": "#!/bin/bash\ntouch bootstrap   # `go build -o bootstrap` leaves the file the script zips\nexit 0\n",
            "python3": f'''#!/bin/bash
case "$*" in
  *copy_image.py*) touch {self.work}/copy-started; echo "COPIED x -> y manifest=sha256:abcdef012345 layers=1 mediaType=application/vnd.oci.image.manifest.v1+json"; sleep ${{STUB_COPY_SLEEP:-0}} ;;
  *compose_image.py*) echo "MANIFEST_DIGEST=sha256:" ;;
  *) exec {real_python} "$@" ;;
esac
''',
        }
        for name, body in stubs.items():
            f = self.bin / name
            f.write_text(body)
            f.chmod(0o755)
        self.kubeconfig = self.work / "kubeconfig"
        self.kubeconfig.write_text("apiVersion: v1\nkind: Config\ncurrent-context: c\nclusters:\n- name: c\n  cluster: {server: 'https://127.0.0.1:6444'}\n"
                                   "contexts:\n- name: c\n  context: {cluster: c, user: u}\nusers:\n- name: u\n  user: {}\n")

    def start(self, **extra):
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "FN_KUBECONFIG": str(self.kubeconfig), **extra}
        return subprocess.Popen(["bash", str(RUNTIMES_VERIFY), "a" * 40], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)

    def stop_when(self, proc, condition, seconds=60):
        """Wait for condition(), then stop the script the way Ctrl-C would (its cleanup trap runs)."""
        import signal, time
        for _ in range(int(seconds * 10)):
            if condition() or proc.poll() is not None:
                break
            time.sleep(0.1)
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
        proc.communicate(timeout=60)

    def test_the_server_guard_lets_the_function_cluster_through(self):
        # the positive case of the refusal test: a 6444 kubeconfig gets past the guard (the stub kubectl then sees its commands)
        proc = self.start()
        self.stop_when(proc, lambda: self.log.exists() and "create namespace" in self.log.read_text())
        self.assertIn("create namespace", self.log.read_text())

    def test_the_cleanup_trap_deletes_the_cronjobs_and_jobs_when_the_run_is_stopped(self):
        proc = self.start(STUB_COPY_SLEEP="30")
        self.stop_when(proc, lambda: (self.work / "copy-started").exists())
        deletes = [l for l in self.log.read_text().splitlines() if " delete " in l]
        want = {f"-n fn-runtimes delete {kind} fn-{lang}-{suffix} --ignore-not-found"
                for lang in ("python", "node", "go") for kind, suffix in (("cronjob", "cron"), ("job", "cronfail"))}
        self.assertEqual({d.split("--kubeconfig ")[-1].split(" ", 1)[1] if "--kubeconfig " in d else d for d in deletes} & want, want, deletes)
        self.assertTrue(all("-n fn-runtimes" in d for d in deletes), deletes)

    def test_the_throwing_cron_job_gets_sample_cron_fail_and_the_plain_cronjob_does_not(self):
        proc = self.start()
        self.stop_when(proc, lambda: len(list(self.work.glob("apply-*.yaml"))) >= 4, seconds=120)   # the namespace, then one apply per runtime that carries its CronJob and its Job
        rendered = "\n---\n".join(f.read_text() for f in sorted(self.work.glob("apply-*.yaml")))
        cron = [d for d in rendered.split("\n---\n") if "kind: CronJob" in d]
        jobs = [d for d in rendered.split("\n---\n") if "kind: Job" in d]
        self.assertEqual((len(cron), len(jobs)), (3, 3), rendered[:500])
        for d in cron:
            self.assertIn('{name: SAMPLE_CRON, value: ""}', d)
        for d in jobs:
            self.assertIn('{name: SAMPLE_CRON, value: "fail"}', d)


class CopyImageDigests(unittest.TestCase):
    """copy_image.py against a fake registry: a manifest or blob that does not hash to its digest stops the copy."""

    def run_copy(self, child_body, blob_body):
        import hashlib, io, json, runpy, sys, unittest.mock as mock
        sample = str(FUNCTION / "sample")
        sha = lambda b: "sha256:" + hashlib.sha256(b).hexdigest()
        blob = b"layer"
        child = json.dumps({"config": {"digest": sha(b"cfg"), "mediaType": "c"}, "layers": [{"digest": sha(blob)}],
                            "mediaType": "application/vnd.oci.image.manifest.v1+json"}).encode()
        index = json.dumps({"manifests": [{"digest": sha(child), "platform": {"architecture": "amd64", "os": "linux"}}]}).encode()
        pushed = []

        def fake_http(method, url, data=None, headers=None, ok=(200, 201, 202)):
            if method == "GET" and "/manifests/sha256:" in url:
                return 200, {}, child_body if child_body is not None else child
            if method == "GET" and "/manifests/" in url:
                return 200, {}, index
            if method == "GET" and "/blobs/" in url:
                return 200, {}, blob_body if blob_body is not None else (b"cfg" if sha(b"cfg") in url else blob)
            pushed.append((method, url))
            return 201, {"Location": "/x"}, b""

        token = io.BytesIO(b'{"token": "t"}')
        with mock.patch.object(sys, "dont_write_bytecode", True), mock.patch.object(sys, "argv", ["copy_image.py", "ghcr.io/o/r/p:t", "http://127.0.0.1:1", "runtime/p:t"]), \
                mock.patch.object(sys, "path", [sample] + sys.path), \
                mock.patch("urllib.request.urlopen", return_value=token), \
                mock.patch("compose_image.http", fake_http, create=True), \
                mock.patch("compose_image.push_blob", lambda *a: pushed.append(("blob", a[-1]))), \
                mock.patch("builtins.print"):
            sys.modules.pop("compose_image", None)
            self.addCleanup(sys.modules.pop, "compose_image", None)   # the fake http must not outlive the test
            import compose_image  # noqa: F401
            compose_image.http, compose_image.push_blob = fake_http, lambda *a: pushed.append(("blob", a[-1]))
            return pushed, runpy.run_path(str(FUNCTION / "sample" / "copy_image.py"))

    def test_a_good_manifest_and_blobs_are_copied(self):
        pushed, _ = self.run_copy(None, None)
        self.assertTrue([p for p in pushed if p[0] == "blob"], "the blobs are pushed")
        self.assertTrue([p for p in pushed if p[0] == "PUT" and "/manifests/" in p[1]], "and then the manifest")

    def test_a_child_manifest_that_does_not_hash_to_its_digest_is_refused(self):
        with self.assertRaises(SystemExit) as raised:
            self.run_copy(b"{}", None)
        self.assertIn("manifest sha256:", str(raised.exception))

    def test_a_blob_that_does_not_hash_to_its_digest_is_refused(self):
        with self.assertRaises(SystemExit) as raised:
            self.run_copy(None, b"tampered")
        self.assertIn("blob sha256:", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
