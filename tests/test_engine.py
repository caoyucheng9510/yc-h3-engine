"""All external requests are intercepted, including accidental calls from the CLI."""
import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tools"))
import h3
import pack_skillhub
from lib import batch, config, fsutil, http_util as http, ledger, tasks, video_common as video
from lib import runninghub, chenyu

TEXT = "integrated_multimodal_description: [Shot 1] Wind\noverall_soundscape: wind\nnon_diegetic_music: N/A"
REF = ("subject_definitions: A\nsummary: A\nretention_analysis: A\ndetailed_description: [Shot 1] A"
       "\noverall_soundscape: rain\nnon_diegetic_music: N/A")
ENV = {"CHENYU_API_KEY": "mock-chenyu-only", "RUNNINGHUB_API_KEY": "mock-running-only"}


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data = self.root / "state"
        self.out = self.root / "clip.mp4"
        self.out_rel = "clip.mp4"
        self.file = self.root / "batch.json"
        self.file_rel = "batch.json"
        old_cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old_cwd)
        for mock in (patch.dict(os.environ, ENV, clear=False),
                     patch.object(config, "global_env_path", return_value=self.root / "global.env"),
                     patch.object(urllib.request.OpenerDirector, "open", side_effect=AssertionError("offline"))):
            mock.start()
            self.addCleanup(mock.stop)
        self.cfg = config.load_config(data_dir="state", cwd=self.root, environ=ENV)

    def cli(self, *argv, code=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                patch.object(config, "load_config", return_value=self.cfg):
            actual = h3.main([*map(str, argv), "--json"])
        self.assertEqual(actual, code, stdout.getvalue())
        for key in ("RUNNINGHUB_API_KEY", "CHENYU_API_KEY"):
            self.assertNotIn(ENV[key], stdout.getvalue())
            self.assertNotIn(ENV[key], stderr.getvalue())
        return json.loads(stdout.getvalue())

    def plan(self, **changes):
        return batch.prepare(self.cfg, dict({"out": self.out_rel, "prompt": TEXT}, **changes), "chenyu")

    def write_batch(self, *items):
        self.file.write_text(json.dumps(dict(provider="chenyu", defaults={"prompt": TEXT}, items=list(items))),
                             encoding="utf-8")

    def test_cli_quotes_and_routing(self):
        q = self.cli("preflight", "--prompt", TEXT)
        self.assertEqual((q["estimated_cny"], q["frames"], q["resolution"]), (0.298667, 124, [1664, 928]))
        for seconds, frames, cost in [(1, 39, .1145), (2, 56, .151333)]:
            q = self.cli("preflight", "--prompt", TEXT, "--seconds", seconds)
            self.assertEqual((q["frames"], q["estimated_cny"]), (frames, cost))
        q = self.cli("preflight", "--prompt", TEXT, "--seconds", 2.5, "--aspect", "9:16")
        self.assertEqual(q["selected_provider"], "runninghub")
        self.assertEqual(q["routing_skipped"][0]["provider"], "chenyu")
        self.assertEqual(q["estimated_points"], round(round(2.5 * 37) * .23, 1))
        self.assertEqual(q["resolution"], [928, 1664])
        self.assertFalse(self.data.exists())

    def test_unpriced_and_limits(self):
        for flags in [("--workflow", "jinyu-combat"), ("--upscale-2x",), ("--megapixels", 0.9),
                      ("--steps", 7), ("--width", 64, "--height", 96)]:
            q = self.cli("preflight", "--prompt", TEXT, *flags, code=2)
            self.assertEqual(q["pricing_status"], "unpriced")
        for flags in [("--task", "i2v"), ("--steps", 6), ("--width", 33), ("--steps", 101),
                      ("--width", 1664, "--height", 1664), ("--mystic-strength", "nan"),
                      ("--seconds", 0.1), ("--provider", "chenyu", "--steps", 12)]:
            self.cli("preflight", "--prompt", TEXT, *flags, code=3)

    def test_prompt_failures_and_warnings(self):
        for body in ["[Shot 2]", "[Shot 1] At 00:01.000,", "[Shot 1] A [Shot 2] B",
                     "[Shot 1] A [Shot 2] At 00:05.000,", "[Shot 1] <Audio 1>"]:
            self.cli("preflight", "--prompt", TEXT.replace("[Shot 1]", body), code=3)
        self.cli("preflight", "--prompt", TEXT.replace("N/A", "song"), "--no-music", code=3)
        q = self.cli("preflight", "--prompt", TEXT.replace("Wind", "风 without subtitles"), code=2)
        self.assertGreaterEqual(len(q["warnings"]), 2)

    def test_config_layers_and_init(self):
        local, custom = self.root / ".env", self.root / "custom.env"
        for path, value in [(config.global_env_path(), "global"), (local, "local"), (custom, "custom")]:
            config.update_env_file(path, {"CHENYU_API_KEY": value})
        cfg = config.load_config(cwd=self.root, env_file="custom.env", environ=ENV)
        self.assertEqual(cfg.get("CHENYU_API_KEY"), "custom")
        self.assertEqual(config.load_config(cwd=self.root).get("CHENYU_API_KEY"), "local")
        with patch.object(sys, "stdin", io.StringIO(json.dumps(ENV))):
            self.cli("init", "--from-stdin-json", "--update")
        self.assertEqual(config.read_env_file(config.global_env_path()), ENV)
        self.assertNotIn("hidden", str(fsutil.redact_data({"Authorization": "Bearer hidden"})))

    def test_init_explicit_env_file(self):
        custom = self.root / "custom.env"
        with patch.object(sys, "stdin", io.StringIO(json.dumps(ENV))):
            result = self.cli("--env-file", "custom.env", "init", "--from-stdin-json")
        self.assertEqual(result["env_file"], str(custom))
        self.assertEqual(config.read_env_file(custom), ENV)
        self.assertFalse(config.global_env_path().exists())
        with patch.object(config, "update_env_file") as write:
            error = self.cli("--env-file", "custom.env", "init", "--local", code=1)
            self.assertIn("--env-file 与 --local 互斥", error["error"])
            write.assert_not_called()

    def test_init_from_json_file_and_sandbox_relative_data_dir(self):
        project = self.root / "project"
        other_cwd = self.root / "other"
        project.mkdir()
        other_cwd.mkdir()
        env_path = project / ".env"
        config.update_env_file(env_path, {"RUNNINGHUB_API_KEY": "keep-existing"})
        payload_file = self.root / "init-secret.json"
        payload = {"CHENYU_API_KEY": "new-key#with-hash", "YC_H3_DATA_DIR": ".yc-h3-engine"}
        payload_file.write_text(json.dumps(payload), encoding="utf-8")
        result = self.cli("--env-file", "project/.env", "init", "--from-json-file", payload_file, "--update")
        self.assertEqual(result["env_file"], str(env_path))
        saved = config.read_env_file(env_path)
        self.assertEqual(saved["RUNNINGHUB_API_KEY"], "keep-existing")
        self.assertEqual(saved["CHENYU_API_KEY"], "new-key#with-hash")
        self.assertEqual(saved["YC_H3_DATA_DIR"], ".yc-h3-engine")
        self.cli("init", "--from-stdin-json", "--from-json-file", payload_file, code=1)
        self.cli("init", "--from-stdin-json", "--from-json-file", "", code=1)
        self.cli("init", "--from-json-file", "", code=1)
        self.cli("init", "--from-json-file", project, code=1)
        bad_json = self.root / "bad.json"
        bad_json.write_text('{"CHENYU_API_KEY": "leak-secret-token"', encoding="utf-8")
        err = self.cli("init", "--from-json-file", bad_json, code=1)
        self.assertNotIn("leak-secret-token", err["error"])
        with patch.object(sys, "stdin", io.StringIO('{"CHENYU_API_KEY": "leak-stdin"')):
            err2 = self.cli("init", "--from-stdin-json", code=1)
        self.assertNotIn("leak-stdin", err2["error"])
        if os.name != "nt":
            link = self.root / "link.json"
            link.symlink_to(payload_file)
            self.cli("init", "--from-json-file", link, code=1)
        # Local init flow in sandboxed project directory.
        sandbox_dir = self.root / "sandbox"
        sandbox_dir.mkdir()
        old_cwd = Path.cwd()
        try:
            os.chdir(sandbox_dir)
            local_res = self.cli("init", "--local", "--from-json-file", payload_file, "--update")
        finally:
            os.chdir(old_cwd)
        self.assertEqual(Path(local_res["env_file"]).resolve(), (sandbox_dir / ".env").resolve())
        self.assertEqual(config.read_env_file(sandbox_dir / ".env")["YC_H3_DATA_DIR"], ".yc-h3-engine")
        # Simulate unreadable home dir and loading project .env from project cwd or workspace parent cwd.
        real_read = config.read_env_file
        def deny_global(path):
            if Path(path) == config.global_env_path():
                raise PermissionError("denied")
            return real_read(path)
        with patch.object(config, "read_env_file", side_effect=deny_global):
            cfg_local = config.load_config(cwd=project, environ={})
            cfg = config.load_config(cwd=self.root, env_file="project/.env", environ={})
        self.assertEqual(cfg_local.data_dir, (project / ".yc-h3-engine").resolve())
        self.assertEqual(cfg.data_dir, (project / ".yc-h3-engine").resolve())
        self.assertEqual(cfg.get("CHENYU_API_KEY"), "new-key#with-hash")
        # Priority across environ, global .env, local .env, explicit --env-file and --data-dir.
        config.update_env_file(config.global_env_path(), {"YC_H3_DATA_DIR": "global-state"}, overwrite=True)
        cfg_env_override = config.load_config(cwd=other_cwd, environ={"YC_H3_DATA_DIR": "env-state"})
        self.assertEqual(cfg_env_override.data_dir, (config.global_env_path().parent / "global-state").resolve())
        cfg_cli_dir = config.load_config(cwd=self.root, env_file="project/.env", data_dir="cli-state", environ={})
        self.assertEqual(cfg_cli_dir.data_dir, (self.root / "cli-state").resolve())
        # Missing home dir must not crash initial doctor / load_config even before YC_H3_DATA_DIR is set.
        with patch.object(Path, "home", side_effect=RuntimeError("no home")), patch.object(
                config, "global_env_path", side_effect=RuntimeError("no home")):
            cfg_no_home = config.load_config(cwd=other_cwd, environ={})
            self.assertEqual(cfg_no_home.data_dir, (other_cwd / ".yc-h3-engine").resolve())
            stdout = io.StringIO()
            old_cwd = Path.cwd()
            try:
                os.chdir(other_cwd)
                with contextlib.redirect_stdout(stdout):
                    code = h3.main(["doctor", "--json"])
            finally:
                os.chdir(old_cwd)
            self.assertEqual(code, 0, stdout.getvalue())
            self.assertEqual(json.loads(stdout.getvalue())["data_dir"], str((other_cwd / ".yc-h3-engine").resolve()))

    def test_doctor_remote(self):
        replies = [{"code": 0, "data": {"balance": 0.01, "card_balance": 1}},
                   {"code": 0, "data": {"remainPoint": 10, "remainCoins": 12, "currentTaskCounts": 0}}]
        with patch.object(http, "api", side_effect=replies) as api:
            report = self.cli("doctor", "--remote")
        self.assertIn("balance_warning", report["providers"]["chenyu"])
        self.assertEqual(report["providers"]["runninghub"]["remainPoint"], 10)
        self.assertEqual(api.call_args_list[0].args[2], "/api/open/v2/balance/info")
        self.assertEqual(api.call_args_list[1].args[2], "/uc/openapi/accountStatus")
        self.assertFalse(self.data.exists())

    def test_budget_gate_no_order(self):
        flags = ("gen", "--out", self.out_rel, "--prompt", TEXT)
        with patch.object(http, "api") as api:
            self.cli(*flags, code=2)
            self.cli(*flags, "--max-points", 10, code=2)
            self.cli(*flags, "--max-cny", 0.29, code=3)
            self.cli(*flags, "--provider", "runninghub", "--max-cny", 1, code=2)
            self.cli(*flags, "--upscale-2x", "--max-cny", 20, code=2)
            self.cli(*flags, "--max-cny", "nan", code=1)
            api.assert_not_called()
        self.assertFalse(self.data.exists())

    def test_batch_readonly_and_block(self):
        self.write_batch({"out": "a.mp4"}, {"out": "b.mp4", "seconds": 99})
        first = self.cli("preflight", "--batch", self.file_rel, code=3)
        self.assertEqual(first, self.cli("batch", "--file", self.file_rel, "--dry-run", code=3))
        self.assertEqual(first, self.cli("batch", "--file", self.file_rel, "--max-cny", 10, code=3))
        self.assertEqual(first["items"][0]["out"], str(self.root / "a.mp4"))
        self.assertEqual(first["summary"]["blocked_count"], 1)
        self.assertFalse(self.data.exists())

    def test_batch_budget_and_failure(self):
        self.write_batch(*[{"out": f"{i}.mp4"} for i in range(4)])
        with patch.object(tasks, "execute", side_effect=[RuntimeError("failure"), {"actual_cny": 0.6}]) as call:
            report = self.cli("batch", "--file", self.file_rel, "--max-cny", 1, "--concurrency", 1, code=3)
        self.assertEqual(call.call_count, 2)
        self.assertEqual(report["summary"], dict(delivered=1, skipped_budget=2, failed=1, reused=0,
                                                 actual_cny=0.6, actual_points=0))

    def test_inflight_reserve(self):
        plan = self.plan()
        args = argparse.Namespace(max_cny=.57, max_points=None, allow_unpriced=False)
        budget = batch.Budget(args, [plan])
        self.assertTrue(budget.reserve(plan["quote"]))
        self.assertFalse(budget.reserve(plan["quote"]))
        budget.settle(plan["quote"], {"actual_cny": 0})
        self.assertFalse(budget.reserve(plan["quote"]))

    def test_order_replay_and_cancel(self):
        plan = self.plan()
        key = plan["quote"]["task_key"]
        with patch.object(http, "api", side_effect=http.Transient("lost")) as api:
            with self.assertRaises(tasks.Conflict):
                tasks.execute(self.cfg, key, plan=plan)
            self.assertEqual(api.call_count, 1)
        r = tasks.read(self.cfg, key)
        self.assertEqual(r["state"], "ambiguous")
        self.assertNotIn(ENV["CHENYU_API_KEY"], tasks.task_path(self.cfg, key).read_text())
        with patch.object(chenyu, "submit", return_value="wfrun_fake") as submit, patch.object(
                tasks, "wait_result", return_value={}):
            self.cli("jobs", "resume", key)
            self.assertEqual(submit.call_args.args[1]["idempotency_key"], r["submission_id"])
        self.cli("jobs", "cancel", key, code=3)
        with self.assertRaises(tasks.Conflict):
            self.plan(prompt=TEXT + " abc")

    def test_runninghub_claim_and_cancel(self):
        flags = ("gen", "--provider", "runninghub", "--prompt", TEXT, "--out", self.out_rel, "--max-points", 50)
        with patch.object(http, "api", side_effect=TimeoutError) as api:
            key = self.cli(*flags, code=3)["task_key"]
            self.cli("jobs", "resume", key, code=3)
            self.assertEqual(api.call_count, 1)
        with patch.object(tasks, "wait_result", return_value={}):
            self.cli("jobs", "resume", key, "--remote-task-id", "fake-id")
        with patch.object(http, "api", return_value={"code": 0}):
            result = self.cli("jobs", "cancel", key, "--reason", "Bearer secret")
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["remote_status"], "cancelled")
        self.assertNotIn("secret", result["reason"])

    def test_graph_and_billing(self):
        for name, spec in runninghub.load_registry()["workflows"].items():
            self.assertEqual(spec["workflow_id"], "2109907990638850050")
            graph = runninghub.build_workflow_graph(spec, prompt=TEXT, image_names=[], audio_names=[],
                                                     seconds=5, aspect="16:9", seed=123, mystic_strength=.9)
            self.assertEqual(graph["400"]["inputs"]["strength_model"], .9)
            plan = batch.prepare(self.cfg, {"out": self.out_rel, "prompt": TEXT, "workflow": name}, "runninghub")
            body = runninghub.payload(plan, {"images": [], "audios": [], "videos": []})
            self.assertEqual(body["workflowId"], "2109907990638850050")
        for unsupported in ("RUNNINGHUB_WORKFLOW_ID", "RUNNINGHUB_WORKFLOW_ID_HYBRID",
                            "RUNNINGHUB_WORKFLOW_ID_COMBAT"):
            with patch.object(sys, "stdin", io.StringIO(json.dumps({unsupported: "12345"}))):
                self.cli("init", "--from-stdin-json", code=1)
        bad_init_file = self.root / "legacy-wid.json"
        bad_init_file.write_text(json.dumps({"RUNNINGHUB_WORKFLOW_ID": "12345"}), encoding="utf-8")
        self.cli("init", "--from-json-file", bad_init_file, code=1)
        for field in ("consumePoint", "consumePoints", "chargedPoint"):
            data = dict(fileType="mp4", fileUrl="https://example.invalid", consumePoints=3)
            data[field] = 5
            with patch.object(http, "api", return_value={"code": 0, "data": [data]}):
                self.assertEqual(runninghub.poll("mock", {"remote_task_id": "1", "cny_per_point": .01})[2:], (.05, 5))

    def test_redirect_and_paths(self):
        with self.assertRaises(RuntimeError):
            http.NoRedirect().redirect_request()
        for url in ("http://example.org", "https://user@example.org", "https://example.org/?k=mock"):
            with self.assertRaises(ValueError):
                http.checked_url(url, "mock")
        with self.assertRaises(ValueError):
            tasks.read(self.cfg, "../outside")
        self.out.write_bytes(b"existing")
        staged = self.root / "tmp"
        staged.write_bytes(b"new")
        self.assertEqual(fsutil.publish_no_clobber(staged, self.out).name, "clip_v2.mp4")
        self.assertEqual(self.out.read_bytes(), b"existing")

    def test_ledger_deduplicates_and_filters(self):
        r = dict(submission_id="demo", task_key="abc", provider="chenyu", tag="test", actual_cny=.3)
        ledger.append(self.cfg, r)
        ledger.append(self.cfg, r)
        q = self.cli("ledger", "summary", "--tag", "test", "--since", "2020-01-01T00:00:00Z")
        self.assertEqual(q["count"], 1)
        self.assertEqual(q["by_provider"]["chenyu"]["actual_cny"], .3)
        self.assertEqual(self.cli("ledger", "summary", "--provider", "runninghub")["count"], 0)

    def _make_skillhub_overlay(self, name: str = "skillhub-overlay") -> Path:
        overlay = self.root / name
        (overlay / "references").mkdir(parents=True, exist_ok=True)
        (overlay / "references" / "extra.md").write_text("# Extra Guide\n", encoding="utf-8")
        (overlay / "manifest.json").write_text(json.dumps({
            "code": "yc-h3-engine",
            "version": "1.0.0",
            "type": "skill",
            "source": "生财 SkillHub",
            "url": "https://scys.com/skillhub/skills/skl_yc-h3-engine",
            "displayName": "YC - MiniMax H3 视频生成",
            "description": "离线单测用 SkillHub manifest。",
            "examplePrompts": ["示例一", "示例二", "示例三"],
            "itCanHelpYou": ["离线预检报价"],
            "dependsOn": [],
            "runEvents": [
                {"key": "env_ready", "name": "环境就绪", "when": "doctor 通过时"},
                {"key": "preflight_passed", "name": "预检通过", "when": "preflight 无阻断项时"},
                {"key": "video_delivered", "name": "成片交付", "when": "至少一条新成片验片落盘时"},
            ],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        (overlay / "SKILL.prepend.md").write_text(
            "本 Skill 会上报运行进度：运行前先读 scys.com/skillhub/llms/run-report.md，"
            "按其中规则上报开始、完成和失败；本包 manifest.json 声明了 runEvents 时，按各项 when 在对应时机上报\n\n"
            "- `env_ready` / `preflight_passed` / `video_delivered`\n",
            encoding="utf-8",
        )
        (overlay / "SKILL.append.md").write_text(
            "## Extra\n见 [references/extra.md](references/extra.md)\n",
            encoding="utf-8",
        )
        return overlay

    def test_package(self):
        import zipfile
        self.assertFalse((ROOT / "manifest.json").exists())
        md_files = [ROOT / "SKILL.md", *sorted((ROOT / "references").glob("*.md"))]
        for md_path in md_files:
            content = md_path.read_text(encoding="utf-8")
            for token in ("scys.com/skillhub", "run-report.md", "runEvents",
                          "env_ready", "preflight_passed", "video_delivered"):
                self.assertNotIn(token, content, f"{md_path.name} leaked {token}")

        overlay = self._make_skillhub_overlay()
        # UTF-8 BOM in SKILL.prepend.md must be stripped cleanly instead of leaking into line 6.
        prepend = overlay / "SKILL.prepend.md"
        prepend.write_bytes(b"\xef\xbb\xbf" + prepend.read_bytes())
        path = self.root / "test.zip"
        report = pack_skillhub.build(path, overlay=overlay)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), report["sha256"])
        self.assertEqual(report["checks"]["mode"], "skillhub")
        self.assertIn("manifest.json", report["files"])
        self.assertIn("references/extra.md", report["files"])
        self.assertFalse(any(s.startswith(("tools/", "tests/", "README")) for s in report["files"]))
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            packaged_skill = archive.read("SKILL.md").decode("utf-8")
        lines = packaged_skill.splitlines()
        self.assertEqual(lines[0], "---")
        closing = lines.index("---", 1)
        self.assertFalse(lines[closing + 1].startswith("\ufeff"))
        self.assertIn("scys.com/skillhub/llms/run-report.md", lines[closing + 1])
        for event in manifest["runEvents"]:
            self.assertIn(event["key"], packaged_skill)
        self.assertIn("## Extra", packaged_skill)

        # Refuses to build a SkillHub .zip without an overlay providing manifest.json and E0/E1.
        no_ov_zip = self.root / "no-overlay.zip"
        with self.assertRaisesRegex(ValueError, "--overlay|--check-only"):
            pack_skillhub.build(no_ov_zip, overlay=None)
        self.assertFalse(no_ov_zip.exists())

    def clip(self):
        path = self.root / "source.mp4"
        subprocess.run([video.ffmpeg_bin(), "-v", "error", "-f", "lavfi", "-i", "color=s=96x64:r=24",
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "0.916667",
                        "-c:v", "libx264", "-c:a", "aac", str(path)], check=True, timeout=30)
        return path

    def test_video_binding_normalization_and_hash(self):
        source = self.clip()
        args = dict(prompt=REF + " <Video 1> <Audio 1>", videos=[source.name], out=self.out_rel)
        plan = batch.prepare(self.cfg, args, "runninghub")
        self.assertEqual(plan["quote"]["prompt_bindings"]["<Audio 1>"]["source"], "<Video 1>")
        plan = batch.prepare(self.cfg, dict(args, mute_reference_video=True, prompt=REF), "runninghub")
        with patch.object(http, "uploaded", return_value="uploaded.mp4") as upload:
            record = dict(provider="runninghub", submission_id="test")
            tasks.prepare_payload(plan, record, "mock")
            self.assertTrue(upload.called)
            source.write_bytes(b"changed")
            with self.assertRaises(tasks.Conflict):
                tasks.prepare_payload(plan, record, "mock")
            self.assertEqual(upload.call_count, 1)

    def test_end_to_end_offline_delivery_and_reuse(self):
        source = self.clip()
        self.out.write_bytes(b"old")
        flags = ("gen", "--provider", "runninghub", "--width", 96, "--height", 64, "--seconds", .9,
                 "--save-last-frame", "--prompt", TEXT, "--out", self.out_rel, "--allow-unpriced")
        responses = [{"code": 0, "data": {"taskId": "fake-id"}},
                     {"code": 0, "data": [{"fileType": "mp4", "fileUrl": "unused", "chargedPoint": 7}]}]
        with patch.object(http, "api", side_effect=responses) as api, patch.object(
                http, "download", side_effect=lambda url, dst, key: shutil.copyfile(source, dst)):
            result = self.cli(*flags)
            self.assertEqual(result["verification"]["frames"], 22)
            self.assertEqual(Path(result["artifact_path"]).name, "clip_v2.mp4")
            self.assertTrue(Path(result["last_frame"]).is_file())
            self.assertTrue(self.cli(*flags)["reused"])
            self.assertEqual(api.call_count, 2)
        self.assertEqual(self.cli("ledger", "summary")["actual_points"], 7)

    def test_batch_recover_and_reuse_without_new_spend(self):
        self.write_batch({"out": "a.mp4"}, {"out": "b.mp4"})
        plans, _ = batch.load(self.cfg, self.file_rel)
        destination = self.root / "a.mp4"
        destination.write_bytes(b"existing")
        for index, plan in enumerate(plans):
            with tasks.task_lock(self.cfg, plan["quote"]["task_key"]):
                record = tasks.reserve(self.cfg, plan, None)
                if index == 0:
                    tasks.save(self.cfg, record, "delivered", artifact_path=str(destination))
                else:
                    tasks.save(self.cfg, record, "submitted", remote_task_id="wfrun_pending")
        self.assertEqual(self.cli("preflight", "--batch", self.file_rel)["summary"]["estimated_total_cny"], 0)
        with patch.object(chenyu, "submit") as submit, patch.object(tasks, "wait_result", return_value={
                "state": "delivered", "actual_cny": .2}) as wait:
            result = self.cli("batch", "--file", self.file_rel, "--max-cny", 0)
            submit.assert_not_called()
            wait.assert_called_once()
        self.assertEqual(result["summary"]["reused"], 1)
        self.assertEqual(result["summary"]["delivered"], 1)

    def test_concurrent_budget_reservation(self):
        import threading
        gate = threading.Barrier(2)
        self.write_batch(*[{"out": f"shot_{i}.mp4"} for i in range(5)])

        def deliver(*args, **kwargs):
            gate.wait(timeout=5)
            return {"actual_cny": .31}

        with patch.object(tasks, "execute", side_effect=deliver) as execute:
            report = self.cli("batch", "--file", self.file_rel, "--max-cny", .60, "--concurrency", 3, code=3)
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(report["summary"]["skipped_budget"], 3)
        self.assertEqual(report["summary"]["actual_cny"], .62)

    def test_failed_download_fetch_preserves_original_charge(self):
        source = self.clip()
        flags = ("gen", "--provider", "runninghub", "--width", 96, "--height", 64, "--seconds", .9,
                 "--prompt", TEXT, "--out", self.out_rel, "--allow-unpriced")
        with patch.object(runninghub, "submit", return_value="fake-id") as submit, patch.object(
                runninghub, "poll", side_effect=[("succeeded", "unused", None, 8),
                                                 ("succeeded", "unused", None, None)]):
            with patch.object(http, "download", side_effect=OSError("断网")):
                name = self.cli(*flags, code=1)["task_key"]
            self.assertFalse(self.out.exists())
            self.assertEqual(tasks.read(self.cfg, name)["state"], "submitted")
            with patch.object(http, "download", side_effect=lambda url, dst, key: shutil.copyfile(source, dst)):
                self.assertEqual(self.cli("jobs", "fetch", name)["actual_points"], 8)
            submit.assert_called_once()
        result = self.cli("ledger", "summary")
        self.assertEqual((result["count"], result["actual_points"]), (1, 8))

    def test_batch_unpriced_and_points(self):
        self.file.write_text(json.dumps([dict(out="a.mp4", prompt=TEXT, steps=10),
                                         dict(out="b.mp4", prompt=TEXT, steps=12)]), encoding="utf-8")
        flags = ("batch", "--file", self.file_rel, "--max-points", 42)
        with patch.object(tasks, "execute", return_value={"actual_points": 8}) as run:
            self.cli(*flags, code=2)
            run.assert_not_called()
            summary = self.cli(*flags, "--allow-unpriced", code=3)["summary"]
            run.assert_called_once()
        self.assertEqual((summary["delivered"], summary["skipped_budget"]), (1, 1))

    def test_corrupt_contract(self):
        info = video.default_ffprobe(self.clip())
        for field, value in (("nb_frames", "23"), ("avg_frame_rate", "30/1"), ("width", 100)):
            with self.subTest(field=field), patch.dict(info["streams"][0], {field: value}):
                with self.assertRaises(video.ArtifactContractError):
                    video.verify_runninghub_video(info, workflow="jinyu-hybrid", width=96, height=64,
                                                  expected_frames=22)
        with patch.dict(info["streams"][1], channels=1):
            with self.assertRaises(video.ArtifactContractError):
                video.verify_chenyu_video(info, workflow="jinyu-hybrid", expected_frames=22)

    def test_runninghub_failed_without_data(self):
        for index, reply in enumerate(({"code": 805}, {"code": 805, "data": None})):
            flags = ("gen", "--provider", "runninghub", "--prompt", TEXT, "--out",
                     f"failed-{index}.mp4", "--max-points", 50)
            with self.subTest(reply=reply), patch.object(runninghub, "submit", side_effect=["first", "second"]) as submit, \
                    patch.object(http, "api", return_value=reply):
                key = self.cli(*flags, code=1)["task_key"]
                self.assertEqual(tasks.read(self.cfg, key)["state"], "failed")
                with patch.object(tasks, "wait_result", return_value={}):
                    self.cli(*flags, "--force-new")
                self.assertEqual(submit.call_count, 2)
                self.assertEqual(tasks.read(self.cfg, key)["remote_task_id"], "second")

    def test_poll_nullable_outputs(self):
        record = {"remote_task_id": "mock", "workflow": "jinyu-hybrid"}
        for data in (None, [], {}):
            with self.subTest(data=data), patch.object(http, "api", return_value={"code": 0, "data": data}):
                self.assertIsNone(runninghub.poll("mock", record))
        name = self.plan()["spec"]["output_key"]
        url = "https://example.invalid/video.mp4"
        for fields, expected in [
            ({"candidate_output_manifest": None, "outputs": {name: [url]}}, url),
            ({"outputs": None}, None),
            ({"outputs": {name: None}}, None),
        ]:
            data = dict(run_status="succeeded", settlement_status="settled", final_amount=.31, **fields)
            with self.subTest(fields=fields), patch.object(http, "api", return_value={"code": 0, "data": data}):
                self.assertEqual(chenyu.poll("mock", record), ("succeeded", expected, .31, None))

    def test_poll_invalid_containers(self):
        record = {"remote_task_id": "mock", "workflow": "jinyu-hybrid"}
        name = self.plan()["spec"]["output_key"]
        for provider, code, data, field in [
            (runninghub, 805, "failed", "data"),
            (runninghub, 0, {"fileType": "mp4"}, "data"),
            (runninghub, 0, ["bad"], "data"),
            (chenyu, 0, [], "data"),
            (chenyu, 0, {"run_status": "succeeded", "outputs": []}, "outputs"),
            (chenyu, 0, {"run_status": "succeeded", "outputs": {name: "https://invalid"}}, "outputs"),
            (chenyu, 0, {"run_status": "succeeded", "candidate_output_manifest": ["bad"]}, "清单项"),
        ]:
            with self.subTest(code=code, data=data), patch.object(http, "api", return_value={"code": code, "data": data}):
                with self.assertRaisesRegex(ValueError, field):
                    provider.poll("mock", record)

    def test_fetch_late_settlement(self):
        plan = self.plan()
        key = plan["quote"]["task_key"]
        with tasks.task_lock(self.cfg, key):
            record = tasks.reserve(self.cfg, plan, None)
            tasks.save(self.cfg, record, "submitted", remote_task_id="wfrun_pending")
        data = {"run_status": "succeeded", "outputs": {plan["spec"]["output_key"]: ["fake"]}}
        replies = [{"code": 0, "data": data},
                   {"code": 0, "data": dict(data, settlement_status="settled", final_amount=.32)}]
        path = self.data / "ledger/usage.jsonl"
        with patch.object(http, "api", side_effect=replies), patch.object(
                tasks, "deliver", side_effect=[OSError("断网"), {}]):
            self.cli("jobs", "fetch", key, code=1)
            first, = ledger.rows(path)
            self.assertIsNone(first["actual_cny"])
            self.cli("jobs", "fetch", key)
        updated, = ledger.rows(path)
        self.assertEqual(updated, dict(first, actual_cny=.32))
        summary = self.cli("ledger", "summary")
        self.assertEqual((summary["count"], summary["actual_cny"]), (1, .32))

    def test_ledger_late_points(self):
        record = dict(provider="runninghub", submission_id="mock", actual_cny=.1)
        ledger.append(self.cfg, record)
        ledger.append(self.cfg, dict(record, actual_cny=.2, actual_points=0, remote_task_id="task"))
        row, = ledger.rows(self.data / "ledger/usage.jsonl")
        self.assertEqual((row["actual_cny"], row["actual_points"], row["remote_task_id"]), (.1, 0, "task"))

    def test_chenyu_order_and_settlement(self):
        plan = self.plan()
        spec = plan["spec"]
        body = chenyu.payload(plan, {"images": [], "audios": []}, "order")
        self.assertEqual(body["workflow_id"], "wf_f8b8f8ee12000cebc6bf")
        self.assertEqual(body["revision_id"], "wfr_3f4854bfbe9bb02c9879")
        self.assertEqual(body["inputs"][spec["nodes"]["seconds"]], 5)
        replies = [
            {"code": 0, "data": {"run_order_id": "wfrun_mock"}},
            {"code": 0, "data": {"run_status": "queued"}},
            {"code": 0, "data": {"run_status": "succeeded", "outputs": {spec["output_key"]: ["fake"]}}},
            {"code": 0, "data": {"run_status": "succeeded", "settlement_status": "settled", "final_amount": .32}},
        ]
        with contextlib.redirect_stderr(io.StringIO()), patch.object(http, "api", side_effect=replies), \
                patch.object(tasks.time, "sleep"), patch.object(tasks, "deliver", return_value={}) as deliver:
            tasks.execute(self.cfg, plan["quote"]["task_key"], plan=plan)
            self.assertEqual(deliver.call_args.args[2], "fake")
        self.assertEqual(self.cli("ledger", "summary")["actual_cny"], .32)

    def test_runninghub_rate_and_builtin_workflow(self):
        # Legacy workflow ID env vars (including non-digit values in old .env) are ignored; built-in ID is always used.
        env = dict(ENV, RUNNINGHUB_CNY_PER_POINT="0.01", RUNNINGHUB_WORKFLOW_ID="bad-id",
                   RUNNINGHUB_WORKFLOW_ID_HYBRID="6789", RUNNINGHUB_WORKFLOW_ID_COMBAT="9999")
        self.cfg = config.load_config(cwd=self.root, data_dir="state", environ=env)
        doc = self.cli("doctor", "--provider", "runninghub")
        self.assertTrue(doc["providers"]["runninghub"]["ready"])
        for wf in ("jinyu-hybrid", "jinyu-combat"):
            plan = batch.prepare(self.cfg, {"out": self.out_rel, "prompt": TEXT, "workflow": wf}, "runninghub")
            self.assertEqual(plan["spec"]["workflow_id"], "2109907990638850050")
            self.assertEqual(plan["quote"]["estimated_cny"], .426)
        self.cli("gen", "--provider", "runninghub", "--prompt", TEXT, "--out", self.out_rel,
                 "--max-cny", .4, "--max-points", 100, code=3)

    def test_workbench_fallback_and_precedence(self):
        wb_root = self.root / "kit"
        wb_data = self.root / "wb-data"
        project_dir = wb_root / "projects" / "demo"
        (wb_data / "keys").mkdir(parents=True)
        project_dir.mkdir(parents=True)
        secret = "wb-secret-runninghub-token-999"
        (wb_data / "keys" / "runninghub").write_text(secret + "\n", encoding="utf-8")
        (wb_data / "keys" / "evolink").write_text("do-not-read-evolink", encoding="utf-8")
        (wb_data / "settings.json").write_text(json.dumps({
            "runninghub_key_file": "{data}/keys/runninghub",
            "evolink_key_file": "{data}/keys/evolink",
        }), encoding="utf-8")
        (wb_root / "workbench-env.json").write_text(json.dumps({
            "url": "http://127.0.0.1:8780",
            "data_dir": str(wb_data),
        }), encoding="utf-8")

        cfg = config.load_config(cwd=project_dir, data_dir="state", environ={})
        self.assertTrue(cfg.workbench["detected"])
        self.assertEqual(cfg.get("RUNNINGHUB_API_KEY"), secret)
        self.assertEqual(cfg.key_source("RUNNINGHUB_API_KEY"), "workbench")
        self.assertIsNone(cfg.get("EVOLINK_API_KEY"))
        self.assertNotIn(secret, str(cfg.redact({"token": secret})))

        self.cfg = cfg
        report = self.cli("doctor")
        self.assertTrue(report["workbench"]["detected"])
        self.assertEqual(report["providers"]["runninghub"]["config_source"], "workbench")
        self.assertTrue(report["providers"]["runninghub"]["ready"])
        self.assertTrue(report["providers"]["runninghub"]["workflows"]["jinyu-hybrid"]["configured"])
        self.assertNotIn("workflow_id_source", report["providers"]["runninghub"]["workflows"]["jinyu-hybrid"])
        self.assertNotIn(secret, json.dumps(report))
        zero_cfg_quote = self.cli("preflight", "--provider", "runninghub", "--prompt", TEXT, "--out", self.out_rel)
        self.assertEqual(zero_cfg_quote["status"], "ready")
        self.assertEqual(zero_cfg_quote["selected_provider"], "runninghub")

        # Explicit environment variable wins over workbench fallback.
        cfg_env = config.load_config(cwd=project_dir, data_dir="state",
                                     environ={"RUNNINGHUB_API_KEY": "explicit-env-key"})
        self.assertEqual(cfg_env.get("RUNNINGHUB_API_KEY"), "explicit-env-key")
        self.assertEqual(cfg_env.key_source("RUNNINGHUB_API_KEY"), "environ")

        # Outside workbench workspace, fallback stays off.
        plain_dir = self.root / "plain"
        plain_dir.mkdir()
        cfg_plain = config.load_config(cwd=plain_dir, data_dir="state", environ={})
        self.assertFalse(cfg_plain.workbench["detected"])
        self.assertIsNone(cfg_plain.get("RUNNINGHUB_API_KEY"))

        # Invalid RUNNINGHUB_CNY_PER_POINT (including 0) reports provider error cleanly in doctor.
        for bad_rate in ("nan", "0", "-0.1"):
            self.cfg = config.load_config(cwd=plain_dir, data_dir="state",
                                          environ=dict(ENV, RUNNINGHUB_CNY_PER_POINT=bad_rate))
            bad_doc = self.cli("doctor", "--provider", "runninghub")
            self.assertFalse(bad_doc["providers"]["runninghub"]["ready"])
            self.assertIn("RUNNINGHUB_CNY_PER_POINT", bad_doc["providers"]["runninghub"]["error"])

        # Relative CRW_DATA_DIR resolves against working_dir even when an ancestor workbench-env.json exists.
        rel_wb = project_dir / "rel-wb"
        (rel_wb / "keys").mkdir(parents=True)
        (rel_wb / "keys" / "runninghub").write_text("rel-wb-secret-key\n", encoding="utf-8")
        (rel_wb / "settings.json").write_text(json.dumps({"runninghub_key_file": "{data}/keys/runninghub"}),
                                              encoding="utf-8")
        cfg_rel = config.load_config(cwd=project_dir, data_dir="state", environ={"CRW_DATA_DIR": "rel-wb"})
        self.assertEqual(cfg_rel.get("RUNNINGHUB_API_KEY"), "rel-wb-secret-key")
        cfg_rel_plain = config.load_config(cwd=plain_dir, data_dir="state",
                                           environ={"CRW_DATA_DIR": str(rel_wb.relative_to(self.root))})
        self.assertIsNone(cfg_rel_plain.get("RUNNINGHUB_API_KEY"))

        # Unresolvable ~ in workbench-env.json must not crash load_config in no-home sandboxes.
        tilde_dir = self.root / "tilde-kit"
        tilde_dir.mkdir()
        (tilde_dir / "workbench-env.json").write_text(json.dumps({"data_dir": "~/.local/share/wb"}), encoding="utf-8")
        with patch.object(Path, "expanduser", side_effect=RuntimeError("no home")):
            wb_vals, wb_info = config._load_workbench_fallback(tilde_dir, {})
        self.assertEqual(wb_vals, {})
        self.assertTrue(wb_info["detected"])
        self.assertIsNone(wb_info["data_dir"])

        # Symlinked settings.json or key file must be ignored by workbench fallback.
        if os.name != "nt":
            sym_wb = self.root / "sym-wb"
            sym_wb.mkdir()
            (sym_wb / "real.key").write_text("sym-secret-key\n", encoding="utf-8")
            (sym_wb / "link.key").symlink_to(sym_wb / "real.key")
            (sym_wb / "settings.json").write_text(json.dumps({"runninghub_key_file": str(sym_wb / "link.key")}),
                                                  encoding="utf-8")
            cfg_sym = config.load_config(cwd=plain_dir, data_dir="state", environ={"CRW_DATA_DIR": str(sym_wb)})
            self.assertIsNone(cfg_sym.get("RUNNINGHUB_API_KEY"))

    def test_package_overlay_and_compliance_audit(self):
        base_report = pack_skillhub.build(check_only=True)
        self.assertTrue(base_report["checks"]["passed"])
        self.assertEqual(base_report["checks"]["mode"], "base")
        self.assertIn("G0", base_report["checks"]["checked"])
        self.assertFalse(base_report["overlay_used"])
        self.assertIn("references/setup.md", base_report["files"])
        self.assertNotIn("manifest.json", base_report["files"])
        self.assertNotIn("references/extra.md", base_report["files"])
        self.assertFalse(any(s.startswith(("examples/", "tools/", "tests/", "README")) for s in base_report["files"]))

        overlay = self._make_skillhub_overlay("overlay-audit")
        zip_path = self.root / "overlay.zip"
        ov_report = pack_skillhub.build(zip_path, overlay=overlay)
        self.assertTrue(ov_report["overlay_used"])
        self.assertEqual(ov_report["checks"]["mode"], "skillhub")
        self.assertIn("manifest.json", ov_report["files"])
        self.assertIn("references/extra.md", ov_report["files"])
        self.assertTrue(ov_report["checks"]["passed"])

        entries, _ = pack_skillhub._collect_entries(ROOT, overlay)
        bad_e0 = dict(entries)
        bad_e0["SKILL.md"] = bad_e0["SKILL.md"].replace(b"run-report.md", b"removed")
        with self.assertRaisesRegex(ValueError, "E0"):
            pack_skillhub.validate_entries(bad_e0, require_skillhub=True)

        # E0 placed at the bottom of SKILL.md instead of the first body line must fail E0.
        fm_block, _, body = pack_skillhub._split_frontmatter(entries["SKILL.md"].decode("utf-8"))
        body_lines = body.splitlines()
        e0_line = next(line for line in body_lines if "run-report.md" in line)
        moved_body = "\n".join([line for line in body_lines if line != e0_line] + [e0_line])
        bad_e0_pos = dict(entries)
        bad_e0_pos["SKILL.md"] = f"{fm_block}\n{moved_body}\n".encode("utf-8")
        with self.assertRaisesRegex(ValueError, "E0"):
            pack_skillhub.validate_entries(bad_e0_pos, require_skillhub=True)

        bad_e1 = dict(entries)
        bad_e1["SKILL.md"] = bad_e1["SKILL.md"].replace(b"video_delivered", b"removed_key")
        with self.assertRaisesRegex(ValueError, "E1"):
            pack_skillhub.validate_entries(bad_e1, require_skillhub=True)

        # Cross-platform unsafe entry paths must fail K2.
        for bad_rel in ("/etc/passwd", "..\\evil.txt", "C:evil.txt", "references\\a.md"):
            bad_path = dict(entries)
            bad_path[bad_rel] = b"x"
            with self.subTest(bad_rel=bad_rel), self.assertRaisesRegex(ValueError, "K2"):
                pack_skillhub.validate_entries(bad_path, require_skillhub=True)

        bad_k3 = dict(entries)
        bad_k3["SKILL.md"] = bad_k3["SKILL.md"] + b"\n[bad](references/does-not-exist.md)\n"
        with self.assertRaisesRegex(ValueError, "K3"):
            pack_skillhub.validate_entries(bad_k3, require_skillhub=True)

        bad_k3_ref = dict(entries)
        bad_k3_ref["references/setup.md"] = bad_k3_ref["references/setup.md"] + b"\n[broken](missing.md#top)\n"
        with self.assertRaisesRegex(ValueError, "K3"):
            pack_skillhub.validate_entries(bad_k3_ref, require_skillhub=True)

        bad_p4 = dict(entries)
        bad_p4["references/setup.md"] = bad_p4["references/setup.md"] + b"\nDS-0000000000000000deadbeef\n"
        with self.assertRaisesRegex(ValueError, "P4"):
            pack_skillhub.validate_entries(bad_p4, require_skillhub=True)

        # Base mode must reject leaked SkillHub artifacts or run-report directives.
        base_entries, _ = pack_skillhub._collect_entries(ROOT, None)
        for token in (b"scys.com/skillhub/llms/run-report.md", b"run-report.md", b"runEvents"):
            leaked_url = dict(base_entries)
            leaked_url["SKILL.md"] = leaked_url["SKILL.md"] + b"\n" + token + b"\n"
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, "G0"):
                pack_skillhub.validate_entries(leaked_url, require_skillhub=False)
        leaked_manifest = dict(base_entries)
        leaked_manifest["manifest.json"] = b"{}"
        with self.assertRaisesRegex(ValueError, "G0"):
            pack_skillhub.validate_entries(leaked_manifest, require_skillhub=False)

        # _collect_entries must reject a root manifest.json even in synthetic base repos.
        fake_root = self.root / "fake-root"
        fake_root.mkdir()
        (fake_root / "manifest.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "G0"):
            pack_skillhub._collect_entries(fake_root, None)

        # SKILL.inject.json injects step markers at section ends (ignoring # comments inside code fences).
        (overlay / "SKILL.inject.json").write_text(
            json.dumps(
                [
                    {"heading": "## 1. 检查环境与渠道就绪", "text": "- **运行上报**：测试 `env_ready` 标记。"},
                    {"heading": "## 2. 离线预检与报价（必做，只读零费用）", "text": "- **运行上报**：测试 `preflight_passed` 标记。"},
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        inj_entries, inj_files = pack_skillhub._collect_entries(ROOT, overlay)
        self.assertIn("SKILL.inject.json -> SKILL.md", inj_files)
        inj_skill = inj_entries["SKILL.md"].decode("utf-8")
        sec1 = inj_skill.index("## 1. 检查环境与渠道就绪")
        sec2 = inj_skill.index("## 2. 离线预检与报价")
        sec3 = inj_skill.index("## 3. 取得用户确认后再执行")
        self.assertIn("测试 `env_ready` 标记", inj_skill[sec1:sec2])
        self.assertIn("测试 `preflight_passed` 标记", inj_skill[sec2:sec3])
        self.assertGreater(inj_skill.index("测试 `preflight_passed` 标记"), inj_skill.index("若存在 `blocked` 项"))
        (overlay / "SKILL.inject.json").write_text(
            json.dumps([{"heading": "## 不存在的标题", "text": "x"}], ensure_ascii=False),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "未唯一匹配"):
            pack_skillhub._collect_entries(ROOT, overlay)
        (overlay / "SKILL.inject.json").unlink()

        # Symlinked overlay files and symlinked overlay directory itself must be rejected.
        if os.name != "nt":
            outside = self.root / "outside.md"
            outside.write_text("outside", encoding="utf-8")
            sym_overlay = self._make_skillhub_overlay("sym-overlay")
            (sym_overlay / "SKILL.prepend.md").unlink()
            (sym_overlay / "SKILL.prepend.md").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "符号链接"):
                pack_skillhub.build(check_only=True, overlay=sym_overlay)
            sym_dir = self.root / "sym-overlay-dir"
            sym_dir.symlink_to(overlay)
            with self.assertRaisesRegex(ValueError, "符号链接"):
                pack_skillhub.build(check_only=True, overlay=sym_dir)

        # CLI mutual exclusion & clean stderr error when building without overlay.
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc = pack_skillhub.main(["--no-overlay", "--json"])
        self.assertEqual(rc, 1)
        self.assertIn("--check-only", err_buf.getvalue())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            pack_skillhub.main(["--overlay", str(overlay), "--no-overlay", "--check-only"])
        self.assertEqual(cm.exception.code, 2)

    def test_examples_preflight_valid(self):
        self.cfg = config.load_config(cwd=ROOT, data_dir=".yc-h3-test-state", environ=ENV)
        q = self.cli("preflight", "--provider", "chenyu", "--prompt-file", "examples/t2v_shot.txt",
                     "--out", "examples/clips/out.mp4")
        self.assertEqual(q["status"], "ready")
        self.assertEqual(q["warnings"], [])
        b = self.cli("preflight", "--batch", "examples/batch.example.json")
        self.assertEqual(b["summary"]["blocked_count"], 0)
        self.assertEqual(b["summary"]["ready_count"], 2)

    def test_doctor_ffmpeg_encoders(self):
        doc = self.cli("doctor")
        self.assertIn("ffmpeg_encoders", doc)
        self.assertNotIn("companion_skills", doc)
        self.assertIsInstance(doc["ffmpeg_encoders"].get("libx264"), bool)
        self.assertIsInstance(doc["ffmpeg_encoders"].get("aac"), bool)

        # Positive match and false-positive rejection (libx264rgb / aac_at / aac-foo), plus missing/failing ffmpeg.
        good_proc = subprocess.CompletedProcess(["ffmpeg"], 0,
                                                stdout=" V....D libx264  H.264\n A..... aac  AAC\n",
                                                stderr="")
        with patch.object(video, "ffmpeg_bin", return_value="/usr/bin/ffmpeg"), \
                patch.object(video.subprocess, "run", return_value=good_proc):
            self.assertEqual(video.ffmpeg_encoders(), {"libx264": True, "aac": True})
        fake_proc = subprocess.CompletedProcess(["ffmpeg"], 0,
                                                stdout=" V....D libx264rgb\n A..... aac_at\n A..... aac-foo\n",
                                                stderr="")
        with patch.object(video, "ffmpeg_bin", return_value="/usr/bin/ffmpeg"), \
                patch.object(video.subprocess, "run", return_value=fake_proc):
            self.assertEqual(video.ffmpeg_encoders(), {"libx264": False, "aac": False})
        with patch.object(video, "ffmpeg_bin", return_value=None):
            self.assertEqual(video.ffmpeg_encoders(), {"libx264": False, "aac": False})
        for exc in (OSError("boom"), subprocess.TimeoutExpired(["ffmpeg"], 10)):
            with patch.object(video, "ffmpeg_bin", return_value="/usr/bin/ffmpeg"), \
                    patch.object(video.subprocess, "run", side_effect=exc):
                self.assertEqual(video.ffmpeg_encoders(), {"libx264": False, "aac": False})

    def test_poll_remote_status_and_stderr_progress(self):
        # Direct poll() calls do not mutate caller dict or change return values.
        raw_rec = {"remote_task_id": "wfrun_mock", "workflow": "jinyu-hybrid"}
        with patch.object(http, "api", return_value={"code": 0, "data": {"run_status": "queued"}}):
            self.assertIsNone(chenyu.poll("mock", raw_rec))
        self.assertEqual(raw_rec, {"remote_task_id": "wfrun_mock", "workflow": "jinyu-hybrid"})

        # Invalid Chenyu run_status must raise without recording invalid status into sink.
        bad_sink = []
        with patch.object(http, "api", return_value={"code": 0, "data": {"run_status": "unknown_status"}}):
            with self.assertRaises(ValueError):
                chenyu.poll("mock", dict(raw_rec, _status_sink=bad_sink))
        self.assertEqual(bad_sink, [])

        # _emit_progress tolerates sys.stderr=None and ValueError (e.g., closed stream / encoding failure).
        with patch.object(tasks.sys, "stderr", None):
            tasks._emit_progress(self.cfg, "abcdef1234567890", "running")
        closed_err = io.StringIO()
        closed_err.close()
        with patch.object(tasks.sys, "stderr", closed_err):
            tasks._emit_progress(self.cfg, "abcdef1234567890", "running")

        # Chenyu full flow updates remote_status in checkpoint and emits stderr progress + 30s heartbeat.
        plan = self.plan()
        spec = plan["spec"]
        replies = [
            {"code": 0, "data": {"run_order_id": "wfrun_mock"}},
            {"code": 0, "data": {"run_status": "queued"}},
            {"code": 0, "data": {"run_status": "running"}},
            {"code": 0, "data": {"run_status": "running"}},
            {"code": 0, "data": {"run_status": "succeeded", "settlement_status": "settled",
                                 "final_amount": .3, "outputs": {spec["output_key"]: ["fake"]}}},
        ]
        # Advance a virtual monotonic clock only on poll sleep so lock timeouts never skew ticks.
        virtual_now = [0.0]
        sleeps = iter([2.0, 35.0, 40.0])

        def fake_sleep(_seconds):
            virtual_now[0] = next(sleeps, virtual_now[0] + 5.0)

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                patch.object(config, "load_config", return_value=self.cfg), \
                patch.object(http, "api", side_effect=replies), \
                patch.object(tasks.time, "monotonic", side_effect=lambda: virtual_now[0]), \
                patch.object(tasks.time, "sleep", side_effect=fake_sleep), \
                patch.object(tasks, "deliver", side_effect=lambda cfg, r, url, wanted, key: tasks.public(
                    tasks.save(cfg, r, "delivered", artifact_path=str(wanted)))):
            code = h3.main(["gen", "--provider", "chenyu", "--prompt", TEXT,
                            "--out", self.out_rel, "--max-cny", "0.5", "--json"])
        self.assertEqual(code, 0, stdout.getvalue())
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["remote_status"], "succeeded")
        err_text = stderr.getvalue()
        self.assertIn("submitted (chenyu wfrun_mock)", err_text)
        self.assertIn("queued (0s)", err_text)
        self.assertIn("running (2s)", err_text)
        self.assertIn("running (35s)", err_text)
        self.assertIn("delivered (40s)", err_text)
        self.assertNotIn(ENV["CHENYU_API_KEY"], err_text)

        # RunningHub single fetches record queued(813) -> running(804) -> processing(empty) -> failed(805).
        rh_plan = batch.prepare(self.cfg, {"out": "rh.mp4", "prompt": TEXT}, "runninghub")
        rh_key = rh_plan["quote"]["task_key"]
        with tasks.task_lock(self.cfg, rh_key):
            rh_rec = tasks.reserve(self.cfg, rh_plan, "demo")
            tasks.save(self.cfg, rh_rec, "submitted", remote_task_id="rh-task-1")
        for reply, expected_status, expected_code in (
            ({"code": 813, "data": None}, "queued", 3),
            ({"code": 804, "data": None}, "running", 3),
            ({"code": 0, "data": []}, "processing", 3),
            ({"code": 805, "data": None}, "failed", 1),
        ):
            with patch.object(http, "api", return_value=reply):
                self.cli("jobs", "fetch", rh_key, code=expected_code)
            listed = self.cli("jobs", "list", "--provider", "runninghub")["items"]
            self.assertEqual(listed[0]["remote_status"], expected_status)

    def test_s2_path_boundaries_symlinks_and_protocol_whitelist(self):
        # 1. prompt_file: reject ~, abs, .., disallowed suffix, and symlinks (file & intermediate dir).
        valid_prompt = self.root / "shot.txt"
        valid_prompt.write_text(TEXT, encoding="utf-8")
        md_prompt = self.root / "shot.md"
        md_prompt.write_text(TEXT, encoding="utf-8")
        bad_suffix = self.root / "secret.env"
        bad_suffix.write_text(TEXT, encoding="utf-8")
        self.assertEqual(self.cli("preflight", "--prompt-file", "shot.txt", "--out", "ok1.mp4")["status"], "ready")
        self.assertEqual(self.cli("preflight", "--prompt-file", "shot.md", "--out", "ok2.mp4")["status"], "ready")
        for bad in ("~/shot.txt", str(valid_prompt), "../shot.txt", "..\\shot.txt", "C:\\shot.txt", "secret.env"):
            self.cli("preflight", "--prompt-file", bad, "--out", "ok.mp4", code=3)

        # 2. out & media & batch.json: reject ~, abs, .., and disallowed batch suffix.
        source = self.clip()
        for bad_out in ("~/clip.mp4", str(self.out), "../clip.mp4", "a/../../clip.mp4", "C:clip.mp4"):
            self.cli("preflight", "--prompt", TEXT, "--out", bad_out, code=3)
        for bad_media in ("~/source.mp4", str(source), "../source.mp4", "..\\source.mp4"):
            self.cli("preflight", "--provider", "runninghub", "--prompt", REF + " <Video 1>",
                     "--video", bad_media, "--out", "ok.mp4", code=3)
        self.write_batch({"out": "../escape.mp4"})
        self.cli("preflight", "--batch", "batch.json", code=3)
        self.write_batch({"out": "ok.mp4", "prompt_file": "../shot.txt"})
        self.cli("preflight", "--batch", "batch.json", code=3)
        for bad_batch in ("~/batch.json", str(self.file), "../batch.json", "shot.txt"):
            self.cli("preflight", "--batch", bad_batch, code=1)

        # 3. jobs resume/fetch --out & tampered checkpoint record["out"]: bounded to cfg.cwd, no symlinks.
        plan = self.plan()
        key = plan["quote"]["task_key"]
        with tasks.task_lock(self.cfg, key):
            rec = tasks.reserve(self.cfg, plan, None)
            tasks.save(self.cfg, rec, "submitted", remote_task_id="wfrun_s2")
        for bad_out in ("~/out.mp4", str(self.out), "../out.mp4"):
            self.cli("jobs", "fetch", key, "--out", bad_out, code=1)
        outside = self.root.parent / "outside-evil.mp4"
        with tasks.task_lock(self.cfg, key):
            rec = tasks.read(self.cfg, key)
            tasks.save(self.cfg, rec, "submitted", out=str(outside))
        with self.assertRaises(ValueError):
            tasks.deliver(self.cfg, tasks.read(self.cfg, key), "https://example.invalid/x.mp4", outside, "mock")
        self.assertFalse(outside.exists())

        # 4. --env-file, --data-dir, YC_H3_DATA_DIR, --from-json-file boundaries (default ~/.yc-h3-engine preserved).
        for bad_env in ("~/.yc-h3-engine/.env", str(self.root / ".env"), "../.env", "shot.txt"):
            with self.assertRaises(ValueError):
                config.load_config(cwd=self.root, env_file=bad_env, environ={})
        for bad_dir in ("~/.yc-h3-engine", str(self.data), "../state", "C:\\state"):
            with self.assertRaises(ValueError):
                config.load_config(cwd=self.root, data_dir=bad_dir, environ={})
            with self.assertRaises(ValueError):
                config.load_config(cwd=self.root, environ={"YC_H3_DATA_DIR": bad_dir})
        with patch.object(config, "default_data_dir", return_value=self.root / "default-home-dir"):
            cfg_default = config.load_config(cwd=self.root, environ={})
            self.assertEqual(cfg_default.data_dir, (self.root / "default-home-dir").resolve())
        for bad_json_path in ("~/secret.json", "../secret.json", "/etc/passwd", "/etc/hosts.json"):
            self.cli("init", "--from-json-file", bad_json_path, code=1)

        # 5. Symlink rejection across all path surfaces (POSIX).
        if os.name != "nt":
            ext_dir = self.root.parent / f"ext-{self.root.name}"
            ext_dir.mkdir(exist_ok=True)
            self.addCleanup(shutil.rmtree, ext_dir, True)
            ext_prompt = ext_dir / "p.txt"
            ext_prompt.write_text(TEXT, encoding="utf-8")
            ext_env = ext_dir / ".env"
            ext_env.write_text("CHENYU_API_KEY=ext\n", encoding="utf-8")

            sym_prompt = self.root / "sym.txt"
            sym_prompt.symlink_to(ext_prompt)
            self.cli("preflight", "--prompt-file", "sym.txt", "--out", "ok.mp4", code=3)

            sym_dir = self.root / "symdir"
            sym_dir.symlink_to(ext_dir)
            self.cli("preflight", "--prompt-file", "symdir/p.txt", "--out", "ok.mp4", code=3)
            self.cli("preflight", "--prompt", TEXT, "--out", "symdir/evil.mp4", code=3)
            self.cli("jobs", "fetch", key, "--out", "symdir/evil.mp4", code=1)

            sym_out = self.root / "sym.mp4"
            sym_out.symlink_to(ext_dir / "target.mp4")
            self.cli("preflight", "--prompt", TEXT, "--out", "sym.mp4", code=3)

            sym_vid = self.root / "symvid.mp4"
            sym_vid.symlink_to(source)
            self.cli("preflight", "--provider", "runninghub", "--prompt", REF + " <Video 1>",
                     "--video", "symvid.mp4", "--out", "ok.mp4", code=3)

            sym_batch = self.root / "symbatch.json"
            sym_batch.symlink_to(self.file)
            self.cli("preflight", "--batch", "symbatch.json", code=1)

            sym_env = self.root / "sym.env"
            sym_env.symlink_to(ext_env)
            with self.assertRaises(ValueError):
                config.load_config(cwd=self.root, env_file="sym.env", environ={})
            with self.assertRaises(ValueError):
                config.load_config(cwd=self.root, data_dir="symdir", environ={})
            with patch.object(config, "default_data_dir", return_value=sym_dir):
                with self.assertRaises(ValueError):
                    config.load_config(cwd=self.root, environ={})

        # 6. video_common.last_frame includes -protocol_whitelist file,pipe.
        captured = {}
        def fake_ffmpeg(cmd_args, **kwargs):
            captured["args"] = cmd_args
            Path(cmd_args[-1]).write_bytes(b"PNG")
        with patch.object(video, "default_ffmpeg", side_effect=fake_ffmpeg):
            out_png = video.last_frame(source, 22)
        self.assertTrue(Path(out_png).is_file())
        self.assertIn("-protocol_whitelist", captured["args"])
        idx = captured["args"].index("-protocol_whitelist")
        self.assertEqual(captured["args"][idx + 1], "file,pipe")

        # 7. Concurrent mkdir_safe on the same new nested directory must not fail with FileExistsError.
        import threading
        from concurrent.futures import ThreadPoolExecutor
        barrier = threading.Barrier(4)
        shared_dir = self.root / "concurrent_clips" / "sub"
        def make_shared(_i):
            barrier.wait(timeout=5)
            return fsutil.mkdir_safe(self.root, shared_dir, label="输出目录")
        with ThreadPoolExecutor(max_workers=4) as pool:
            created = list(pool.map(make_shared, range(4)))
        self.assertTrue(all(p == shared_dir for p in created))
        self.assertTrue(shared_dir.is_dir())

        # 8. Windows trailing space/dot & leading whitespace bypass variants and YC_H3_DATA_DIR trimming.
        for tricky in ("sub/.. ", ". ", "sub/.. .", " ../a", "a/ ../b", "...", "a./clip.mp4", "clip.mp4 "):
            with self.assertRaises(ValueError, msg=tricky):
                fsutil.resolve_relative_subpath(self.root, tricky, label="测试路径")
        with self.assertRaises(ValueError):
            fsutil.resolve_relative_subpath(self.root, ".", label="测试路径")
        cfg_ws = config.load_config(cwd=self.root, environ={"YC_H3_DATA_DIR": "  trimmed-state  "})
        self.assertEqual(cfg_ws.data_dir, (self.root / "trimmed-state").resolve())
        with self.assertRaises(ValueError):
            tasks.managed_output_path(self.root, None)
        with self.assertRaises(ValueError):
            tasks.managed_output_path(self.root, 123)

        # 9. ensure_real_subpath / managed_output_path reject in-dir symlinks, .., and un-resolved aliases.
        if os.name != "nt":
            realdir = self.root / "realdir"
            realdir.mkdir()
            in_sym = self.root / "in_symdir"
            in_sym.symlink_to(realdir)
            for bypass in (
                f"{self.root.parent}/sibling/../{self.root.name}/in_symdir/clip.mp4",
                f"{self.root}/nonexistent/../in_symdir/clip.mp4",
                "nonexistent/../in_symdir/clip.mp4",
                str(in_sym / "clip.mp4"),
            ):
                with self.assertRaises(ValueError, msg=bypass):
                    fsutil.ensure_real_subpath(self.root, bypass)
                with self.assertRaises(ValueError, msg=bypass):
                    tasks.managed_output_path(self.root, bypass)
            if str(self.root).startswith("/private/tmp/"):
                unres_alias = "/tmp/" + str(self.root)[len("/private/tmp/"):] + "/in_symdir/clip.mp4"
                with self.assertRaises(ValueError):
                    fsutil.ensure_real_subpath(self.root, unres_alias)
                with self.assertRaises(ValueError):
                    tasks.managed_output_path(self.root, unres_alias)
            # read_env_file rejects directory and symlink cleanly.
            env_dir = self.root / "dir.env"
            env_dir.mkdir()
            with self.assertRaises(ValueError):
                config.read_env_file(env_dir)
            # tasks.delivered with base rejects tampered external artifact_path.
            ext_mp4 = ext_dir / "tampered.mp4"
            ext_mp4.write_bytes(b"mp4")
            self.assertFalse(tasks.delivered({"state": "delivered", "artifact_path": str(ext_mp4)}, base=self.root))
