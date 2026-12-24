"""Local, single-operator dashboard for reviewing and cleaning resources."""

import json
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from importlib import resources

from cloudwash.client import compute_client
from cloudwash.config import settings
from cloudwash.entities.providers import AWSCleanup
from cloudwash.entities.providers import AzureCleanup
from cloudwash.entities.providers import GCECleanup
from cloudwash.entities.providers import PodmanCleanup
from cloudwash.entities.providers import VMWareCleanup
from cloudwash.logger import logger
from cloudwash.utils import gce_zones

TYPES = {
    "aws": ("vms", "discs", "nics", "pips", "images", "stacks"),
    "azure": ("vms", "discs", "nics", "pips", "images"),
    "gce": ("vms",),
    "vmware": ("vms",),
    "podman": ("containers",),
}
MANAGERS = {
    "aws": AWSCleanup,
    "azure": AzureCleanup,
    "gce": GCECleanup,
    "vmware": VMWareCleanup,
    "podman": PodmanCleanup,
}


def scopes(provider):
    if provider == "aws":
        regions = settings.aws.auth.regions
        if "all" in regions:
            with compute_client("aws", aws_region="us-west-2") as client:
                regions = client.list_regions()
        return [{"region": region} for region in regions]
    if provider == "azure":
        regions = settings.azure.auth.regions
        groups = settings.azure.auth.resource_groups
        if "all" in regions:
            with compute_client("azure", azure_region="us-west", resource_group="foo") as client:
                regions = [region[0] for region in client.list_region()]
        result = []
        for region in regions:
            regional_groups = groups
            if "all" in groups:
                with compute_client(
                    "azure", azure_region=region, resource_group="foo"
                ) as client:
                    regional_groups = client.list_resource_groups()
            result.extend({"region": region, "group": group} for group in regional_groups)
        return result
    if provider == "gce":
        zones = settings.gce.auth.get("zones", ["all"])
        return [{"zone": zone} for zone in (gce_zones() if "all" in zones else zones)]
    return [{}]


@contextmanager
def scoped_client(provider, scope):
    kwargs = {}
    if provider == "aws":
        kwargs["aws_region"] = scope["region"]
    elif provider == "azure":
        kwargs.update(azure_region=scope["region"], resource_group=scope["group"])
    with compute_client(provider, **kwargs) as client:
        if provider == "gce":
            client.cleaning_zone = scope["zone"]
        yield client


def candidates(provider, scope, kind, client):
    """Get eligible resources and stable identities for name-based resources."""
    if provider == "aws" and kind == "images":
        criteria = settings.aws.criteria.image
        names = []
        if criteria.unassigned:
            used = {vm.raw.image_id for vm in client.list_vms()}
            exceptions = settings.aws.exceptions.images
            names = [
                image.raw.image_id
                for image in client.list_templates(executable_by_me=False, owned_by_me=True)
                if image.raw.image_id not in used
                and image.raw.image_id not in exceptions
                and (
                    not criteria.delete_image
                    or image.raw.image_id.startswith(criteria.delete_image)
                )
            ]
        return {"delete": sorted(names), "stop": [], "skip": [], "identities": {}}
    cleaner = getattr(MANAGERS[provider](client), kind)
    names = list(cleaner._delete)
    if provider == "azure" and kind in ("discs", "nics", "pips", "images"):
        group = scope["group"]
        if kind == "discs":
            objects = client.compute_client.disks.list_by_resource_group(group)
        elif kind == "nics":
            objects = client.network_client.network_interfaces.list(group)
        elif kind == "pips":
            objects = client.network_client.public_ip_addresses.list(group)
        else:
            objects = client.compute_client.images.list_by_resource_group(group)
        locations = {obj.name: obj.location for obj in objects}
        if any(not locations.get(name) for name in names):
            raise ValueError("Resource location unavailable or changed during scan")
        names = [
            name for name in names if locations[name].lower() == scope["region"].lower()
        ]
    identities = {}
    if kind in ("vms", "containers", "stacks"):
        if kind == "containers":
            objects = client.containers
        elif kind == "stacks":
            objects = client.list_stacks()
        elif provider == "gce":
            objects = client.list_vms(zones=[scope["zone"]])
        else:
            objects = client.list_vms()
        for obj in objects:
            if obj.name in names:
                if obj.name in identities:
                    raise ValueError(f"Ambiguous resource name: {obj.name}")
                identities[obj.name] = str(obj.uuid)
        if set(identities) != set(names):
            raise ValueError("Resource list changed during scan; retry the scan")
    return {
        "delete": sorted(names),
        "stop": sorted(getattr(cleaner, "_stop", [])),
        "skip": sorted(getattr(cleaner, "_skip", [])),
        "identities": identities,
    }


