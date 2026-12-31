#!/usr/bin/env python3
"""Renders dev's overlays (and tests/restore, base's restore path that no Application uses) and reads dev's ArgoCD
Applications.

What must hold on dev: the control plane and the worker run only their own container (the Incus tunnel sidecar is
prd's alone), the control plane lists cluster local only, and no Application or app directory is a fake service
(Titan's rule: doubles only in unit tests).

Run:  python3 tests/render_test.py     (needs kubectl for `kubectl kustomize` and ruby; the overlays build on base/ here,
      so nothing private is read)
"""
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
GITOPS = REPO / "gitops"
BASE = REPO / "base"
TESTS = pathlib.Path(__file__).resolve().parent
LIMA = GITOPS.parent / "lima"
# Dev's S3 (SeaweedFS): one name for pods and titan-incus alike (macOS: Lima's user-v2 network; Ubuntu: Lima's host
# resolver, tests/test_lima_files.py), and the NodePort of gitops/seaweedfs.
S3_ENDPOINT = "https://lima-titan-k3s.internal:30833"
CA_FILE = "/etc/ssl/certs/titan-local-s3.crt"
FAKE = re.compile(r"stub|mock|fake", re.IGNORECASE)


def render(app, root=GITOPS):
    """Every object of `kubectl kustomize <root>/<app>`, as dicts (YAML read by ruby's stdlib: python's has none)."""
    out = subprocess.run(["kubectl", "kustomize", str(root / app)], capture_output=True, text=True, check=True).stdout
    as_json = subprocess.run(
        ["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_stream(STDIN.read).compact)"],
        input=out, capture_output=True, text=True, check=True).stdout
    return json.loads(as_json)


def containers(objects, deployment):
    for obj in objects:
        if obj["kind"] == "Deployment" and obj["metadata"]["name"] == deployment:
            return obj["spec"]["template"]["spec"]["containers"]
    raise AssertionError("no Deployment " + deployment)


def cluster_list(objects):
    for obj in objects:
        if obj["kind"] == "ConfigMap" and obj["metadata"]["name"].startswith("control-plane-clusters"):
            return obj["data"]
    raise AssertionError("no ConfigMap control-plane-clusters")


def portal_config(objects):
    for obj in objects:
        if obj["kind"] == "ConfigMap" and obj["metadata"]["name"].startswith("cloud-console-config"):
            return json.loads(obj["data"]["config.json"])
    raise AssertionError("no ConfigMap cloud-console-config")


def applications():
    found = []
    for manifest in sorted((GITOPS / "apps").glob("*.yaml")):
        text = manifest.read_text()
        if "kind: Application" not in text:
            continue
        name = re.search(r"^  name:\s*(\S+)", text, re.MULTILINE)
        paths = re.findall(r"^\s+path:\s*(\S+)", text, re.MULTILINE)
        found.append((manifest.name, name.group(1) if name else "", " ".join(paths)))
    return found


class DevRender(unittest.TestCase):
    def test_control_plane_has_only_its_own_container(self):
        names = [c["name"] for c in containers(render("control-plane"), "control-plane")]
        self.assertEqual(names, ["control-plane"])

    def test_incus_worker_has_only_its_own_container(self):
        names = [c["name"] for c in containers(render("incus-worker"), "incus-worker")]
        self.assertEqual(names, ["incus-worker"])

    def test_the_customer_portal_offers_buying_credit_on_dev(self):
        # The portal shows Buy credit and receipts only when config.json holds the boolean true; without it the
        # regression cases that read them in the portal fail on dev
        # (titan-ops features/billing/topup/design.md#topup-portal).
        self.assertIs(portal_config(render("cloud-console")).get("topUpEnabled"), True)

    def test_backup_target_is_the_dev_bucket_not_prds(self):
        env = {e["name"]: e.get("value") for c in containers(render("control-plane"), "control-plane") for e in c["env"]}
        self.assertEqual(env["BackupTarget__Bucket"], "titan-backup-dev")
        self.assertEqual(env["BackupTarget__Region"], "us-east-1")
        self.assertEqual(env["BackupTarget__Endpoint"], S3_ENDPOINT)

    def test_dev_runs_the_daily_restore_drill(self):
        # The code default is off; dev turns it on so a release meets a drill that already ran on dev
        # (titan-ops features/backup/design.md#restore-drill).
        env = {e["name"]: e.get("value") for c in containers(render("control-plane"), "control-plane") for e in c["env"]}
        self.assertEqual(env["RestoreDrill__Enabled"], "true")

    def test_function_code_is_its_own_bucket_on_the_dev_s3_with_the_backup_key_pair(self):
        env = {e["name"]: e for c in containers(render("control-plane"), "control-plane") for e in c["env"]}
        self.assertEqual(env["FunctionCode__Endpoint"]["value"], S3_ENDPOINT)
        self.assertEqual(env["FunctionCode__Bucket"]["value"], "titan-function-dev")
        self.assertNotEqual(env["FunctionCode__Bucket"]["value"], env["BackupTarget__Bucket"]["value"])
        for name, key in (("FunctionCode__AccessKeyId", "BackupTarget__AccessKeyId"),
                          ("FunctionCode__SecretAccessKey", "BackupTarget__SecretAccessKey")):
            self.assertEqual(env[name]["valueFrom"]["secretKeyRef"],
                             {"name": "control-plane-backup-credentials", "key": key, "optional": True})

    def test_function_secrets_are_encrypted_under_dev_s_key_k1_from_an_optional_secret(self):
        # (titan-ops features/ovc-function/design.md#function-secrets): optional, so the pod starts without the Secret.
        env = {e["name"]: e for c in containers(render("control-plane"), "control-plane") for e in c["env"]}
        for name in ("FunctionSecrets__ActiveKeyId", "FunctionSecrets__Keys__k1"):
            self.assertEqual(env[name]["valueFrom"]["secretKeyRef"],
                             {"name": "control-plane-function-secrets", "key": name, "optional": True})
            self.assertNotIn("value", env[name])

    def test_the_control_plane_reads_the_function_logs_on_the_hosts_loopback_with_an_optional_secrets_basic_auth(self):
        # (titan-ops features/ovc-function/design.md#function-logs): optional, so the pod starts without the Secret.
        env = {e["name"]: e for c in containers(render("control-plane"), "control-plane") for e in c["env"]}
        self.assertEqual(env["FunctionLogs__Url"]["value"], "http://host.lima.internal:9428")
        for name in ("FunctionLogs__Username", "FunctionLogs__Password"):
            self.assertEqual(env[name]["valueFrom"]["secretKeyRef"],
                             {"name": "control-plane-function-logs", "key": name, "optional": True})
            self.assertNotIn("value", env[name])

    def test_the_control_plane_pushes_to_the_registry_the_kubelets_pull_from_and_names_function_urls(self):
        env = {e["name"]: e.get("value") for c in containers(render("control-plane"), "control-plane") for e in c["env"]}
        self.assertEqual(env["FunctionRegistry__PushUrl"], "http://host.lima.internal:5100")
        self.assertEqual(env["FunctionRegistry__PullHost"], "localhost:5100")
        self.assertEqual((env["FunctionUrl__Scheme"], env["FunctionUrl__Domain"]), ("http", "fn.localhost"))

    def test_the_backup_key_pair_comes_from_an_optional_secret(self):
        refs = [r["secretRef"] for c in containers(render("control-plane"), "control-plane") for r in c["envFrom"] if "secretRef" in r]
        self.assertIn({"name": "control-plane-backup-credentials", "optional": True}, refs)

    def test_the_worker_hands_incus_the_bucket_and_endpoint_the_control_plane_reads(self):
        worker = {e["name"]: e.get("value") for c in containers(render("incus-worker"), "incus-worker") for e in c["env"]}
        plane = {e["name"]: e.get("value") for c in containers(render("control-plane"), "control-plane") for e in c["env"]}
        self.assertEqual(worker["BACKUP_S3_BUCKET"], "titan-backup-dev")
        self.assertEqual(worker["BACKUP_S3_BUCKET"], plane["BackupTarget__Bucket"])
        self.assertEqual(worker["BACKUP_S3_URL"], plane["BackupTarget__Endpoint"])

    # A patch of envFrom replaces the whole list: the worker must still read its internal token.
    def test_the_worker_still_reads_its_internal_token(self):
        refs = [r["secretRef"] for c in containers(render("incus-worker"), "incus-worker") for r in c.get("envFrom", []) if "secretRef" in r]
        self.assertIn({"name": "worker-secrets"}, refs)

    def test_the_workers_backup_key_pair_comes_from_an_optional_secret(self):
        refs = [r["secretRef"] for c in containers(render("incus-worker"), "incus-worker") for r in c.get("envFrom", []) if "secretRef" in r]
        self.assertIn({"name": "incus-worker-backup-credentials", "optional": True}, refs)

    # The fingerprint is not in git: it changes with titan-incus and comes from Secret control-plane-cluster. The endpoint in
    # git is macOS's; lima/scripts/join-cluster.sh writes this host's into the same Secret, which overrides it (next test).
    def test_the_cluster_list_is_local_on_titan_incus(self):
        listed = cluster_list(render("control-plane"))
        self.assertEqual({k: v for k, v in listed.items() if k.startswith("Clusters__")}, {
            "Clusters__0__Id": "local",
            "Clusters__0__Name": "Local",
            "Clusters__0__Endpoint": "https://192.168.104.1:8443",
            "Clusters__0__OvnUplinkNetwork": "ovnup",
            "Clusters__0__StoragePool": "default",
            "Clusters__0__Ipv6Block": "2001:db8:0:d400::/56",
        })

    # The function cluster's id is the one its worker names itself by: a command the control plane gives another id fails
    # for good in the worker, and the worker's reconciler asks the control plane for that id.
    def test_the_function_cluster_is_the_one_the_function_worker_runs_in(self):
        listed = cluster_list(render("control-plane"))
        worker = (REPO / "function/manifests/worker/deployment.yaml").read_text()
        worker_id = re.search(r"name: FUNCTION_CLUSTER_ID, value: ([\w-]+)", worker).group(1)
        self.assertEqual({k: v for k, v in listed.items() if k.startswith("FunctionClusters__")}, {
            "FunctionClusters__0__Id": worker_id,
            "FunctionClusters__0__Name": "Local functions",
        })
        self.assertNotEqual(worker_id, listed["Clusters__0__Id"], "a function cluster's id may not be an Incus cluster's")

    # The function cluster's k3s does not start at boot (docs/topology.md#function-cluster), so its worker's polls stop with
    # every reboot of the host: counted, they would hold /healthz/reconcilers red on a dev cluster that is well.
    def test_the_reconciler_health_check_leaves_the_function_cluster_out(self):
        self.assertEqual(cluster_list(render("control-plane")).get("ReconcilerLiveness__CountFunctionClusters"), "false")

    # Without the block, a network that asks for public IPv6 (and so every load balancer) answers 422 IPV6_NOT_AVAILABLE.
    # The block is the one lima/provision/incus.sh routes on ovnup: the control plane hands out /64s that titan-incus routes.
    def test_the_clusters_ipv6_block_is_the_one_titan_incus_routes(self):
        prefix = re.search(r"^IPV6_BLOCK_PREFIX=(\S+)$", (LIMA / "provision/incus.sh").read_text(), re.M).group(1)
        self.assertEqual(cluster_list(render("control-plane"))["Clusters__0__Ipv6Block"], prefix + "00::/56")

    # A key in two envFrom sources takes the value of the later one: Secret control-plane-cluster must come after the
    # ConfigMap, or Ubuntu's endpoint loses to macOS's.
    def test_the_cluster_secret_overrides_the_cluster_list(self):
        sources = [r.get("secretRef", r.get("configMapRef"))["name"] for c in containers(render("control-plane"), "control-plane")
                   for r in c.get("envFrom", [])]
        clusters_cm = [n for n in sources if n.startswith("control-plane-clusters")]
        self.assertEqual(len(clusters_cm), 1, sources)
        self.assertGreater(sources.index("control-plane-cluster"), sources.index(clusters_cm[0]), sources)

    def test_the_cluster_secret_is_optional_so_the_pod_starts_before_it(self):
        refs = [r["secretRef"] for c in containers(render("control-plane"), "control-plane") for r in c.get("envFrom", []) if "secretRef" in r]
        self.assertIn({"name": "control-plane-cluster", "optional": True}, refs)

    def test_the_idempotency_key_secret_is_optional_so_an_older_image_starts_without_it(self):
        refs = [r["secretRef"] for c in containers(render("control-plane"), "control-plane") for r in c.get("envFrom", []) if "secretRef" in r]
        self.assertIn({"name": "control-plane-idempotency", "optional": True}, refs)


