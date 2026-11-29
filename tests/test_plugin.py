"""Tests for the Codex plugin packaging (marketplace + manifest rendering)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from relay import plugin


class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name) / "marketplace"
        self.paths = plugin.render_plugin(self.root)

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def test_marketplace_manifest_lists_the_plugin(self) -> None:
        manifest = json.loads(self.paths.manifest.read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], plugin.MARKETPLACE_NAME)
        entry = manifest["plugins"][0]
        self.assertEqual(entry["name"], plugin.PLUGIN_NAME)
        self.assertEqual(entry["source"]["path"], f"./plugins/{plugin.PLUGIN_NAME}")

    def test_plugin_manifest_is_a_codex_plugin(self) -> None:
        manifest = json.loads((self.paths.plugin_root / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], plugin.PLUGIN_NAME)
        self.assertIn("displayName", manifest["interface"])
        self.assertEqual(manifest["mcpServers"], "./mcp.json")

    def test_upgrade_replaces_the_old_generated_root_manifest(self) -> None:
        old = self.paths.plugin_root / "plugin.json"
        old.write_text(json.dumps({"name": plugin.PLUGIN_NAME, "version": "0.1.0"}), encoding="utf-8")
        plugin.render_plugin(self.root)
        self.assertFalse(old.exists())

    def test_mcp_manifest_points_at_the_installed_interpreter(self) -> None:
        manifest = json.loads((self.paths.plugin_root / "mcp.json").read_text(encoding="utf-8"))
        server = manifest["mcpServers"][plugin.PLUGIN_NAME]
        self.assertEqual(server["command"], sys.executable)
        self.assertEqual(server["args"], ["-m", "relay.mcp"])
        self.assertEqual(server["type"], "stdio")
        self.assertEqual(Path(server["cwd"]), plugin.package_root())
        self.assertIn("PYTHONPATH", server["env"])

    def test_manifest_registers_the_bundled_turn_hooks(self) -> None:
        root = self.paths.plugin_root
        manifest = json.loads((root / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
        hooks = json.loads((root / manifest["hooks"]).read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(set(hooks), {"Stop", "PreCompact", "PostCompact", "UserPromptSubmit"})
        self.assertEqual(hooks["PreCompact"][0]["matcher"], "auto")
        self.assertEqual(hooks["PostCompact"][0]["matcher"], "auto")
        worker = root / "hooks" / "relay_turn.py"
        compile(worker.read_bytes(), str(worker), "exec")
        for event in hooks.values():
            command = event[0]["hooks"][0]
            self.assertIn("relay_turn.py", command["command"])
            self.assertIn("relay_turn.py", command["commandWindows"])

    def test_bundled_hooks_can_run_without_an_outside_relay_package(self) -> None:
        poison = Path(self._temporary.name) / "outside"
        poison.mkdir()
        (poison / "relay.py").write_text("raise RuntimeError('Loaded external module')", encoding="utf-8")
        script = self.paths.plugin_root / "hooks" / "relay_turn.py"
        state = Path(self._temporary.name) / "state.db"
        completed = subprocess.run(
            [sys.executable, "-E", "-s", "-S", "-B", str(script), str(state)],
            input=b"{}", capture_output=True, check=True,
            env={**os.environ, "PYTHONPATH": str(poison)},
        )
        self.assertEqual(json.loads(completed.stdout), {})
        self.assertTrue(state.is_file())

    def test_skill_is_shipped_and_mentions_the_tools(self) -> None:
        skill = (self.paths.plugin_root / "skills" / "relay" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("name: relay", skill)
        self.assertIn("relay_start", skill)
        self.assertIn("relay_status", skill)

    def test_render_is_idempotent(self) -> None:
        manifest = self.paths.plugin_root / ".codex-plugin/plugin.json"
        before = manifest.read_text(encoding="utf-8")
        plugin.render_plugin(self.root)
        after = manifest.read_text(encoding="utf-8")
        self.assertEqual(before, after)


class StatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.codex_home = Path(self._temporary.name) / "codex-home"
        self.codex_home.mkdir(parents=True, exist_ok=True)
        self._patch = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)})
        self._patch.start()
        self.marketplace = Path(self._temporary.name) / "marketplace"
        plugin.render_plugin(self.marketplace)

    def tearDown(self) -> None:
        self._patch.stop()
        self._temporary.cleanup()

    def test_not_registered_before_the_config_entry_exists(self) -> None:
        status = plugin.plugin_status(self.marketplace)
        self.assertTrue(status["rendered"])
        self.assertFalse(status["registered"])
        self.assertFalse(status["cache_present"])

    def test_registration_is_detected_from_the_config(self) -> None:
        config = self.codex_home / "config.toml"
        config.write_text(
            f'[plugins."{plugin.PLUGIN_NAME}@{plugin.MARKETPLACE_NAME}"]\nenabled = true\n',
            encoding="utf-8",
        )
        status = plugin.plugin_status(self.marketplace)
        self.assertTrue(status["registered"])

    def test_cache_presence_is_detected(self) -> None:
        cache = self.codex_home / "plugins" / "cache" / plugin.MARKETPLACE_NAME
        cache.mkdir(parents=True)
        self.assertTrue(plugin.plugin_status(self.marketplace)["cache_present"])


if __name__ == "__main__":
    unittest.main()