def scan_provider(provider):
    rows = []
    for scope in scopes(provider):
        try:
            with scoped_client(provider, scope) as client:
                for kind in TYPES[provider]:
                    try:
                        result = candidates(provider, scope, kind, client)
                        rows.append({"scope": scope, "type": kind, **result})
                    except Exception as exc:
                        logger.exception(
                            "Dashboard scan failed for %s %s %s", provider, scope, kind
                        )
                        rows.append({"scope": scope, "type": kind, "error": str(exc)})
        except Exception as exc:
            logger.exception("Dashboard connection failed for %s %s", provider, scope)
            rows.append({"scope": scope, "error": str(exc)})
    return rows


def remove_one(provider, scope, kind, name, identity, client):
    if kind == "vms":
        if provider == "gce":
            vm = client.get_vm(name, zone=scope["zone"])
        elif provider == "azure":
            matches = [vm for vm in client.list_vms() if vm.name == name]
            if len(matches) != 1:
                raise ValueError("VM no longer uniquely identifies a resource")
            vm = matches[0]
        else:
            vm = client.get_vm(name)
        if str(vm.uuid) != identity:
            raise ValueError("VM identity changed since review")
        result = vm.delete()
    elif kind == "containers":
        container = client.get_container(key=identity)
        if container.name != name:
            raise ValueError("Container identity changed since review")
        result = container.delete(force=True)
    elif provider == "aws":
        if kind == "discs":
            result = client.remove_volume_by_id(name)
        elif kind == "nics":
            result = client.remove_network_interface_by_id(name)
        elif kind == "pips":
            result = client.release_vpc_address(name)
        elif kind == "images":
            result = client.ec2_resource.Image(name).deregister()
        elif kind == "stacks":
            stack = client.get_stack(name)
            if str(stack.uuid) != identity:
                raise ValueError("Stack identity changed since review")
            result = stack.delete()
        else:
            raise ValueError("Unsupported resource type")
    elif provider == "azure":
        group = scope["group"]
        if kind == "discs":
            operation = client.compute_client.disks.begin_delete(group, name)
        elif kind == "nics":
            operation = client.network_client.network_interfaces.begin_delete(group, name)
        elif kind == "pips":
            operation = client.network_client.public_ip_addresses.begin_delete(group, name)
        elif kind == "images":
            operation = client.compute_client.images.begin_delete(group, name)
        else:
            raise ValueError("Unsupported resource type")
        result = operation.result()
    else:
        raise ValueError("Unsupported cleanup")
    if result is False:
        raise RuntimeError("Provider reported that deletion failed")