def first(objects, kind, name):
    for obj in objects:
        if obj["kind"] == kind and obj["metadata"]["name"] == name:
            return obj
    raise AssertionError("no %s %s" % (kind, name))


def control_plane_env():
    return {e["name"]: e.get("value") for c in containers(render("control-plane"), "control-plane") for e in c["env"]}


class ControlPlanePods(unittest.TestCase):
    """The control plane runs at least two pods, rolls one at a time and stops quietly
    (titan-ops architecture/platform-infra.md#control-plane-replicas)."""

    def test_in_base_the_autoscaler_owns_the_count_and_pods_roll_one_at_a_time_none_leaving_before_its_replacement(self):
        deployment = first(render("control-plane", root=BASE), "Deployment", "control-plane")
        self.assertNotIn("replicas", deployment["spec"])
        self.assertEqual(deployment["spec"]["strategy"],
                         {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}})

    def test_local_has_no_metrics_so_no_autoscaler_and_runs_two_pods(self):
        # An HPA with no metrics-server reports FailedGetResourceMetric, which ArgoCD counts as Degraded.
        objects = render("control-plane")
        self.assertEqual([o for o in objects if o["kind"] == "HorizontalPodAutoscaler"], [])
        self.assertEqual(first(objects, "Deployment", "control-plane")["spec"]["replicas"], 2)
        self.assertIn("--disable metrics-server", (LIMA / "provision" / "k3s.sh").read_text())

    def test_a_stopping_pod_leaves_the_service_first_and_has_time_to_finish(self):
        pod = first(render("control-plane"), "Deployment", "control-plane")["spec"]["template"]["spec"]
        self.assertGreaterEqual(pod["terminationGracePeriodSeconds"], 45)
        app = [c for c in pod["containers"] if c["name"] == "control-plane"][0]
        self.assertEqual(app["lifecycle"]["preStop"], {"sleep": {"seconds": 10}})

    def test_a_voluntary_eviction_keeps_one_pod_and_the_autoscaler_stays_between_two_and_four(self):
        objects = render("control-plane", root=BASE)
        pdb = first(objects, "PodDisruptionBudget", "control-plane")
        self.assertEqual(pdb["spec"]["minAvailable"], 1)
        self.assertEqual(pdb["spec"]["selector"], {"matchLabels": {"app": "control-plane"}})
        hpa = first(objects, "HorizontalPodAutoscaler", "control-plane")["spec"]
        self.assertEqual((hpa["minReplicas"], hpa["maxReplicas"]), (2, 4))
        self.assertEqual(hpa["scaleTargetRef"], {"apiVersion": "apps/v1", "kind": "Deployment", "name": "control-plane"})
        self.assertEqual([m["resource"]["name"] for m in hpa["metrics"]], ["cpu"])


class DevBackup(unittest.TestCase):
    """Dev backs titan-db up through git, with base's backup component (titan-ops infra/oci/architecture.md#backup-bucket).
    CNPG writes the bucket the control plane reads: declared in two Applications, so held equal here."""

    def test_cnpg_writes_the_bucket_and_endpoint_the_control_plane_reads(self):
        configuration = first(render("titan-db"), "ObjectStore", "titan-db-backup")["spec"]["configuration"]
        bucket = re.fullmatch(r"s3://([^/]+)/postgres/", configuration["destinationPath"])
        self.assertIsNotNone(bucket, configuration["destinationPath"])
        env = control_plane_env()
        self.assertEqual(bucket.group(1), env["BackupTarget__Bucket"])
        self.assertEqual(configuration["endpointURL"], env["BackupTarget__Endpoint"])

    def test_the_cluster_archives_through_the_plugin_and_has_a_daily_base_backup(self):
        objects = render("titan-db")
        plugins = first(objects, "Cluster", "titan-db")["spec"]["plugins"]
        self.assertEqual([(p["name"], p["isWALArchiver"], p["parameters"]["barmanObjectName"]) for p in plugins],
                         [("barman-cloud.cloudnative-pg.io", True, "titan-db-backup")])
        scheduled = first(objects, "ScheduledBackup", "titan-db-daily")["spec"]
        self.assertEqual((scheduled["cluster"]["name"], scheduled["method"]), ("titan-db", "plugin"))

    def test_cert_manager_and_the_plugin_are_applications(self):
        found = {name: (file, path) for file, name, path in applications()}
        self.assertIn("cert-manager", found)
        self.assertIn("targetRevision: v1.18.2", (GITOPS / "apps" / found["cert-manager"][0]).read_text())
        self.assertEqual(found.get("plugin-barman-cloud", ("", ""))[1], "base/barman-cloud-plugin")

    def test_the_plugin_manifest_is_the_release_bytes(self):
        # The release's own sha256: an edit by hand, or a fetch of another version under this name, turns this red.
        manifest = GITOPS.parent / "base" / "barman-cloud-plugin" / "manifest-v0.15.1.yaml"
        self.assertEqual(hashlib.sha256(manifest.read_bytes()).hexdigest(),
                         "8f377ff4a7d0d3f74fc64b0f7ac4f449fc38ca9e83a40107cca2f9315a9bd920")


class DevStartsEmpty(unittest.TestCase):
    """Anyone's first up.sh has an empty bucket, so main creates an empty database: a restore there finds no backup and
    the database never starts. It archives under the name the maintainers' dev cluster writes since its move to titan-db-dev,
    or barman refuses that non-empty archive (docs/topology.md#runbook)."""

    def test_a_new_cluster_starts_empty_and_restores_nothing(self):
        spec = first(render("titan-db"), "Cluster", "titan-db")["spec"]
        self.assertEqual(list(spec["bootstrap"]), ["initdb"])
        self.assertNotIn("externalClusters", spec)

    def test_it_archives_under_the_name_dev_writes(self):
        spec = first(render("titan-db"), "Cluster", "titan-db")["spec"]
        self.assertEqual(spec["plugins"][0]["parameters"],
                         {"barmanObjectName": "titan-db-backup", "serverName": "titan-db-dev"})


