import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_protocol import AgentClient, EventType, Feature, create_agent_client
from scheduler.provider_models import _resolve_model_for_backend
from scheduler.inline_executor import run_inline_task
from zcode_agent import (ZCodeAgentClient, account_selection, resolve_zcode_command,
                         read_jsonc, resolve_credential, opencode_provider)

MODEL = "account:bigmodel-team-coding-plan/GLM-5.3"
FIXTURE = Path(__file__).parent / "fixtures/fake_zcode_cli.py"
FIXTURE_PROVIDER_MODEL = "opencode:fixture-provider/glm-5.3"
TEST_KEY = "fixture-fixture_provider-secret-not-real"


def fixture_provider_config():
    return {"provider": {"fixture-provider": {
        "npm": "@ai-sdk/anthropic",
        "options": {"baseURL": "https://example.invalid/api/anthropic/v1", "apiKey": TEST_KEY},
        "models": {"glm-5.3": {"limit": {"context": 200000}, "options": {
            "thinking": {"type": "enabled", "budget_tokens": 32000}}}},
    }, "private-provider": {"options": {"apiKey": "never-import-this"}}}}
CATALOG = {
    "schemaVersion": 1, "revision": "fixture",
    "config": {
        "providerConfigRules": {"providerRules": [{
            "providerId": "account:bigmodel-team-coding-plan",
            "config": {"builtinModelIds": ["GLM-5.3"]},
        }]},
        "modelConfigRules": {"modelRules": [{
            "modelMatch": "GLM-5\\.3",
            "config": {"optionSpecs": {"reasoningLevel": {"values": ["low", "high", "max"]}}},
        }]},
    },
}


class SelectionTests(unittest.TestCase):
    def test_fixture_provider_model_routing(self):
        self.assertEqual(_resolve_model_for_backend("zcode", None, FIXTURE_PROVIDER_MODEL), FIXTURE_PROVIDER_MODEL)
        self.assertEqual(create_agent_client("zcode", model=FIXTURE_PROVIDER_MODEL).backend_name, "zcode")

    def test_factory(self):
        client = create_agent_client("zcode", model=MODEL, effort="xhigh", resume="sess_old")
        self.assertIsInstance(client, AgentClient)
        self.assertEqual(client.backend_name, "zcode")
        self.assertEqual(client.session_id, "sess_old")
        self.assertTrue(client.supports(Feature.INTERRUPT))
        self.assertFalse(client.supports(Feature.SECURITY_HOOKS))

    def test_no_private_or_opencode_fallback(self):
        for model in (None, "glm-5.3", "fixture-provider/glm-5.3", "account:unknown/GLM-5.3"):
            with self.assertRaises(ValueError):
                account_selection(model, "xhigh", CATALOG)
        for default in ("gpt-5.6-sol", "fixture-provider/glm-5.3", "claude", None):
            self.assertIsNone(_resolve_model_for_backend("zcode", None, default))
        self.assertEqual(_resolve_model_for_backend("zcode", MODEL, "gpt-5.6-sol"), MODEL)

    def test_effort_validated_against_catalog(self):
        selected = account_selection(MODEL, "xhigh", CATALOG)
        self.assertEqual(selected["options"]["reasoningLevel"], "max")
        with self.assertRaises(ValueError):
            account_selection(MODEL, "ultra", CATALOG)

    def test_rejects_unsupported_security_and_permission_modes(self):
        with self.assertRaises(ValueError):
            ZCodeAgentClient(model=MODEL, restricted=True)
        with self.assertRaises(ValueError):
            ZCodeAgentClient(model=MODEL, permission_mode="auto")

    def test_explicit_invalid_binary_does_not_fall_back(self):
        with patch.dict(os.environ, {"ZCODE_BIN": "/missing/zcode"}):
            with self.assertRaises(FileNotFoundError):
                resolve_zcode_command()


class ZCodeProcessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        settings_dir = self.root / ".zcode/v2"
        settings_dir.mkdir(parents=True)
        self.settings = settings_dir / "setting.json"
        self.settings.write_text(json.dumps({"providerFamilyConnectionSelections": {"bigmodel": {
            "kind": "team-coding-plan", "productId": "fixture", "organizationId": "org", "projectId": "project",
        }}}))
        self.catalog_path = self.root / "catalog.json"
        self.catalog_path.write_text(json.dumps(CATALOG))
        for mock in (
            patch.dict(os.environ, {"ZCODE_DATA_BASE_DIR": str(self.root)}),
            patch("zcode_agent.resolve_zcode_command", return_value=[sys.executable, str(FIXTURE)]),
            patch("zcode_agent.resolve_builtin_config", return_value=self.catalog_path),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.client = ZCodeAgentClient(project_dir=self.root, model=MODEL, effort="xhigh")
        self.addAsyncCleanup(self.client.disconnect)

    def source_config(self, data=None):
        path = self.root / "opencode.jsonc"
        path.write_text(json.dumps(data if data is not None else fixture_provider_config()))
        return path

    def test_jsonc_preserves_urls_and_quoted_comment_characters(self):
        path = self.root / "comments.jsonc"
        path.write_text('{/*comment*/"url":"https://example.invalid/a//b",\n'
                        '// another comment\n"text":"/*keep*/ ,}","list":[1,],}')
        self.assertEqual(read_jsonc(path), {"url": "https://example.invalid/a//b", "text": "/*keep*/ ,}", "list": [1]})

    def test_credential_references(self):
        path = self.source_config()
        (self.root / "test-key").write_text(TEST_KEY + "\n")
        self.assertEqual(resolve_credential("{file:test-key}", path), TEST_KEY)
        with patch.dict(os.environ, {"LOOM_TEST_FIXTURE_PROVIDER_KEY": TEST_KEY}):
            self.assertEqual(resolve_credential("{env:LOOM_TEST_FIXTURE_PROVIDER_KEY}", path), TEST_KEY)
        with patch.dict(os.environ, {"LOOM_TEST_FIXTURE_PROVIDER_KEY": ""}):
            with self.assertRaises(ValueError):
                resolve_credential("{env:LOOM_TEST_FIXTURE_PROVIDER_KEY}", path)

    def test_fixture_provider_mapping_preserves_endpoint_budget_and_effort(self):
        selected, rule, key, models = opencode_provider(FIXTURE_PROVIDER_MODEL, "xhigh", CATALOG, self.source_config())
        self.assertEqual(selected, {"providerId": "fixture-provider", "modelId": "glm-5.3", "options": {"reasoningLevel": "max"}})
        self.assertEqual(key, TEST_KEY)
        self.assertEqual(rule["config"]["api"], {"type": "anthropic-messages", "baseUrl": "https://example.invalid/api/anthropic/v1"})
        self.assertEqual(rule["config"]["personalModelIds"], ["glm-5.3"])
        self.assertIn('32000', models[0]["config"]["optionSpecs"]["reasoningLevel"]["map"])
        self.assertEqual(models[0]["config"]["properties"]["contextWindow"], 200000)

    def test_fixture_provider_mapping_rejects_unsafe_or_unmapped_configuration(self):
        for field, value in (("baseURL", "http://example.invalid"), ("baseURL", "https://user:pass@example.invalid"),
                             ("baseURL", "https://example.invalid?key=secret"), ("headers", {"x": "y"})):
            data = fixture_provider_config()
            data["provider"]["fixture-provider"]["options"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                opencode_provider(FIXTURE_PROVIDER_MODEL, "xhigh", CATALOG, self.source_config(data))
        for model in ("opencode:missing/glm-5.3", "opencode:fixture-provider/unknown", "fixture-provider/glm-5.3"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                opencode_provider(model, "xhigh", CATALOG, self.source_config())
        data = fixture_provider_config()
        data["provider"]["fixture-provider"]["npm"] = "unknown"
        with self.assertRaises(ValueError):
            opencode_provider(FIXTURE_PROVIDER_MODEL, "xhigh", CATALOG, self.source_config(data))

    async def test_fixture_provider_bridge_isolated_and_source_unchanged(self):
        source = self.source_config()
        original = source.read_bytes()
        self.client._model = FIXTURE_PROVIDER_MODEL
        with patch.dict(os.environ, {"ZCODE_OPENCODE_CONFIG": str(source)}):
            await self.client.connect()
        config_path = Path(self.client._env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"])
        personal = json.loads(config_path.read_text())["config"]
        builtin = json.loads(Path(self.client._env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"]).read_text())["config"]
        self.assertEqual(builtin["providerConfigRules"]["providerRules"], [])
        rules = personal["providerConfigRules"]["providerRules"]
        self.assertEqual([r["providerId"] for r in rules], ["fixture-provider"])
        self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config_path.parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(TEST_KEY, str(self.client._build_command("success")))
        self.assertNotIn("never-import-this", config_path.read_text())
        events = await self.events("success")
        self.assertFalse(events[-1].metadata["is_error"])
        self.assertEqual(source.read_bytes(), original)
        await self.client.disconnect()
        self.assertFalse(config_path.exists())

    async def test_fixture_provider_key_redacted_from_stream_and_stderr(self):
        self.client._model = FIXTURE_PROVIDER_MODEL
        with patch.dict(os.environ, {"ZCODE_OPENCODE_CONFIG": str(self.source_config())}):
            for prompt in ("secret-stream", "secret-stderr"):
                with self.subTest(prompt=prompt):
                    events = await self.events(prompt)
                    self.assertNotIn(TEST_KEY, repr(events))
                    self.assertIn("[REDACTED]", repr(events))
                    await self.client.disconnect()

    async def events(self, prompt):
        await self.client.connect()
        await self.client.send_message(prompt)
        return [event async for event in self.client.receive_events()]

    async def test_temporary_config_has_no_credentials_and_preserves_source(self):
        original = self.settings.read_bytes()
        await self.client.connect()
        path = Path(self.client._env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"])
        data = json.loads(path.read_text())
        self.assertEqual(data["config"]["providerConfigRules"]["providerRules"], [])
        self.assertEqual(data["config"]["defaultModelSelection"]["providerId"], MODEL.split("/")[0])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        child_catalog = json.loads(Path(self.client._env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"]).read_text())
        selected_rules = child_catalog["config"]["providerConfigRules"]["providerRules"]
        self.assertEqual([r["providerId"] for r in selected_rules], [MODEL.split("/")[0]])
        self.assertEqual(selected_rules[0]["config"]["builtinModelIds"], ["GLM-5.3"])
        self.assertEqual(self.settings.read_bytes(), original)
        await self.client.disconnect()
        self.assertFalse(path.exists())

    async def test_explicit_modes_and_supported_flags_only(self):
        await self.client.connect()
        command = self.client._build_command("a; $(touch forbidden)")
        self.assertEqual(command[-1], "a; $(touch forbidden)")
        self.assertEqual(command[command.index("--mode") + 1], "guarded")
        for unsupported in ("--model", "--max-turns", "--settings"):
            self.assertNotIn(unsupported, command)
        self.assertEqual(command[command.index("--output-format") + 1], "stream-json")

    async def test_success_uses_final_response_not_intermediate_deltas(self):
        events = await self.events("success")
        self.assertEqual([e.text for e in events if e.type == EventType.TEXT], ["Review completed"])
        self.assertFalse(events[-1].metadata["is_error"])
        self.assertEqual(self.client.session_id, "sess_fixture")
        self.assertTrue(any(e.type == EventType.TOOL_USE for e in events))
        await self.client.disconnect()
        await self.client.connect()
        self.assertIn("--resume", self.client._build_command("next"))

    async def test_runtime_errors_and_missing_results_never_succeed(self):
        for prompt in ("exit-error", "malformed", "permission", "turn-error", "no-result", "empty", "running", "duplicate"):
            with self.subTest(prompt=prompt):
                events = await self.events(prompt)
                self.assertTrue(events[-1].metadata["is_error"])
                self.assertFalse(any(e.type == EventType.TEXT for e in events))
                await self.client.disconnect()

    async def test_wrong_team_selection_fails_before_subprocess(self):
        self.settings.write_text('{"providerFamilyConnectionSelections":{}}')
        with self.assertRaisesRegex(ValueError, "Team Coding Plan"):
            await self.client.connect()
        self.assertIsNone(self.client._process)

    async def test_interrupt_cleans_process_and_temporary_files(self):
        await self.client.connect()
        root = self.client._temp.name
        await self.client.send_message("wait")
        proc = self.client._process
        self.assertEqual(os.getpgid(proc.pid), proc.pid)
        self.client.interrupt()
        await asyncio.wait_for(self.client.disconnect(), 7)
        self.assertIsNotNone(proc.returncode)
        self.assertFalse(Path(root).exists())

    async def test_scheduler_inline_integration(self):
        result = await run_inline_task("success", self.root, model=MODEL, backend="zcode", effort="xhigh")
        self.assertTrue(result["success"])
        self.assertEqual(result["response_text"], "Review completed")
        failure = await run_inline_task("turn-error", self.root, model=MODEL, backend="zcode")
        self.assertFalse(failure["success"])
        self.assertIn("Select a model", failure["error"])


if __name__ == "__main__":
    unittest.main()