class Dashboard:
    def __init__(self, providers, interval):
        self.providers = providers
        self.interval = interval
        self.lock = threading.Lock()
        self.state = {"busy": False, "reports": {}, "job": None, "revision": 0}
        self.last_scan = 0

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.state))

    def start_scan(self, force=False):
        with self.lock:
            recent = time.monotonic() - self.last_scan < self.interval
            if self.state["busy"] or (not force and recent):
                return False
            self.state["busy"] = True
        threading.Thread(target=self._scan, daemon=False).start()
        return True

    def _scan(self):
        reports = {}
        try:
            for provider in self.providers:
                try:
                    rows = scan_provider(provider)
                    reports[provider] = {"rows": rows}
                except Exception as exc:
                    logger.exception("Dashboard scan failed for %s", provider)
                    reports[provider] = {"rows": [], "error": str(exc)}
                reports[provider]["scanned_at"] = datetime.now(timezone.utc).isoformat()
            with self.lock:
                self.state["reports"] = reports
                self.state["revision"] += 1
                self.last_scan = time.monotonic()
        finally:
            with self.lock:
                self.state["busy"] = False

    def start_cleanup(self, provider, scope, kind, revision):
        with self.lock:
            if self.state["busy"]:
                raise ValueError("Another scan or cleanup is running")
            if provider not in self.providers or revision != self.state["revision"]:
                raise ValueError("Report changed; review the latest results")
            rows = self.state["reports"].get(provider, {}).get("rows", [])
            matches = [row for row in rows if row.get("scope") == scope and row.get("type") == kind]
            if len(matches) != 1 or matches[0].get("error") or not matches[0].get("delete"):
                raise ValueError("No reviewed eligible resources in that scope")
            reviewed = json.loads(json.dumps(matches[0]))
            self.state["busy"] = True
            self.state["job"] = {"status": "running", "results": []}
        threading.Thread(
            target=self._cleanup, args=(provider, scope, kind, reviewed), daemon=False
        ).start()

    def _cleanup(self, provider, scope, kind, reviewed):
        results = []
        try:
            with scoped_client(provider, scope) as client:
                current = candidates(provider, scope, kind, client)
                if (
                    current["delete"] != reviewed["delete"]
                    or current["identities"] != reviewed["identities"]
                ):
                    raise ValueError(
                        "Eligible resources changed; refresh and review before cleanup"
                    )
                for name in reviewed["delete"]:
                    try:
                        remove_one(
                            provider, scope, kind, name, reviewed["identities"].get(name), client
                        )
                        results.append({"name": name, "status": "deletion requested"})
                    except Exception as exc:
                        logger.exception("Dashboard cleanup failed for %s %s", kind, name)
                        results.append({"name": name, "status": "failed", "error": str(exc)})
            status = "failed" if any(item["status"] == "failed" for item in results) else "finished"
            job = {"status": status, "results": results}
        except Exception as exc:
            logger.exception("Dashboard cleanup failed")
            job = {"status": "failed", "results": results, "error": str(exc)}
        with self.lock:
            self.state["job"] = job
            # Never allow another cleanup against a report preceding an operation.
            self.state["reports"] = {}
            self.state["revision"] += 1
            self.last_scan = 0
        self._scan()


def serve(providers, port, interval):
    dashboard = Dashboard(providers, interval)
    token = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(24)
    html = resources.files("cloudwash.assets").joinpath("dashboard.html").read_text(
        encoding="utf-8"
    ).replace("__TOKEN__", token).replace("__NONCE__", nonce).encode()
    expected_host = f"127.0.0.1:{port}"
    expected_origin = f"http://{expected_host}"

    class Handler(BaseHTTPRequestHandler):
        def respond(self, status, body, content_type="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; script-src 'nonce-{nonce}'; "
                "style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; "
                "frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Host") != expected_host:
                self.respond(403, b'{"error":"Invalid host"}')
            elif self.path == "/":
                self.respond(200, html, "text/html; charset=utf-8")
            elif self.path == "/api/state":
                dashboard.start_scan()
                self.respond(200, json.dumps(dashboard.snapshot()).encode())
            else:
                self.respond(404, b'{"error":"Not found"}')

        def do_POST(self):
            if (
                self.headers.get("Host") != expected_host
                or self.headers.get("Origin") != expected_origin
                or not secrets.compare_digest(self.headers.get("X-Cloudwash-Token", ""), token)
                or self.headers.get("Content-Type") != "application/json"
            ):
                self.respond(403, b'{"error":"Forbidden"}')
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384:
                    raise ValueError("Invalid request size")
                data = json.loads(self.rfile.read(length))
                if self.path == "/api/refresh":
                    if not dashboard.start_scan(force=True):
                        raise ValueError("Another scan or cleanup is running")
                elif self.path == "/api/cleanup":
                    dashboard.start_cleanup(
                        data["provider"], data["scope"], data["type"], data["revision"]
                    )
                else:
                    self.respond(404, b'{"error":"Not found"}')
                    return
            except (ValueError, KeyError, TypeError) as exc:
                self.respond(400, json.dumps({"error": str(exc)}).encode())
                return
            self.respond(202, b'{"status":"started"}')

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    dashboard.start_scan(force=True)
    logger.info("Dashboard available at %s", expected_origin)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopping dashboard; any running scan or cleanup will finish first")
    finally:
        server.server_close()