class PodPriority(unittest.TestCase):
    """Customer-facing apps above the default priority, the runner below it, CPU shared by request
    (titan-ops architecture/platform-infra.md#pod-priority)."""

    PLATFORM = {"control-plane": ["control-plane"], "incus-worker": ["incus-worker", "incus-worker-inventory"],
                "chat": ["chat"], "site": ["site"], "cloud-console": ["cloud-console"], "admin-portal": ["admin-portal"]}

    def test_the_two_priorities_and_the_runner_yields(self):
        classes = {o["metadata"]["name"]: o for o in render("priority-classes") if o["kind"] == "PriorityClass"}
        self.assertEqual(sorted(classes), ["titan-platform", "titan-regression"])
        self.assertGreater(classes["titan-platform"]["value"], 0)
        self.assertLess(classes["titan-regression"]["value"], 0)
        self.assertEqual(classes["titan-regression"]["preemptionPolicy"], "Never")
        # Pods without a class (titan-db, the tunnel, ArgoCD) must not be pushed off the node by an app's new pod.
        self.assertEqual(classes["titan-platform"]["preemptionPolicy"], "Never")
        self.assertFalse(any(c.get("globalDefault") for c in classes.values()))
        self.assertIn("priority-classes", [path.split("/")[-1] for _, _, path in applications()])

    def test_every_app_pod_is_platform_with_a_memory_ceiling_and_no_cpu_limit(self):
        for app, deployments in self.PLATFORM.items():
            objects = render(app)
            for name in deployments:
                pod = first(objects, "Deployment", name)["spec"]["template"]["spec"]
                self.assertEqual(pod.get("priorityClassName"), "titan-platform", name)
                for c in pod["containers"]:
                    self.assertIn("memory", c["resources"]["limits"], name)
                    self.assertNotIn("cpu", c["resources"]["limits"], name)
                    self.assertIn("cpu", c["resources"]["requests"], name)
        for name in ("control-plane-migrate", "control-plane-deploy-hook-logs"):
            job = first(render("control-plane"), "Job", name)
            self.assertEqual(job["spec"]["template"]["spec"].get("priorityClassName"), "titan-platform", name)
        keycloak = yaml_file(BASE / "keycloak" / "values.yaml")
        self.assertEqual(keycloak["priorityClassName"], "titan-platform")
        nats = yaml_file(BASE / "nats" / "values.yaml")
        self.assertEqual(nats["podTemplate"]["merge"]["spec"]["priorityClassName"], "titan-platform")
        for limits in [keycloak["resources"]["limits"], nats["container"]["merge"]["resources"]["limits"]]:
            self.assertIn("memory", limits)
            self.assertNotIn("cpu", limits)

    def test_every_job_of_the_control_plane_has_a_memory_ceiling_and_no_cpu_limit(self):
        jobs = [o for o in render("control-plane") if o["kind"] == "Job"]
        self.assertGreaterEqual(len(jobs), 4)
        for job in jobs:
            name = job["metadata"]["name"]
            for c in job["spec"]["template"]["spec"]["containers"]:
                self.assertIn("memory", c["resources"]["limits"], name)
                self.assertNotIn("cpu", c["resources"]["limits"], name)
                self.assertIn("cpu", c["resources"]["requests"], name)

    def test_the_runner_asks_little_has_no_limit_and_the_lowest_priority(self):
        for cronjob in ["titan-regression", "titan-regression-b"]:
            for root in [BASE, GITOPS]:
                job = first(render("regression-runner", root=root), "CronJob", cronjob)
                pod = job["spec"]["jobTemplate"]["spec"]["template"]["spec"]
                self.assertEqual(pod["priorityClassName"], "titan-regression")
                self.assertEqual(pod["containers"][0]["resources"], {"requests": {"cpu": "100m", "memory": "256Mi"}})


class Autoscaling(unittest.TestCase):
    """Base gives chat and the three sites an HPA on CPU; local, without metrics-server, drops every HPA
    (docs/topology.md#ram-budget R-2)."""

    def test_base_scales_chat_and_the_sites_one_to_three_by_cpu_and_sets_no_count(self):
        for app in ["chat", "site", "cloud-console", "admin-portal"]:
            objects = render(app, root=BASE)
            hpa = first(objects, "HorizontalPodAutoscaler", app)["spec"]
            self.assertEqual((hpa["minReplicas"], hpa["maxReplicas"]), (1, 3), app)
            self.assertEqual([m["resource"]["name"] for m in hpa["metrics"]], ["cpu"], app)
            self.assertNotIn("replicas", first(objects, "Deployment", app)["spec"], app)

    def test_local_has_no_autoscaler(self):
        for app in ["control-plane", "incus-worker", "chat", "site", "cloud-console", "admin-portal"]:
            self.assertEqual([o for o in render(app) if o["kind"] == "HorizontalPodAutoscaler"], [], app)


class WorkerRoles(unittest.TestCase):
    """Base runs one worker with every loop, as prd still does; components/roles splits it into command pods and one
    inventory pod, components/autoscale adds the HPA on memory (titan-ops architecture/worker-structure.md#worker-roles)."""

    def role(self, deployment):
        env = {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
        return env.get("WORKER_ROLE")

    def test_base_is_one_worker_with_every_loop(self):
        objects = render("incus-worker", root=BASE)
        self.assertEqual([o["metadata"]["name"] for o in objects if o["kind"] == "Deployment"], ["incus-worker"])
        worker = first(objects, "Deployment", "incus-worker")
        self.assertEqual((worker["spec"]["replicas"], self.role(worker)), (1, None))

    def test_local_runs_two_command_pods_and_one_inventory_pod_that_never_overlaps(self):
        objects = render("incus-worker")
        commands, inventory = first(objects, "Deployment", "incus-worker"), first(objects, "Deployment", "incus-worker-inventory")
        self.assertEqual((commands["spec"]["replicas"], self.role(commands)), (2, "commands"))
        self.assertEqual((inventory["spec"]["replicas"], self.role(inventory)), (1, "inventory"))
        self.assertEqual(inventory["spec"]["strategy"], {"type": "Recreate"})
        self.assertEqual(inventory["spec"]["template"]["spec"]["containers"][0]["image"],
                         commands["spec"]["template"]["spec"]["containers"][0]["image"])
        self.assertEqual(inventory["spec"]["selector"]["matchLabels"], {"app": "incus-worker-inventory"})

    def test_local_overlay_plus_workers_stopped_plus_restore_renders_zero_replicas_and_the_job(self):
        # A restore drill appends components/workers-stopped (then components/restore) to this real overlay's own
        # components list, by hand, the way the drill does it (titan-ops features/backup/design.md#cluster-restore).
        # A copy one directory below REPO, same depth as gitops/incus-worker, so its own "../../base/..." paths
        # still resolve.
        with tempfile.TemporaryDirectory(dir=REPO) as tmp:
            overlay = pathlib.Path(tmp, "incus-worker")
            shutil.copytree(GITOPS / "incus-worker", overlay)
            kfile = overlay / "kustomization.yaml"
            added = "  - ../../base/incus-worker/components/workers-stopped\n  - ../../base/incus-worker/components/restore\n"
            text, count = re.subn(r"\npatches:", "\n" + added + "\npatches:", kfile.read_text(), count=1)
            self.assertEqual(count, 1, "components: block not found before patches:")
            kfile.write_text(text)
            objects = render("", root=overlay)
        self.assertEqual(first(objects, "Deployment", "incus-worker")["spec"]["replicas"], 0)
        self.assertEqual(first(objects, "Deployment", "incus-worker-inventory")["spec"]["replicas"], 0)
        self.assertEqual(first(objects, "Job", "incus-worker-restore")["metadata"]["name"], "incus-worker-restore")

    def test_autoscale_owns_the_command_pods_count_by_memory(self):
        # An overlay as prd's will be once it takes both components; kustomize loads them by relative path only.
        with tempfile.TemporaryDirectory(dir=REPO) as overlay:
            worker = os.path.relpath(BASE / "incus-worker", overlay)
            pathlib.Path(overlay, "kustomization.yaml").write_text(
                "resources: [%s]\ncomponents: [%s/components/roles, %s/components/autoscale]\n" % (worker, worker, worker))
            objects = render("", root=pathlib.Path(overlay))
        self.assertNotIn("replicas", first(objects, "Deployment", "incus-worker")["spec"])
        hpa = first(objects, "HorizontalPodAutoscaler", "incus-worker")["spec"]
        self.assertEqual((hpa["minReplicas"], hpa["maxReplicas"]), (2, 4))
        self.assertEqual([m["resource"]["name"] for m in hpa["metrics"]], ["memory"])


class WorkerRestore(unittest.TestCase):
    """components/workers-stopped stops every worker loop from the loss of the host; components/restore, added once the
    host is reinstalled, runs the restore once as a Job of the same image. The reconciler must not see the reinstalled,
    empty host before the restore, or it records every VM lost and Titan forgets which ran
    (titan-ops features/backup/design.md#cluster-restore)."""

    def overlay_with(self, *components):
        with tempfile.TemporaryDirectory(dir=REPO) as overlay:
            worker = os.path.relpath(BASE / "incus-worker", overlay)
            listed = ", ".join("%s/components/%s" % (worker, c) for c in components)
            pathlib.Path(overlay, "kustomization.yaml").write_text(
                "resources: [%s]\ncomponents: [%s]\n" % (worker, listed))
            return render("", root=pathlib.Path(overlay))

    def env(self, container):
        return {e["name"]: e.get("value") for e in container.get("env", [])}

    def test_the_restore_job_runs_the_restore_role_once_with_the_workers_secrets_and_bucket_key(self):
        objects = self.overlay_with("workers-stopped", "restore")
        job = first(objects, "Job", "incus-worker-restore")["spec"]
        pod = job["template"]["spec"]
        container = pod["containers"][0]
        worker = first(objects, "Deployment", "incus-worker")["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual((job["backoffLimit"], pod["restartPolicy"]), (0, "Never"))
        self.assertGreater(job["activeDeadlineSeconds"], 0)
        self.assertEqual(container["image"], worker["image"])
        self.assertEqual(self.env(container)["WORKER_ROLE"], "restore")
        self.assertIn("RESTORE_CLUSTER_ID", self.env(container))
        self.assertEqual([s["secretRef"]["name"] for s in container["envFrom"]],
                         ["worker-secrets", "incus-worker-backup-credentials"])
        self.assertNotIn("optional", container["envFrom"][1]["secretRef"])

    def test_workers_stopped_stops_the_single_worker_and_runs_no_job(self):
        objects = self.overlay_with("workers-stopped")
        self.assertEqual(first(objects, "Deployment", "incus-worker")["spec"]["replicas"], 0)
        self.assertEqual([o for o in objects if o["kind"] == "Job"], [])

    def test_workers_stopped_stops_the_command_pods_and_the_inventory_pod(self):
        objects = self.overlay_with("roles", "workers-stopped")
        self.assertEqual(first(objects, "Deployment", "incus-worker")["spec"]["replicas"], 0)
        self.assertEqual(first(objects, "Deployment", "incus-worker-inventory")["spec"]["replicas"], 0)


class NatsJetStreamInMemory(unittest.TestCase):
    """JetStream on, memory only, for the chat cap's bucket (titan-ops features/public-site/design.md#chat-assistant)."""

    def test_memory_store_below_the_container_limit_and_no_file_store(self):
        values = yaml_file(BASE / "nats" / "values.yaml")
        jetstream = values["config"]["jetstream"]
        self.assertTrue(jetstream["enabled"])
        self.assertFalse(jetstream["fileStore"]["enabled"])
        self.assertTrue(jetstream["memoryStore"]["enabled"])
        self.assertEqual(jetstream["memoryStore"]["maxSize"], "32Mi")
        self.assertEqual(values["container"]["merge"]["resources"]["limits"]["memory"], "128Mi")


class DevChat(unittest.TestCase):
    """The assistant of the landing pages (base/chat): its own database and role, and /api/chat of the site's host."""

    def test_the_database_chat_belongs_to_the_role_chat_beside_the_test_role(self):
        objects = render("titan-db")
        self.assertEqual(first(objects, "Database", "chat")["spec"]["owner"], "chat")
        roles = {r["name"]: r for r in first(objects, "Cluster", "titan-db")["spec"]["managed"]["roles"]}
        self.assertEqual(sorted(roles), ["chat", "titan_it"])
        self.assertEqual(roles["chat"]["passwordSecret"], {"name": "chat-db-credentials"})
        self.assertNotIn("createdb", roles["chat"])

    def test_only_api_chat_of_the_site_host_goes_to_the_assistant_first(self):
        rules = first(render("chat"), "Ingress", "chat")["spec"]["rules"]
        site_rules = first(render("site"), "Ingress", "site")["spec"]["rules"]
        self.assertEqual([r["host"] for r in rules], [r["host"] for r in site_rules])
        ingress = first(render("chat"), "Ingress", "chat")
        self.assertEqual(ingress["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.priority"], "100")
        paths = rules[0]["http"]["paths"]
        self.assertEqual([(p["path"], p["pathType"], p["backend"]["service"]["name"]) for p in paths],
                         [("/api/chat", "Exact", "chat")])

    def test_two_pods_share_the_cap_in_nats_and_read_their_key_and_database_from_the_bootstrap_secret(self):
        objects = render("chat")
        deployment = first(objects, "Deployment", "chat")
        self.assertEqual(deployment["spec"]["replicas"], 2)
        self.assertEqual([o for o in objects if o["kind"] == "HorizontalPodAutoscaler"], [])
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["envFrom"], [{"secretRef": {"name": "landing-chat-secrets"}}])
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env["NATS_URL"], control_plane_env()["Nats__Url"])
        self.assertIn("landing-chat-secrets", (LIMA / "scripts" / "bootstrap-secrets.sh").read_text())
        self.assertIn("chat-db-credentials", (LIMA / "scripts" / "bootstrap-secrets.sh").read_text())


