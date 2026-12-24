import http.client
import json
import re
import socket
import threading
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

from click.testing import CliRunner

from cloudwash import web
from cloudwash.cli import cleanup_providers


@contextmanager
def client_context(*args):
    yield Mock()


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.dashboard = web.Dashboard(("aws",), 30)
        self.scope = {"region": "us-east-1"}
        self.reviewed = {
            "scope": self.scope,
            "type": "discs",
            "delete": ["vol-1", "vol-2"],
            "stop": [],
            "skip": [],
            "identities": {},
        }

    def run_cleanup(self, current, remove):
        self.dashboard.state["busy"] = True
        with (
            patch.object(web, "scoped_client", client_context),
            patch.object(web, "candidates", return_value=current),
            patch.object(web, "remove_one", side_effect=remove) as remove_one,
            patch.object(self.dashboard, "_scan"),
        ):
            self.dashboard._cleanup("aws", self.scope, "discs", self.reviewed)
        return remove_one

    def test_refuses_changed_batch_without_deleting_anything(self):
        current = dict(self.reviewed, delete=["vol-1", "vol-2", "vol-new"])
        remove = self.run_cleanup(current, None)
        remove.assert_not_called()
        self.assertEqual(self.dashboard.state["job"]["status"], "failed")
        self.assertIn("changed", self.dashboard.state["job"]["error"])

    def test_cleanup_attempts_only_reviewed_resources_and_reports_failures(self):
        remove = self.run_cleanup(self.reviewed, [None, RuntimeError("access denied")])
        self.assertEqual([call.args[3] for call in remove.call_args_list], ["vol-1", "vol-2"])
        job = self.dashboard.state["job"]
        self.assertEqual(job["status"], "failed")
        self.assertEqual(
            [item["status"] for item in job["results"]], ["deletion requested", "failed"]
        )
        self.assertIn("access denied", job["results"][1]["error"])
        self.assertEqual(self.dashboard.state["reports"], {})

    def test_rejects_stale_revision(self):
        self.dashboard.state["reports"] = {"aws": {"rows": [self.reviewed]}}
        self.dashboard.state["revision"] = 2
        with self.assertRaisesRegex(ValueError, "Report changed"):
            self.dashboard.start_cleanup("aws", self.scope, "discs", 1)

    def test_changed_vm_identity_is_rejected(self):
        vm = SimpleNamespace(uuid="new-id", delete=Mock())
        client = SimpleNamespace(get_vm=Mock(return_value=vm))
        with self.assertRaisesRegex(ValueError, "identity changed"):
            web.remove_one("aws", self.scope, "vms", "test-vm", "old-id", client)
        vm.delete.assert_not_called()

    def test_provider_failure_result_is_not_success(self):
        client = SimpleNamespace(remove_volume_by_id=Mock(return_value=False))
        with self.assertRaisesRegex(RuntimeError, "failed"):
            web.remove_one("aws", self.scope, "discs", "vol-1", None, client)

    def test_scans_and_rechecks_vm_identities(self):
        manager = SimpleNamespace(
            vms=SimpleNamespace(_delete=["test-vm"], _stop=["stopped"], _skip=["skipped"])
        )
        vm = SimpleNamespace(name="test-vm", uuid="vm-123")
        client = SimpleNamespace(list_vms=Mock(return_value=[vm]))
        with patch.dict(web.MANAGERS, {"aws": lambda client: manager}):
            result = web.candidates("aws", self.scope, "vms", client)
        self.assertEqual(result["identities"], {"test-vm": "vm-123"})
        self.assertEqual(result["stop"], ["stopped"])
        self.assertEqual(result["skip"], ["skipped"])

    def test_aws_images_exclude_used_and_excepted_images(self):
        criteria = SimpleNamespace(unassigned=True, delete_image="")
        aws_settings = SimpleNamespace(
            criteria=SimpleNamespace(image=criteria),
            exceptions=SimpleNamespace(images=["ami-excepted"]),
        )

        def image(image_id):
            return SimpleNamespace(raw=SimpleNamespace(image_id=image_id))

        client = SimpleNamespace(
            list_vms=Mock(return_value=[image("ami-used")]),
            list_templates=Mock(
                return_value=[image("ami-used"), image("ami-free"), image("ami-excepted")]
            ),
        )
        with patch.object(web, "settings", SimpleNamespace(aws=aws_settings)):
            result = web.candidates("aws", self.scope, "images", client)
        self.assertEqual(result["delete"], ["ami-free"])

    def test_azure_cleanup_targets_only_named_resource(self):
        operation = SimpleNamespace(result=Mock(return_value=None))
        disks = SimpleNamespace(begin_delete=Mock(return_value=operation))
        client = SimpleNamespace(compute_client=SimpleNamespace(disks=disks))
        web.remove_one("azure", {"group": "test-group"}, "discs", "disk-1", None, client)
        disks.begin_delete.assert_called_once_with("test-group", "disk-1")
        operation.result.assert_called_once_with()

    def test_azure_scan_only_includes_resources_from_the_selected_region(self):
        manager = SimpleNamespace(discs=SimpleNamespace(_delete=["disk-1", "disk-2"]))
        disks = SimpleNamespace(
            list_by_resource_group=Mock(
                return_value=[
                    SimpleNamespace(name="disk-1", location="eastus"),
                    SimpleNamespace(name="disk-2", location="westus"),
                ]
            )
        )
        client = SimpleNamespace(compute_client=SimpleNamespace(disks=disks))
        with patch.dict(web.MANAGERS, {"azure": lambda client: manager}):
            result = web.candidates(
                "azure", {"group": "test-group", "region": "eastus"}, "discs", client
            )
        self.assertEqual(result["delete"], ["disk-1"])

    def test_scan_reports_one_type_failure_and_continues(self):
        empty = {"delete": [], "stop": [], "skip": [], "identities": {}}
        with (
            patch.object(web, "scopes", return_value=[self.scope]),
            patch.object(web, "scoped_client", client_context),
            patch.dict(web.TYPES, {"aws": ("vms", "discs")}),
            patch.object(web, "candidates", side_effect=[RuntimeError("unavailable"), empty]),
        ):
            rows = web.scan_provider("aws")
        self.assertEqual(rows[0]["error"], "unavailable")
        self.assertEqual(rows[1]["type"], "discs")
        self.assertEqual(rows[1]["delete"], [])

    def test_dry_flag_cannot_start_writable_dashboard(self):
        result = CliRunner().invoke(cleanup_providers, ["--dry", "web", "--provider", "aws"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("cannot be run with --dry", result.output)


class ServerTests(unittest.TestCase):
    def test_local_server_requires_same_origin_and_token_for_mutations(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        ready = threading.Event()
        original_server = web.ThreadingHTTPServer
        servers = []

        class TestServer(original_server):
            def serve_forever(self, *args, **kwargs):
                servers.append(self)
                ready.set()
                super().serve_forever(*args, **kwargs)

        with (
            patch.object(web, "ThreadingHTTPServer", TestServer),
            patch.object(web, "scan_provider", return_value=[]),
        ):
            thread = threading.Thread(target=web.serve, args=(("aws",), port, 30))
            thread.start()
            try:
                self.assertTrue(ready.wait(5))
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request("GET", "/")
                response = connection.getresponse()
                page = response.read().decode()
                self.assertEqual(response.status, 200)
                token = re.search(r'const token = "([^"]+)"', page).group(1)
                headers = {
                    "Content-Type": "application/json",
                    "Origin": "http://evil.example",
                    "X-Cloudwash-Token": token,
                }
                connection.request("POST", "/api/refresh", body="{}", headers=headers)
                response = connection.getresponse()
                response.read()
                self.assertEqual(response.status, 403)
                headers["Origin"] = f"http://127.0.0.1:{port}"
                headers["X-Cloudwash-Token"] = "wrong"
                connection.request("POST", "/api/refresh", body="{}", headers=headers)
                response = connection.getresponse()
                response.read()
                self.assertEqual(response.status, 403)
                headers["X-Cloudwash-Token"] = token
                connection.request("POST", "/api/refresh", body="{}", headers=headers)
                response = connection.getresponse()
                payload = json.loads(response.read())
                self.assertEqual(response.status, 202)
                self.assertEqual(payload["status"], "started")
                connection.close()
            finally:
                if servers:
                    servers[0].shutdown()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
