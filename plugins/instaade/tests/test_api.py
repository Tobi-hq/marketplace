import json
import unittest
from unittest.mock import Mock, patch

from instaade.api import Client

BOX = {"id": "m1", "name": "test", "state": "running"}
DONE = {"id": "op", "state": "succeeded", "machine": BOX}


class ApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.https = self.enterContext(
            patch("instaade.api.http.client.HTTPSConnection")
        )
        self.connection = self.https.return_value
        self.client = Client("secret-test-key")

    def respond(self, *pages, status=200):
        responses = []
        for page in pages:
            response = Mock(status=status)
            response.read.return_value = json.dumps(page).encode()
            responses.append(response)
        self.connection.getresponse.side_effect = responses

    async def test_pages(self):
        self.respond({"machines": [BOX], "nextCursor": "a/b+"}, {"machines": []})
        self.assertEqual(await self.client.machines(), [BOX])
        self.assertEqual(self.https.call_args.args[0], "api.instabox.sh")
        method, path, _, headers = self.connection.request.call_args.args
        self.assertEqual(method, "GET")
        self.assertIn("cursor=a%2Fb%2B", path)
        self.assertEqual(headers["Authorization"], "Bearer secret-test-key")
        repeated = {"machines": [], "nextCursor": "same"}
        self.respond(repeated, repeated)
        with self.assertRaisesRegex(RuntimeError, "游标"):
            await self.client.machines()

    async def test_workspace_sizes(self):
        spec = {"vcpus": 4, "memMiB": 8192}
        page = {"orgs": [{"allowedSpecs": [spec, spec, {**spec, "gpus": 1}, {}]}]}
        self.respond(page, page, DONE, page)
        self.assertEqual(await self.client.sizes(), {"4:8192": (4, 8192)})
        await self.client.create("test", "dev", size="4:8192")
        self.assertEqual(
            json.loads(self.connection.request.call_args.args[2]),
            {"name": "test", "templateId": "dev", **spec},
        )
        with self.assertRaisesRegex(ValueError, "不可用"):
            await self.client.create("test", size="32:65536")
        self.assertEqual(
            self.connection.request.call_args.args[:2], ("GET", "/v1/orgs")
        )

    async def test_lifecycle(self):
        self.respond(
            {"id": "op", "state": "running"},
            DONE,
            BOX,
            DONE,
            {"id": "del", "state": "succeeded"},
        )
        self.assertEqual(await self.client.create("test", "dev"), BOX)
        self.assertEqual(await self.client.rename("m1", "test"), BOX)
        self.assertEqual(await self.client.action("m1", "resume"), BOX)
        await self.client.delete("m1")
        calls = self.connection.request.call_args_list
        self.assertEqual(
            json.loads(calls[0].args[2]), {"name": "test", "templateId": "dev"}
        )
        self.assertEqual(calls[1].args[1], "/v1/operations/op?wait=25s")
        self.assertEqual(calls[2].args[:2], ("PATCH", "/v1/machines/m1"))
        self.assertEqual(calls[3].args[:2], ("POST", "/v1/machines/m1/resume"))
        self.assertEqual(calls[4].args[3]["X-Confirm-Delete"], "m1")
        self.assertEqual(
            len({c.args[3]["Idempotency-Key"] for c in calls if c.args[0] != "GET"}), 4
        )

    async def test_no_history_and_timeout(self):
        self.respond({"exitCode": 0, "timedOut": True, "stderr": "timeout"})
        self.assertEqual(
            await self.client.exec("m1", "true", 5, envs={"A": "value"}),
            (124, "", "timeout"),
        )
        args = self.connection.request.call_args.args
        self.assertEqual(args[:2], ("POST", "/v1/machines/m1/exec"))
        self.assertEqual(
            json.loads(args[2]),
            {
                "cmd": "true",
                "timeoutSeconds": 5,
                "envs": {"A": "value"},
                "noHistory": True,
            },
        )

    async def test_reject_malformed_and_hide_keys(self):
        for mid in ("..", "x/exec", "m?x", "x\n"):
            with self.assertRaises(ValueError):
                await self.client.machine(mid)
        self.https.assert_not_called()
        for status in (302, 401, 429, 500):
            self.respond({"message": "secret-test-key"}, status=status)
            with self.assertRaisesRegex(RuntimeError, str(status)) as failure:
                await self.client.machine("m1")
            self.assertNotIn("secret-test-key", str(failure.exception))
        self.respond(
            {"id": "op", "state": "failed", "error": {"message": "secret-test-key"}}
        )
        with self.assertRaises(RuntimeError) as failure:
            await self.client.create("test")
        self.assertNotIn("secret-test-key", str(failure.exception))

    async def test_resize_hardware_and_disk(self):
        self.respond(
            {
                "orgs": [
                    {
                        "allowedSpecs": [
                            {"vcpus": 4, "memMiB": 8192},
                            {"vcpus": 8, "memMiB": 16384},
                        ],
                        "limits": {"maxDiskGiB": 200},
                    }
                ]
            },
            {
                "id": "m1",
                "name": "box",
                "state": "stopped",
                "vcpus": 8,
                "memMiB": 16384,
                "persistentDiskGiB": 80,
            },
        )
        res = await self.client.resize("m1", size="8:16384", disk_gib=80)
        self.assertEqual(res["vcpus"], 8)
        self.assertEqual(res["persistentDiskGiB"], 80)
        patch_call = self.connection.request.call_args_list[1].args
        self.assertEqual(patch_call[:2], ("PATCH", "/v1/machines/m1"))
        self.assertEqual(
            json.loads(patch_call[2]),
            {"vcpus": 8, "memMiB": 16384, "persistentDiskGiB": 80},
        )

    async def test_resize_rejects_invalid_and_over_limit(self):
        with self.assertRaises(ValueError):
            await self.client.resize("m1")
        with self.assertRaises(ValueError):
            await self.client.resize("m1", disk_gib=0)
        with self.assertRaises(ValueError):
            await self.client.resize("m1", disk_gib=2048)
        self.respond(
            {
                "orgs": [
                    {
                        "allowedSpecs": [{"vcpus": 4, "memMiB": 8192}],
                        "limits": {"maxDiskGiB": 100},
                    }
                ]
            }
        )
        with self.assertRaisesRegex(ValueError, "100 GiB"):
            await self.client.resize("m1", disk_gib=150)

        org_resp = Mock(status=200)
        org_resp.read.return_value = json.dumps(
            {
                "orgs": [
                    {
                        "allowedSpecs": [{"vcpus": 4, "memMiB": 8192}],
                        "limits": {"maxDiskGiB": 200},
                    }
                ]
            }
        ).encode()
        conflict_resp = Mock(status=409)
        conflict_resp.read.return_value = json.dumps(
            {"message": "disk_too_small: minimum 24 GiB"}
        ).encode()
        self.connection.getresponse.side_effect = [org_resp, conflict_resp]
        with self.assertRaisesRegex(RuntimeError, "minimum 24 GiB"):
            await self.client.resize("m1", disk_gib=10)