def yaml_text(text):
    as_json = subprocess.run(["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load(STDIN.read))"],
                             input=text, capture_output=True, text=True, check=True).stdout
    return json.loads(as_json)


def yaml_file(path):
    return yaml_text(path.read_text())


def mounts_of(objects, deployment, container):
    spec = first(objects, "Deployment", deployment)["spec"]["template"]["spec"]
    volumes = {v["name"]: v for v in spec.get("volumes", [])}
    found = [c for c in spec["containers"] if c["name"] == container][0]
    return [(m["mountPath"], m.get("subPath"), volumes[m["name"]]) for m in found.get("volumeMounts", [])]


class DevS3(unittest.TestCase):
    """SeaweedFS in titan-k3s over TLS, with its data on a folder of the host machine (docs/topology.md#s3)."""

    def test_cnpg_reaches_s3_at_the_shared_endpoint_and_trusts_the_ca(self):
        configuration = first(render("titan-db"), "ObjectStore", "titan-db-backup")["spec"]["configuration"]
        self.assertEqual(configuration["endpointURL"], S3_ENDPOINT)
        self.assertEqual(configuration["endpointCA"], {"name": "s3-ca", "key": "ca.crt"})

    def test_the_control_plane_and_the_worker_trust_the_ca_from_the_system_store(self):
        # One more file in /etc/ssl/certs, so the image's own CAs stay; .NET and Go are expected to read every file there.
        for app in ("control-plane", "incus-worker"):
            mounts = mounts_of(render(app), app, app)
            self.assertIn((CA_FILE, "ca.crt", {"name": "s3-ca", "secret": {"secretName": "s3-ca"}}), mounts, app)

    def test_no_dev_manifest_names_r2(self):
        for app in sorted(p.name for p in GITOPS.iterdir() if (p / "kustomization.yaml").exists()):
            text = subprocess.run(["kubectl", "kustomize", str(GITOPS / app)], capture_output=True, text=True, check=True).stdout
            self.assertNotIn("r2.cloudflarestorage", text, app)

    def test_seaweedfs_serves_s3_over_tls_with_the_bootstrap_secrets(self):
        objects = render("seaweedfs")
        container = containers(objects, "seaweedfs")[0]
        args = " ".join(container.get("command", []) + container.get("args", []))
        for flag in ("-s3", "-s3.cert.file=/etc/seaweedfs/tls/tls.crt", "-s3.key.file=/etc/seaweedfs/tls/tls.key",
                     "-s3.config=/etc/seaweedfs/s3/s3.json", "-dir=/data"):
            self.assertIn(flag, args.split())
        secrets = {v["secret"]["secretName"] for v in first(objects, "Deployment", "seaweedfs")["spec"]["template"]["spec"]["volumes"]
                   if "secret" in v}
        self.assertEqual(secrets, {"seaweedfs-tls", "seaweedfs-s3-config"})

    def test_seaweedfs_memory_is_bounded(self):
        # A VM backup (670 MB, multipart from Incus) got SeaweedFS OOM-killed at 512 MiB with no bound on the Go heap
        # or on uploads in flight; measured 2026-10-26 on dev.
        container = containers(render("seaweedfs"), "seaweedfs")[0]
        args = container.get("args", [])
        for flag in ("-s3.concurrentUploadLimitMB=64", "-filer.concurrentUploadLimitMB=64", "-volume.concurrentUploadLimitMB=64"):
            self.assertIn(flag, args)
        env = {e["name"]: e.get("value") for e in container.get("env", [])}
        self.assertEqual(env.get("GOMEMLIMIT"), "350MiB")
        self.assertEqual(container["resources"]["limits"]["memory"], "640Mi")

    def test_readiness_does_not_open_tls_connections_it_never_finishes(self):
        probe = containers(render("seaweedfs"), "seaweedfs")[0]["readinessProbe"]
        self.assertEqual(probe.get("httpGet", {}).get("port"), "master")

    def test_seaweedfs_data_is_the_folder_titan_k3s_mounts_from_the_mac(self):
        mounts = yaml_file(LIMA / "macos" / "titan-k3s.yaml")["mounts"]
        self.assertEqual(len(mounts), 1, mounts)
        self.assertEqual(mounts[0]["location"], "~/.local/share/titan-local-cluster/s3")
        self.assertTrue(mounts[0]["writable"])
        data = [v for _, _, v in mounts_of(render("seaweedfs"), "seaweedfs", "seaweedfs") if "hostPath" in v]
        # Directory, not DirectoryOrCreate: without the mount the pod must fail, not write into the VM's disk.
        self.assertEqual(data, [{"name": "data", "hostPath": {"path": mounts[0]["mountPoint"], "type": "Directory"}}])

    def test_the_nodeport_is_the_endpoints_port(self):
        service = first(render("seaweedfs"), "Service", "seaweedfs-s3")["spec"]
        self.assertEqual(service["type"], "NodePort")
        self.assertEqual([p["nodePort"] for p in service["ports"]], [int(S3_ENDPOINT.rsplit(":", 1)[1])])

    def test_the_bucket_job_makes_the_buckets_the_control_plane_reads(self):
        job = first(render("seaweedfs"), "Job", "seaweedfs-bucket")
        script = " ".join(job["spec"]["template"]["spec"]["containers"][0]["args"])
        for setting in ("BackupTarget__Bucket", "FunctionCode__Bucket"):
            self.assertIn("s3.bucket.create -name " + control_plane_env()[setting], script)
        self.assertEqual(job["metadata"]["annotations"]["argocd.argoproj.io/hook"], "PostSync")

    def test_seaweedfs_is_an_application_synced_before_the_database(self):
        found = {name: (file, path) for file, name, path in applications()}
        self.assertEqual(found.get("seaweedfs", ("", ""))[1], "gitops/seaweedfs")
        wave = lambda name: int(re.search(r'sync-wave:\s*"(-?\d+)"', (GITOPS / "apps" / found[name][0]).read_text()).group(1))
        self.assertLess(wave("seaweedfs"), wave("titan-db-local"))


class DevDatabases(unittest.TestCase):
    """titan-db's databases: Keycloak's is a Database object, not initdb's postInitSQL (a restored cluster runs no initdb),
    and only their owner creates in schema public."""

    def test_keycloak_database_is_declared_on_titan_db_and_never_dropped(self):
        objects = render("titan-db")
        spec = first(objects, "Database", "keycloak")["spec"]
        self.assertEqual((spec["name"], spec["owner"], spec["cluster"]["name"]), ("keycloak", "titan", "titan-db"))
        self.assertEqual((spec["ensure"], spec["databaseReclaimPolicy"]), ("present", "retain"))
        self.assertNotIn("postInitSQL", first(objects, "Cluster", "titan-db")["spec"]["bootstrap"].get("initdb", {}))

    def test_only_the_owner_creates_objects_in_public(self):
        # PostgreSQL 15 lets only the database owner (titan) and superusers create in schema public; a grant TO PUBLIC, in
        # any of initdb's SQL lists, would let every role that can connect in.
        initdb = first(render("titan-db", root=BASE), "Cluster", "titan-db")["spec"]["bootstrap"]["initdb"]
        lists = ("postInitSQL", "postInitTemplateSQL", "postInitApplicationSQL")
        # SQL from a ConfigMap or Secret (the *Refs lists) is not in the render, so none may hide a grant there.
        self.assertEqual([key + "Refs" for key in lists if key + "Refs" in initdb], [])
        sql = [s for key in lists for s in initdb.get(key, [])]
        self.assertEqual([s for s in sql if re.search(r"\bGRANT\b[^;]*\bTO\b[^;]*\bPUBLIC\b", s, re.IGNORECASE)], [])


class RestorePath(unittest.TestCase):
    """base's restore component, as an environment being rebuilt adds it (no dev overlay does: dev starts empty). The
    cluster reads the archive the last cluster wrote and writes under another name: barman refuses a non-empty archive,
    and a cluster that read and wrote one name would restore from a stale archive or stop archiving."""

    def test_a_restore_reads_one_name_and_writes_another_in_the_same_object_store(self):
        spec = first(render("restore", TESTS), "Cluster", "titan-db")["spec"]
        self.assertEqual(list(spec["bootstrap"]), ["recovery"])
        source = [c for c in spec["externalClusters"] if c["name"] == spec["bootstrap"]["recovery"]["source"]][0]
        read, write = source["plugin"]["parameters"], spec["plugins"][0]["parameters"]
        self.assertEqual(read["barmanObjectName"], write["barmanObjectName"])
        self.assertNotEqual(read["serverName"], write["serverName"])


class DevWaves(unittest.TestCase):
    """Root's sync waves order the apps only when ArgoCD can read an Application's health: without the check, each wave
    is applied as soon as the one before it is created, Healthy or not."""

    def test_argocd_reads_the_health_of_an_application_and_of_a_database(self):
        # The HelmChart k3s.sh writes, read as YAML down to the chart's values: a key under the wrong parent fails here.
        script = (LIMA / "provision" / "k3s.sh").read_text()
        chart = re.search(r"manifests/argocd\.yaml <<YAML\n(.*?)\nYAML\n", script, re.DOTALL).group(1)
        cm = yaml_text(yaml_text(chart)["spec"]["valuesContent"])["configs"]["cm"]
        self.assertIn("hs.status = obj.status.health.status", cm["resource.customizations.health.argoproj.io_Application"])
        self.assertIn("obj.status.applied == true", cm["resource.customizations.health.postgresql.cnpg.io_Database"])


def overlay_image(app):
    """The image an overlay sets: its single `images` entry's newName (else the entry name) and newTag."""
    text = (GITOPS / app / "kustomization.yaml").read_text().split("\nimages:\n", 1)[1]
    name = re.search(r"newName:\s*(\S+)", text) or re.search(r"-\s*name:\s*(\S+)", text)
    return name.group(1) + ":" + re.search(r'newTag:\s*"([^"]+)"', text).group(1)


def realm_users(base_dir):
    """Users and realm roles a realm import of base/keycloak declares: the JSON of its ConfigMap of the same name."""
    out = subprocess.run(["kubectl", "kustomize", str(GITOPS.parent / "base" / "keycloak" / base_dir)],
                         capture_output=True, text=True, check=True).stdout
    as_json = subprocess.run(
        ["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_stream(STDIN.read).compact)"],
        input=out, capture_output=True, text=True, check=True).stdout
    for obj in json.loads(as_json):
        if obj["kind"] == "ConfigMap" and obj["metadata"]["name"] == "keycloak-" + base_dir:
            realm = json.loads(next(iter(obj["data"].values())))
            roles = [role["name"] for role in realm.get("roles", {}).get("realm", [])]
            return roles, {user["username"]: user.get("realmRoles", []) for user in realm["users"]}
    raise AssertionError("no ConfigMap in base/keycloak/" + base_dir)


class TestAccounts(unittest.TestCase):
    """The control plane approves on sign-in only accounts with the realm role auto-approve; every other signup waits
    for an admin. The test accounts carry it, or on an empty database nobody could approve anybody
    (titan-ops architecture/tenancy-and-admin.md#approval-is-activation)."""

    def test_the_realm_declares_the_role(self):
        roles, _ = realm_users("realm-import")
        self.assertIn("auto-approve", roles)

    def test_every_test_account_carries_it(self):
        _, users = realm_users("realm-import")
        _, second = realm_users("realm-import-beta-user-2")
        users.update(second)
        self.assertEqual(sorted(users), ["admin-test", "beta-user", "beta-user-2"])
        for name, roles in users.items():
            self.assertIn("auto-approve", roles, name)


class DevImages(unittest.TestCase):
    """An `images` entry matches the name base/<app> gives the image. An entry with another name matches nothing, and
    dev silently runs the base's placeholder image."""

    APPS = ["control-plane", "incus-worker", "cloud-console", "admin-portal", "site"]

    def test_every_openvicloud_image_rendered_is_the_overlay_image(self):
        for app in self.APPS:
            wanted = overlay_image(app)
            rendered = set()
            for obj in render(app):
                spec = obj.get("spec", {})
                pod = spec.get("template", {}).get("spec") or spec.get("jobTemplate", {}).get("spec", {}).get(
                    "template", {}).get("spec") or {}
                for container in pod.get("containers", []) + pod.get("initContainers", []):
                    if container["image"].startswith("ghcr.io/openvicloud/"):
                        rendered.add(container["image"])
            self.assertEqual(rendered, {wanted}, app)


TITAN_REMOTE_BASE = re.compile(r"OpenViCloud/titan-ops(?:\.git)?//")
# Split, so the CI step "No URL into private titan-ops" does not read these fixtures as links.
TITAN_OPS_URL = "https://github.com/OpenViCloud/" + "titan-ops"
TITAN_SOURCE = re.compile(r"""repoURL:\s*["']?https://github\.com/OpenViCloud/titan-ops(?:\.git)?["']?\s*$""", re.MULTILINE)


def titan_reads(text):
    """How many times a manifest makes kustomize or ArgoCD read titan-ops: a remote base or an Application source."""
    return len(TITAN_REMOTE_BASE.findall(text)) + len(TITAN_SOURCE.findall(text))


class NoTitanRead(unittest.TestCase):
    """The local cluster builds without OpenViCloud/titan-ops, which is private: everything ArgoCD renders here comes
    from base/ and gitops/ of this repository (docs/topology.md#titan-integration).
    A keyword naming a titan-ops doc in a comment stays; people read it, not a render."""

    def test_the_check_sees_both_kinds_of_read(self):
        self.assertEqual(titan_reads("  - " + TITAN_OPS_URL + "//gitops/x/overlays/prd?ref=" + "1" * 40), 1)
        self.assertEqual(titan_reads("    - repoURL: " + TITAN_OPS_URL + "\n      targetRevision: main"), 1)
        self.assertEqual(titan_reads("    repoURL: '" + TITAN_OPS_URL + ".git'"), 1)
        self.assertEqual(titan_reads("# titan-ops architecture/platform-infra.md#gitops-flow"), 0)

    def test_no_manifest_reads_titan_ops(self):
        manifests = [path for path in sorted(list(GITOPS.parent.rglob("*.yaml")) + list(GITOPS.parent.rglob("*.yml")))
                     if ".git" not in path.parts]
        self.assertGreater(len(manifests), 20)
        offenders = [str(path.relative_to(GITOPS.parent)) for path in manifests if titan_reads(path.read_text())]
        self.assertEqual(offenders, [])


class DevClusterIdRename(unittest.TestCase):
    """The cluster id was local-mac until 2026-10-27. A PreSync hook of the control plane moves a dev database's rows to
    local in the same sync that rolls the control plane onto the new id, so no command meets a cluster that is gone."""

    def job(self):
        jobs = [o for o in render("control-plane") if o["kind"] == "Job" and o["metadata"]["name"] == "control-plane-rename-cluster-id"]
        self.assertEqual(len(jobs), 1)
        return jobs[0]

    def test_runs_after_the_migration_before_and_after_the_control_plane_rolls(self):
        notes = self.job()["metadata"]["annotations"]
        # PreSync: before the new control plane starts. PostSync again: rows the old pods wrote while PreSync ran.
        self.assertEqual(notes["argocd.argoproj.io/hook"], "PreSync,PostSync")
        migrate = first(render("control-plane"), "Job", "control-plane-migrate")["metadata"]["annotations"]
        self.assertGreater(int(notes["argocd.argoproj.io/sync-wave"]), int(migrate.get("argocd.argoproj.io/sync-wave", "0")))

    def test_one_statement_moves_every_table_keyed_by_cluster(self):
        container = self.job()["spec"]["template"]["spec"]["containers"][0]
        script = [e["value"] for e in container["env"] if e["name"] == "SQL"][0]
        self.assertIn('psql -v ON_ERROR_STOP=1 -At -c "$SQL"', " ".join(container["args"]))
        for table in ("vms", "volumes", "networks", "load_balancers", "provider_commands", "vm_template_clusters"):
            self.assertIn(f"UPDATE core.{table} SET cluster_id = 'local' WHERE cluster_id = 'local-mac'", script, table)
        self.assertIn("DELETE FROM core.vm_template_clusters", script)
        sql = script[script.index("WITH "):]
        self.assertEqual(sql.count(";"), 1, "one statement: all rows move or none")

    def run_script(self, psql_body):
        container = self.job()["spec"]["template"]["spec"]["containers"][0]
        with tempfile.TemporaryDirectory() as tmp:
            fake = pathlib.Path(tmp) / "psql"
            fake.write_text("#!/bin/sh\n" + psql_body + "\n")
            fake.chmod(0o755)
            env = {"PATH": f"{tmp}:/usr/bin:/bin", "SQL": "SELECT 1;",
                   "ConnectionStrings__Titan": "Host=h;Port=5432;Database=titan;Username=titan;Password=abc123"}
            return subprocess.run(["sh", "-c", container["args"][0]], env=env, capture_output=True, text=True)

    def test_a_failed_psql_fails_the_job(self):
        # A failing PreSync run stops the sync, so the control plane does not roll onto local with the rows still under
        # local-mac; a failing PostSync run marks the sync failed.
        self.assertNotEqual(self.run_script('echo "could not connect" >&2; exit 2').returncode, 0)

    def test_a_working_psql_reports_the_count(self):
        out = self.run_script('[ "$PGHOST" = h ] && [ "$PGUSER" = titan ] && [ "$PGPASSWORD" = abc123 ] && echo 24')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("24", out.stdout)

    def test_reads_the_connection_the_migration_reads(self):
        env = self.job()["spec"]["template"]["spec"]["containers"][0]["envFrom"]
        self.assertIn({"secretRef": {"name": "control-plane-db"}}, env)

    def test_base_has_no_such_job(self):
        base = subprocess.run(["kubectl", "kustomize", str(GITOPS.parent / "base" / "control-plane")], capture_output=True,
                              text=True, check=True).stdout
        self.assertNotIn("rename-cluster-id", base)


class RunnerIsAnApplication(unittest.TestCase):
    """Root syncs the regression runner like any app, so a rebuilt cluster has its CronJobs with no step by hand
    (docs/topology.md#titan-integration)."""

    def test_root_deploys_the_runner_beside_the_test_accounts(self):
        app = yaml_file(GITOPS / "apps" / "regression-runner.yaml")
        self.assertEqual(app["metadata"]["name"], "regression-runner-local")
        self.assertEqual(app["spec"]["source"]["path"], "gitops/regression-runner")
        # The pod reads the test-account passwords by secretKeyRef: they are in Keycloak's namespace.
        self.assertEqual(app["spec"]["destination"]["namespace"], "titan-auth-dev")

    def test_both_lanes_never_run_on_a_schedule(self):
        objects = render("regression-runner")
        for name in ("titan-regression", "titan-regression-b"):
            self.assertIs(first(objects, "CronJob", name)["spec"]["suspend"], True)


class DevMeterTick(unittest.TestCase):
    """Dev's meter ticks every minute so billing tests wait a minute, not ten; the runner prices a usage line by the
    same tick, and base, which prd builds on, keeps the control plane's default
    (titan-ops features/billing/metering/design.md#meters)."""

    def test_the_control_plane_ticks_every_minute(self):
        self.assertEqual(control_plane_env().get("BillingMeter__IntervalMinutes"), "1")

    def test_both_lanes_read_the_tick_the_control_plane_runs(self):
        tick = control_plane_env()["BillingMeter__IntervalMinutes"]
        objects = render("regression-runner")
        for name in ("titan-regression", "titan-regression-b"):
            env = first(objects, "CronJob", name)["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]
            self.assertEqual([e.get("value") for e in env if e["name"] == "METER_INTERVAL_MINUTES"], [tick], name)

    def test_base_sets_no_tick(self):
        for app in ("control-plane", "regression-runner"):
            text = "\n".join(p.read_text() for p in (BASE / app).glob("*.yaml"))
            self.assertNotIn("BillingMeter__IntervalMinutes", text, app)
            self.assertNotIn("METER_INTERVAL_MINUTES", text, app)


def alert(name):
    values = yaml_file(BASE / "monitoring" / "vmalert-values.yaml")
    rules = [r for g in values["server"]["config"]["alerts"]["groups"] for r in g["rules"] if r["alert"] == name]
    if len(rules) != 1:
        raise AssertionError(f"{len(rules)} alerts named {name}")
    return rules[0]


class StoredTextAlerts(unittest.TestCase):
    """The alerts of the job that looks for stored attacks (titan-ops architecture/background-jobs.md#stored-text-scan)."""

    def test_a_finding_is_one_alert_whichever_pods_report_it(self):
        # Every control plane pod exports the same findings. Without the aggregation a rolled pod changes the labels, which
        # resolves the alert and fires it again; without the window a scrape missed during a roll does the same.
        expr = alert("StoredTextFinding")["expr"]
        self.assertRegex(expr, r"max by \(finding, table, column, row, kind\)")
        self.assertIn("last_over_time(titan_stored_text_finding[10m])", expr)
        self.assertNotIn("for", alert("StoredTextFinding"))

    def test_the_message_names_the_place_and_the_id_to_accept(self):
        summary = alert("StoredTextFinding")["annotations"]["summary"]
        for label in ("finding", "table", "column", "row", "kind"):
            self.assertIn("{{ $labels.%s }}" % label, summary)

    def test_a_scan_that_never_succeeded_or_whose_cronjob_is_gone_is_stale_too(self):
        expr = alert("StoredTextScanStale")["expr"]
        name = 'cronjob="control-plane-job-stored-text-scan"'
        self.assertIn("kube_cronjob_status_last_successful_time{%s}" % name, expr)
        self.assertIn("or kube_cronjob_created{%s}" % name, expr)
        self.assertIn("absent(kube_cronjob_created{%s})" % name, expr)


class ScheduledJobs(unittest.TestCase):
    """The control plane's background jobs run when a CronJob calls POST /internal/jobs/{job}, so one pod runs each pass
    however many pods there are; the IPv6 route seed runs after every sync from a PostSync hook
    (titan-ops architecture/background-jobs.md#background-jobs)."""

    JOBS = {"meter", "backup-schedule", "backup-status", "template-sync-never-asked", "idempotency-cleanup",
            "provider-command-retention", "vm-metric-retention", "usage-record-retention", "wallet-sweep",
            "default-network-backfill", "function-code-cleanup", "function-hostname-expiry", "stored-text-scan"}

    @staticmethod
    def job_of(cronjob):
        pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        return pod, " ".join(pod["containers"][0]["command"])

    def cronjobs(self, root):
        objects = render("control-plane", root)
        return {o["metadata"]["name"]: o for o in objects
                if o["kind"] == "CronJob" and o["metadata"]["name"].startswith("control-plane-job-")}

    def test_every_job_has_a_cronjob_that_calls_its_route(self):
        for root in (BASE, GITOPS):
            cronjobs = self.cronjobs(root)
            self.assertEqual({n.removeprefix("control-plane-job-") for n in cronjobs}, self.JOBS, root)
            for name, cronjob in cronjobs.items():
                _, command = self.job_of(cronjob)
                self.assertIn(f"http://control-plane/internal/jobs/{name.removeprefix('control-plane-job-')}", command)

    def test_a_pass_never_overlaps_never_hangs_a_missed_one_is_dropped_and_a_failed_one_stays(self):
        for name, cronjob in self.cronjobs(GITOPS).items():
            spec = cronjob["spec"]
            pod, command = self.job_of(cronjob)
            self.assertEqual(spec["concurrencyPolicy"], "Forbid", name)
            self.assertIn("startingDeadlineSeconds", spec, name)
            # A failed Job stays for kubectl get jobs (failedJobsHistoryLimit), not deleted by a TTL.
            self.assertNotIn("ttlSecondsAfterFinished", spec["jobTemplate"]["spec"], name)
            deadline = spec["jobTemplate"]["spec"]["activeDeadlineSeconds"]
            self.assertIn("--fail-with-body", command, name)
            max_time = int(command.split("--max-time ")[1].split()[0])
            self.assertLess(max_time, deadline, name)

    def test_the_invoice_run_never_hangs_a_failed_one_stays_and_a_missed_one_runs_late_in_its_month(self):
        for root in (BASE, GITOPS):
            cronjob = next(o for o in render("control-plane", root)
                           if o["kind"] == "CronJob" and o["metadata"]["name"] == "control-plane-invoice-generation")
            spec = cronjob["spec"]
            pod, command = self.job_of(cronjob)
            self.assertEqual(spec["concurrencyPolicy"], "Forbid", root)
            self.assertNotIn("ttlSecondsAfterFinished", spec["jobTemplate"]["spec"], root)
            self.assertEqual(pod["restartPolicy"], "Never", root)
            deadline = spec["jobTemplate"]["spec"]["activeDeadlineSeconds"]
            self.assertIn("--fail-with-body", command, root)
            self.assertLess(int(command.split("--max-time ")[1].split()[0]), deadline, root)
            # Runs on the 1st; a start on the 28th at the latest still invoices the previous month.
            self.assertLessEqual(spec["startingDeadlineSeconds"], 27 * 24 * 3600, root)
            self.assertGreater(spec["startingDeadlineSeconds"], 24 * 3600, root)

    def test_the_trigger_pods_are_platform_with_a_memory_ceiling_and_no_cpu_limit(self):
        objects = render("control-plane")
        cronjobs = [o for o in objects if o["kind"] == "CronJob"]
        self.assertIn("control-plane-invoice-generation", [c["metadata"]["name"] for c in cronjobs])
        for cronjob in cronjobs:
            pod, _ = self.job_of(cronjob)
            self.assertEqual(pod.get("priorityClassName"), "titan-platform", cronjob["metadata"]["name"])
            limits = pod["containers"][0]["resources"]["limits"]
            self.assertIn("memory", limits, cronjob["metadata"]["name"])
            self.assertNotIn("cpu", limits, cronjob["metadata"]["name"])

    @staticmethod
    def minutes_between_runs(schedule):
        minute = schedule.split()[0]
        if minute == "*":
            return 1
        return int(minute.removeprefix("*/"))

    def test_the_meter_runs_every_bucket_of_the_tick_it_bills(self):
        # Base, which prd builds on, keeps the control plane's default tick of 10 minutes; dev ticks every minute
        # (DevMeterTick). A schedule that divides 60 keeps to the bucket boundaries; a longer gap than the tick bills less.
        for root, tick in ((BASE, 10), (GITOPS, int(control_plane_env()["BillingMeter__IntervalMinutes"]))):
            schedule = self.cronjobs(root)["control-plane-job-meter"]["spec"]["schedule"]
            gap = self.minutes_between_runs(schedule)
            self.assertEqual(60 % gap, 0, schedule)
            self.assertLessEqual(gap, tick, (root, schedule))

    def test_the_wallet_sweep_runs_as_often_as_its_health_check_expects_and_ends_before_the_next(self):
        # /healthz/wallet reads WalletSweeper__IntervalSeconds to know when a pass is late, and its pending threshold is
        # twice StaleAfter + Interval: a schedule apart from that number makes the check lie in one direction or the other
        # (titan-ops features/billing/wallet/design.md#wallet-sweeper). No pod sweeps on a timer, so without this CronJob
        # a lost notify is never applied.
        for root in (BASE, GITOPS):
            env = {e["name"]: e.get("value")
                   for c in containers(render("control-plane", root), "control-plane") for e in c["env"]}
            self.assertNotIn("WalletSweeper__Enabled", env, root)
            interval = int(env["WalletSweeper__IntervalSeconds"])
            cronjob = self.cronjobs(root)["control-plane-job-wallet-sweep"]
            self.assertEqual(self.minutes_between_runs(cronjob["spec"]["schedule"]) * 60, interval, root)
            self.assertLess(cronjob["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"], interval, root)

    def test_the_stored_text_scan_is_missed_twice_before_its_alert_fires(self):
        # Every 2 hours, and the alert waits long enough that one failed or dropped pass is no alert
        # (titan-ops architecture/background-jobs.md#stored-text-scan).
        for root in (BASE, GITOPS):
            schedule = self.cronjobs(root)["control-plane-job-stored-text-scan"]["spec"]["schedule"]
            minute, hour = schedule.split()[:2]
            self.assertTrue(minute.isdigit(), schedule)
            every = int(hour.removeprefix("*/"))
            self.assertEqual(every, 2, schedule)
            limit = re.search(r"> (\d+) \* 3600", alert("StoredTextScanStale")["expr"])
            self.assertGreater(int(limit.group(1)), 2 * every)
            self.assertLess(int(limit.group(1)), 3 * every)

    def test_only_the_default_network_backfill_is_suspended(self):
        # Run by hand once at release with kubectl create job --from=cronjob/...; no schedule ever runs it
        # (titan-ops features/network/design.md#default-network).
        for root in (BASE, GITOPS):
            suspended = {name for name, cronjob in self.cronjobs(root).items() if cronjob["spec"].get("suspend")}
            self.assertEqual(suspended, {"control-plane-job-default-network-backfill"}, root)

    def test_the_ipv6_route_seed_runs_after_every_sync(self):
        job = first(render("control-plane"), "Job", "control-plane-ipv6-route-seed")
        self.assertEqual(job["metadata"]["annotations"]["argocd.argoproj.io/hook"], "PostSync")
        command = " ".join(job["spec"]["template"]["spec"]["containers"][0]["command"])
        self.assertIn("http://control-plane/internal/jobs/ipv6-route-seed", command)
        self.assertIn("--fail-with-body", command)

    def test_every_call_sends_a_json_body(self):
        # The route reads a request object, so a POST without a JSON content type gets 415 before it runs a pass.
        for root in (BASE, GITOPS):
            commands = {name: self.job_of(cronjob)[1] for name, cronjob in self.cronjobs(root).items()}
            seed = first(render("control-plane", root), "Job", "control-plane-ipv6-route-seed")
            commands["control-plane-ipv6-route-seed"] = " ".join(seed["spec"]["template"]["spec"]["containers"][0]["command"])
            for name, command in commands.items():
                self.assertIn('-H "Content-Type: application/json"', command, (root, name))
                self.assertIn("-d '{}'", command, (root, name))


class RunnerTrustsExtraCa(unittest.TestCase):
    """Behind a TLS-inspecting proxy the runner's npm needs the host's CA; without ConfigMap titan-extra-ca the runner runs as
    before, with no variable set, since node warns at every start when NODE_EXTRA_CA_CERTS names a missing file
    (docs/topology.md#extra-ca)."""

    @classmethod
    def setUpClass(cls):
        cls.objects = render("regression-runner")

    def test_both_lanes_mount_the_ca_configmap_optional_and_read_only(self):
        for name in ("titan-regression", "titan-regression-b"):
            pod = first(self.objects, "CronJob", name)["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            volumes = [v for v in pod["volumes"] if v["name"] == "extra-ca"]
            self.assertEqual(volumes, [{"name": "extra-ca", "configMap": {"name": "titan-extra-ca", "optional": True}}], name)
            container = pod["containers"][0]
            mounts = [m for m in container["volumeMounts"] if m["name"] == "extra-ca"]
            self.assertEqual(mounts, [{"name": "extra-ca", "mountPath": "/extra-ca", "readOnly": True}], name)
            self.assertNotIn("NODE_EXTRA_CA_CERTS", [e["name"] for e in container["env"]], name)

    def test_run_sh_sets_the_variable_only_when_the_file_has_content_and_before_npm(self):
        run_sh = first(self.objects, "ConfigMap", "titan-regression-runner")["data"]["run.sh"]
        guard = ("if [ -s /extra-ca/extra-ca.crt ]; then\n"
                 "  export NODE_EXTRA_CA_CERTS=/extra-ca/extra-ca.crt\n"
                 "fi\n")
        self.assertEqual(run_sh.count(guard), 1)
        self.assertEqual(run_sh.count("NODE_EXTRA_CA_CERTS"), 1, "set only inside the guard")
        self.assertLess(run_sh.index(guard), run_sh.index("npm install"))


class RunnerGrep(unittest.TestCase):
    """REGRESSION_GREP, set by run-module.sh of OpenViCloud/titan-regression, runs only the tests whose title matches it,
    to rerun the cases a serial describe skipped after a failure; unset or empty, every test runs."""

    @classmethod
    def setUpClass(cls):
        cls.run_sh = first(render("regression-runner"), "ConfigMap", "titan-regression-runner")["data"]["run.sh"]

    def playwright_args(self, grep):
        """The arguments npx gets from the lines of run.sh that start Playwright, run with a stand-in npx."""
        start = self.run_sh.index("grep_args=()")
        end = self.run_sh.index("\n", self.run_sh.index("npx playwright test"))
        block = self.run_sh[start:end].replace("node /runner/redact.js", "cat")
        with tempfile.TemporaryDirectory() as bin_dir:
            npx = pathlib.Path(bin_dir) / "npx"
            npx.write_text('#!/usr/bin/env bash\nprintf \'%s\\n\' "$@"\n')
            npx.chmod(0o755)
            env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
            if grep is not None:
                env["REGRESSION_GREP"] = grep
            out = subprocess.run(["bash", "-c", "set -u\n" + block], env=env, capture_output=True, text=True, check=True)
        return [line for line in out.stdout.splitlines() if not line.startswith("GREP ")]

    def test_without_the_variable_every_test_runs(self):
        self.assertEqual(self.playwright_args(None), ["playwright", "test"])
        self.assertEqual(self.playwright_args(""), ["playwright", "test"])

    def test_the_variable_passes_as_one_grep_argument(self):
        self.assertEqual(self.playwright_args("VM-24|NET-30 port 80"),
                         ["playwright", "test", "--grep", "VM-24|NET-30 port 80"])

    def test_the_log_says_which_tests_it_chose(self):
        self.assertIn('echo "GREP $REGRESSION_GREP"', self.run_sh)


class WorkerTrustsExtraCa(unittest.TestCase):
    """Behind a TLS-inspecting proxy the worker cannot download a template's image (x509: certificate signed by unknown
    authority): it trusts only its image's store. Dev's command pods mount ConfigMap titan-extra-ca, optional, and Go reads
    SSL_CERT_DIR besides its bundle file; without the ConfigMap the folder is empty and nothing changes. Prd's base gets none
    (docs/topology.md#extra-ca)."""

    def test_dev_command_pods_mount_the_ca_configmap_optional_and_read_only(self):
        pod = first(render("incus-worker"), "Deployment", "incus-worker")["spec"]["template"]["spec"]
        volumes = [v for v in pod["volumes"] if v["name"] == "extra-ca"]
        self.assertEqual(volumes, [{"name": "extra-ca", "configMap": {"name": "titan-extra-ca", "optional": True}}])
        container = pod["containers"][0]
        mounts = [m for m in container["volumeMounts"] if m["name"] == "extra-ca"]
        self.assertEqual(mounts, [{"name": "extra-ca", "mountPath": "/extra-ca", "readOnly": True}])
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env["SSL_CERT_DIR"], "/etc/ssl/certs:/extra-ca")

    def test_a_patch_keeps_the_workers_own_volumes_and_env(self):
        container = first(render("incus-worker"), "Deployment", "incus-worker")["spec"]["template"]["spec"]["containers"][0]
        base = first(render("incus-worker", root=BASE), "Deployment", "incus-worker")["spec"]["template"]["spec"]["containers"][0]
        self.assertLessEqual({e["name"] for e in base["env"]}, {e["name"] for e in container["env"]})
        self.assertLessEqual({m["name"] for m in base.get("volumeMounts", [])}, {m["name"] for m in container["volumeMounts"]})

    def test_prd_base_does_not_mount_it(self):
        for deployment in [o for o in render("incus-worker", root=BASE) if o["kind"] == "Deployment"]:
            pod = deployment["spec"]["template"]["spec"]
            self.assertNotIn("extra-ca", [v["name"] for v in pod.get("volumes", [])])
            self.assertNotIn("SSL_CERT_DIR", [e["name"] for c in pod["containers"] for e in c.get("env", [])])


class NoFakeService(unittest.TestCase):
    def test_reads_the_applications(self):
        names = [name for _, name, _ in applications()]
        self.assertIn("root-local", names)
        self.assertIn("control-plane-local", names)

    def test_no_application_is_named_after_one_os(self):
        # One dev environment on macOS or Ubuntu: the names ArgoCD shows must not say which.
        names = [name for _, name, _ in applications()]
        self.assertEqual([n for n in names if "mac" in n or "ubuntu" in n or "linux" in n], [])

    def test_no_application_deploys_a_fake(self):
        offenders = [f"{file}: {name} {path}" for file, name, path in applications() if FAKE.search(name + " " + path)]
        self.assertEqual(offenders, [])

    def test_no_app_directory_is_a_fake(self):
        directories = [d.name for d in GITOPS.iterdir() if d.is_dir()]
        self.assertIn("control-plane", directories)
        self.assertEqual([d for d in directories if FAKE.search(d)], [])


# Names that belong to one environment: the environments' own words and namespaces, local and public addresses, and a
# storage account or backup bucket. Test accounts' e-mail addresses are the same everywhere. A value of another shape (an
# IP, an endpoint of another provider) is not seen.
ENVIRONMENT_WORD = re.compile(
    r"(?<![a-z])prd(?![a-z])|titan-backup-|titan(-auth|-db)?-dev\b|localhost|\.internal\b|cloudflarestorage\.com|(?<!@)\b[a-z0-9.-]+\.openvicloud\.com",
    re.IGNORECASE)


def environment_words(root):
    """Every line of a file under root that names one environment, as (path, line number, line)."""
    hits = []
    for path in sorted(pathlib.Path(root).rglob("*")):
        if not path.is_file():
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if ENVIRONMENT_WORD.search(line.replace("github.com/OpenViCloud", "")):
                hits.append((str(path.relative_to(root)), number, line.strip()))
    return hits


class BaseNamesNoEnvironment(unittest.TestCase):
    """base/ is shared by every environment, which sets what is its own in its overlay
    (titan-ops architecture/platform-infra.md#gitops-flow)."""

    def test_no_file_of_base_names_an_environment(self):
        self.assertEqual(environment_words(BASE), [])

    def test_the_check_sees_a_name_of_each_kind(self):
        with tempfile.TemporaryDirectory() as root:
            lines = ["ns: titan-auth-prd", "env: prd", "url: http://localhost:5173",
                     "url: https://portal.openvicloud.com", "ns: titan-db-dev", "host: lima-titan-k3s.internal",
                     "endpoint: https://f74ed847.r2.cloudflarestorage.com",
                     "key: BACKUP_PRD_ACCESS_KEY_ID", "bucket: titan-backup-any",
                     "email: beta-user@openvicloud.com", "doc: " + TITAN_OPS_URL + "/blob/main/x.md",
                     "log: /dev/null", "dir: devices", "dir: sprd", "dir: prds"]
            pathlib.Path(root, "a.yaml").write_text("\n".join(lines) + "\n")
            self.assertEqual([number for _, number, _ in environment_words(root)], [1, 2, 3, 4, 5, 6, 7, 8, 9])


class EnvironmentValuesReachTheirReaders(unittest.TestCase):
    """What base reads from a ConfigMap the overlay generates is there on dev: the realm's portal addresses and the
    runner's URLs. A missing key fails at run time: keycloak-config-cli stops on an undefined $(env:...) (and a missing
    ConfigMap keeps its hook pod from starting); the runner pod does not start (configMapKeyRef is not optional)."""

    def test_every_variable_of_the_realm_has_a_source(self):
        objects = render("keycloak/realm-import")
        job = first(objects, "Job", "keycloak-config-cli")
        container = job["spec"]["template"]["spec"]["containers"][0]
        provided = {entry["name"] for entry in container["env"]}
        for source in container["envFrom"]:
            config_map = first(objects, "ConfigMap", source["configMapRef"]["name"])
            provided |= set(config_map["data"])
        realm = next(obj for obj in objects if obj["kind"] == "ConfigMap" and obj["metadata"]["name"] == "keycloak-realm-import")
        wanted = set(re.findall(r"\$\(env:([A-Z0-9_]+)\)", json.dumps(realm["data"])))
        self.assertIn("PORTAL_ORIGIN", wanted)
        self.assertEqual(sorted(wanted - provided), [])

    def test_the_runner_reads_its_urls_from_a_generated_config_map(self):
        objects = render("regression-runner")
        for name in ("titan-regression", "titan-regression-b"):
            env = first(objects, "CronJob", name)["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]
            refs = [entry["valueFrom"]["configMapKeyRef"] for entry in env if "configMapKeyRef" in entry.get("valueFrom", {})]
            self.assertEqual(sorted(ref["key"] for ref in refs), ["ADMIN_BASE_URL", "API_BASE_URL", "PORTAL_BASE_URL"])
            for ref in refs:
                self.assertTrue(first(objects, "ConfigMap", ref["name"])["data"][ref["key"]].startswith("http://"))


def keycloak_values():
    """The chart values dev's Keycloak app reads: its value files in order, a later file replacing a top-level key."""
    app = yaml_file(GITOPS / "apps" / "keycloak.yaml")
    chart = next(source for source in app["spec"]["sources"] if source.get("chart") == "keycloakx")
    values = {}
    for value_file in chart["helm"]["valueFiles"]:
        values.update(yaml_file(REPO / value_file.removeprefix("$local/")))
    return values


class KeycloakRealm(unittest.TestCase):
    """Keycloak itself creates and changes no realm; the keycloak-config-cli hooks do
    (titan-ops architecture/platform-infra.md#keycloak-realm-as-code):
    Keycloak's own --import-realm does not resolve $(env:...), so on an empty database it stopped on the realm's
    redirect URIs and never started."""

    def test_keycloak_creates_no_realm_itself(self):
        values = keycloak_values()
        self.assertIn("start", values["command"])
        self.assertNotIn("--import-realm", values["command"])
        volumes = yaml_text(values["extraVolumes"])
        self.assertIn("keycloak-theme-openvicloud", [v.get("configMap", {}).get("name") for v in volumes])
        self.assertNotIn("keycloak-realm-import", [v.get("configMap", {}).get("name") for v in volumes])
        self.assertNotIn("/opt/keycloak/data/import", [m["mountPath"] for m in yaml_text(values["extraVolumeMounts"])])


class KeycloakReadiness(unittest.TestCase):
    """Keycloak is Ready only while its health check answers UP, so a Keycloak that crashes is not Healthy in ArgoCD
    and promote-prd.py refuses to promote it. Keycloak 26 answers health on the management port (http-internal) under
    KC_HTTP_RELATIVE_PATH."""

    def test_readiness_asks_keycloaks_health(self):
        values = keycloak_values()
        probe = yaml_text(values["readinessProbe"])
        self.assertIsInstance(probe, dict, "readinessProbe is empty: Keycloak is Ready as soon as its container runs")
        env = {e["name"]: e.get("value") for e in yaml_text(values["extraEnv"])}
        self.assertEqual(env["KC_HEALTH_ENABLED"], "true")
        self.assertEqual(probe["httpGet"]["port"], "http-internal")
        self.assertEqual(probe["httpGet"]["path"], env["KC_HTTP_RELATIVE_PATH"] + "/health/ready")
        # Readiness only: startup and liveness restart the pod, which is not what this probe is for.
        self.assertEqual((values["startupProbe"], values["livenessProbe"]), ("", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
