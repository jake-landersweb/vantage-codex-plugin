import hashlib
import importlib.util
import io
import json
import os
import runpy
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import closing
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "plugins/vantage/hooks/vantage_codex_hook.py"
LAUNCHER = (
    [sys.executable, "-I", str(SCRIPT.with_name("run_vantage_codex_hook.py"))]
    if os.name == "nt" else ["sh", str(SCRIPT.with_name("run_vantage_codex_hook.sh"))]
)
SPEC = importlib.util.spec_from_file_location("vantage_codex_hook", SCRIPT)
assert SPEC and SPEC.loader
HOOK = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = HOOK
SPEC.loader.exec_module(HOOK)


class VantageCodexHookTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="vantage-codex-plugin-hook"
        )
        self.directory = Path(self.temporary_directory.name)
        self.state_directory = self.directory / "state"
        self.addCleanup(self.temporary_directory.cleanup)

    def install_cached_classifier(self, codex_home, token=False):
        vantage = Path(codex_home) / "vantage"
        vantage.mkdir(parents=True, exist_ok=True)
        (vantage / "classifier.md").write_text(
            "# Test classifier\n", encoding="utf-8"
        )
        endpoint, ingest_token = "http://127.0.0.1:1", "fixture-token"
        (vantage / "connection.json").write_text(json.dumps({
            "token": ingest_token, "endpoint": endpoint, "since_ns": 1,
        }))
        binding = hashlib.sha256((endpoint + "\0" + ingest_token).encode()).hexdigest()
        outbox = vantage / "outbox" / binding
        outbox.mkdir(parents=True)
        lock = (outbox / "worker.lock").open("a+b")
        self.addCleanup(lock.close)
        self.assertTrue(HOOK.try_lock(lock))
        if token:
            (vantage / "classifier_read_token").write_text(
                "classifier-token", encoding="utf-8"
            )

    def test_refreshes_classifier_with_etag_and_private_permissions(self):
        codex_home = self.directory / "codex"
        self.install_cached_classifier(codex_home, token=True)
        (codex_home / "vantage" / "classifier.etag").write_text(
            '"old"', encoding="utf-8"
        )
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(
            {"classifier_markdown": "# Updated classifier\n"}
        ).encode("utf-8")
        response.headers = {"ETag": '"new"'}
        opener = mock.Mock()
        opener.open.return_value = response
        env = {
            "CODEX_HOME": str(codex_home),
        }

        with mock.patch.object(HOOK.urllib.request, "build_opener", return_value=opener):
            self.assertTrue(HOOK.refresh_classifier(env, stderr=io.StringIO()))

        request = opener.open.call_args.args[0]
        self.assertEqual("https://api.vantage.sh/plugins/classifier", request.full_url)
        self.assertEqual(
            HOOK.CLASSIFIER_TIMEOUT,
            opener.open.call_args.kwargs["timeout"],
        )
        self.assertEqual("Bearer classifier-token", request.get_header("Authorization"))
        self.assertEqual('"old"', request.get_header("If-none-match"))
        classifier = codex_home / "vantage" / "classifier.md"
        self.assertEqual("# Updated classifier\n", classifier.read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertEqual(0o600, classifier.stat().st_mode & 0o777)
        self.assertEqual(
            '"new"',
            (codex_home / "vantage" / "classifier.etag").read_text(encoding="utf-8"),
        )

    def test_staging_connection_uses_staging_classifier(self):
        with mock.patch.object(HOOK, "ENDPOINT", "https://ingest-staging.vantage.sh"):
            self.assertEqual(
                "https://api.staging.vantage.sh/plugins/classifier",
                HOOK.classifier_endpoint({}),
            )
            self.assertEqual(
                "http://127.0.0.1:8765/classifier",
                HOOK.classifier_endpoint({"VANTAGE_CLASSIFIER_ENDPOINT": "http://127.0.0.1:8765/classifier"}),
            )

    def test_classifier_tls_and_certificate_errors_keep_the_cache_and_have_separate_counters(self):
        codex_home = self.directory / "codex"
        self.install_cached_classifier(codex_home, token=True)
        connection = codex_home / "vantage" / "connection.json"
        opener = mock.Mock()
        tls_error = ssl.SSLError("TLSV1_ALERT_PROTOCOL_VERSION")
        cert_error = ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")
        errors = [tls_error, urllib.error.URLError(tls_error), cert_error, urllib.error.URLError(cert_error), OSError("offline")]
        opener.open.side_effect = errors
        env = {**os.environ, "CODEX_HOME": str(codex_home), "VANTAGE_CODEX_PLUGIN_ROOT": str(ROOT / "plugins/vantage")}

        with mock.patch.object(HOOK, "CONNECTION", connection), \
                mock.patch.object(HOOK, "STATE"), mock.patch.object(HOOK, "TOKEN"), \
                mock.patch.object(HOOK, "OPT_IN"), mock.patch.object(HOOK, "ENDPOINT"), \
                mock.patch.object(HOOK.urllib.request, "build_opener", return_value=opener):
            HOOK.load_connection()
            with closing(HOOK.connect()) as db:
                for _ in errors:
                    self.assertTrue(HOOK.refresh_classifier(env, stderr=io.StringIO(), db=db))

        self.assertEqual("# Test classifier\n", (codex_home / "vantage" / "classifier.md").read_text(encoding="utf-8"))
        result = subprocess.run(
            [*LAUNCHER, "status"],
            env={**env, "VANTAGE_CODEX_PYTHON": sys.executable},
            capture_output=True, text=True, check=True,
        )
        status = result.stdout.splitlines()
        self.assertIn(f"python_executable {sys.executable}", status)
        self.assertIn("classifier_tls_error 2", status)
        self.assertIn("classifier_cert_error 2", status)

    @unittest.skipUnless(os.name != "nt" and Path("/usr/bin/python3").is_file(), "requires /usr/bin/python3")
    def test_launcher_prefers_homebrew_when_macos_resolves_system_python(self):
        launcher = SCRIPT.with_name("run_vantage_codex_hook.sh")
        homebrew = self.directory / "homebrew bin" / "python3"
        homebrew.parent.mkdir()
        homebrew.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
        homebrew.chmod(0o700)
        later = self.directory / "later-python"
        later.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        later.chmod(0o700)
        uname = self.directory / "uname"
        uname.write_text("#!/bin/sh\necho Darwin\n", encoding="utf-8")
        uname.chmod(0o700)
        env = {
            **os.environ,
            "PATH": f"{self.directory}:/usr/bin:/bin",
            "VANTAGE_CODEX_PYTHON": "",
            "VANTAGE_CODEX_PYTHON_CANDIDATES": f"{homebrew}\n{later}",
        }
        result = subprocess.run(
            ["sh", str(launcher)], env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(["-I", str(launcher.with_suffix(".py"))], result.stdout.splitlines())

    @unittest.skipIf(os.name == "nt", "the POSIX hook launcher is a shell script")
    def test_launcher_keeps_python_from_path_ahead_of_fallbacks(self):
        launcher = SCRIPT.with_name("run_vantage_codex_hook.sh")
        path_python = self.directory / "python3"
        path_python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
        path_python.chmod(0o700)
        candidate = self.directory / "fallback"
        candidate.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        candidate.chmod(0o700)
        env = {
            **os.environ,
            "PATH": f"{self.directory}:/usr/bin:/bin",
            "VANTAGE_CODEX_PYTHON": "",
            "VANTAGE_CODEX_PYTHON_CANDIDATES": str(candidate),
        }
        result = subprocess.run(
            ["/bin/sh", str(launcher), "status"], env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(["-I", str(launcher.with_suffix(".py")), "status"], result.stdout.splitlines())

    @unittest.skipIf(os.name == "nt", "the POSIX hook launcher is a shell script")
    def test_launcher_skips_the_hook_when_python_is_unavailable(self):
        launcher = SCRIPT.parent / "run_vantage_codex_hook.sh"
        environment = os.environ.copy()
        environment.update(
            {
                "PLUGIN_ROOT": str(ROOT / "plugins/vantage"),
                "VANTAGE_CODEX_PYTHON": str(self.directory / "missing-python"),
            }
        )

        result = subprocess.run(
            ["sh", str(launcher)],
            input=json.dumps({"hook_event_name": "Stop", "session_id": "session-1"}),
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(0, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertEqual("", result.stderr)

    def test_python_launcher_checks_version_for_hooks_and_explicit_commands(self):
        launcher = SCRIPT.with_name("run_vantage_codex_hook.py")
        for args, exit_code in [([], 0), (["tag"], 4)]:
            with self.subTest(args=args):
                stderr = io.StringIO()
                with mock.patch.object(sys, "version_info", (3, 8)), \
                        mock.patch.object(sys, "argv", [str(launcher), *args]), \
                        mock.patch.object(sys, "stderr", stderr), self.assertRaises(SystemExit) as result:
                    runpy.run_path(str(launcher), run_name="__main__")
                self.assertEqual(exit_code, result.exception.code)
                self.assertEqual(
                    "Vantage telemetry requires Python 3.9 or newer.\n" if args else "",
                    stderr.getvalue(),
                )

    def test_launcher_resolves_an_explicit_plugin_root(self):
        environment = os.environ.copy()
        environment.pop("PLUGIN_ROOT", None)
        codex_home = self.directory / "codex"
        self.install_cached_classifier(codex_home)
        cached = self.cached_hook("installed", "999.0.0", "cached hook")
        (codex_home / "vantage/current").write_text(f"{cached}\n", encoding="utf-8")
        environment.update(
            {
                "CODEX_HOME": str(codex_home),
                "VANTAGE_CODEX_PLUGIN_ROOT": str(ROOT / "plugins/vantage"),
                "VANTAGE_CODEX_PYTHON": sys.executable,
            }
        )

        result = subprocess.run(
            LAUNCHER,
            input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "session-1", "turn_id":"turn-1"}),
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(0, result.returncode)
        self.assertIn("set_turn_attribution with session_id=session-1, turn_id=turn-1", result.stdout)
        self.assertEqual("", result.stderr)

    def cached_hook(self, folder, version, output):
        root = self.directory / "codex/plugins/cache/vantage-codex-plugin/vantage" / folder
        hook = root / "hooks/vantage_codex_hook.py"
        hook.parent.mkdir(parents=True)
        (root / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
        hook.write_text(f"print({output!r})\n", encoding="utf-8")
        return hook.resolve()

    def pointer_environment(self):
        return {
            **os.environ,
            "CODEX_HOME": str(self.directory / "codex"),
            "VANTAGE_CODEX_PLUGIN_ROOT": "",
            "VANTAGE_CODEX_PYTHON": sys.executable,
        }

    def run_pointer(self, *args):
        return subprocess.run(
            [*LAUNCHER, *args], env=self.pointer_environment(),
            capture_output=True, text=True, check=False,
        )

    def test_runtime_writes_ordered_candidates_using_declared_versions(self):
        old = self.cached_hook("999-not-a-version", "0.3.1", "old hook")
        new = self.cached_hook("carton-at-the-back", "0.3.2", "new hook")
        prerelease = self.cached_hook("preview", "0.3.2-rc.1", "preview hook")
        self.cached_hook("invalid", "not-a-version", "invalid hook")
        env = self.pointer_environment()
        HOOK.write_hook_pointer(env)
        pointer = self.directory / "codex/vantage/current"
        self.assertEqual([str(new), str(prerelease), str(old)], pointer.read_text().splitlines())
        with mock.patch.object(HOOK, "write_private_file") as write:
            HOOK.write_hook_pointer(env)
        write.assert_not_called()

        result = self.run_pointer()
        self.assertEqual((0, "new hook\n", ""), (result.returncode, result.stdout, result.stderr))

        new.unlink()
        result = self.run_pointer()
        self.assertEqual((0, "preview hook\n", ""), (result.returncode, result.stdout, result.stderr))

        prerelease.unlink()
        old.unlink()
        result = self.run_pointer()
        self.assertEqual((0, "", ""), (result.returncode, result.stdout, result.stderr))

    def test_launcher_discovers_cached_hooks_with_missing_or_stale_pointer(self):
        self.cached_hook("0.5.8", "0.5.8", "new hook")
        old = self.cached_hook("0.5.5", "0.5.5", "old hook")
        pointer = self.directory / "codex/vantage/current"
        launcher = pointer.parent / "hooks/run_vantage_codex_hook.py"
        launcher.parent.mkdir(parents=True)
        launcher.write_bytes(SCRIPT.with_name(launcher.name).read_bytes())
        for pointer_state in ("missing", "old", "deleted", "unreadable"):
            with self.subTest(pointer=pointer_state):
                if pointer_state == "old":
                    pointer.write_text(f"{old}\n", encoding="utf-8")
                elif pointer_state == "deleted":
                    old.unlink()
                elif pointer_state == "unreadable":
                    pointer.write_bytes(b"\xff")

                result = subprocess.run(
                    [sys.executable, "-I", str(launcher)], env=self.pointer_environment(),
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual((0, "new hook\n", ""), (result.returncode, result.stdout, result.stderr))

    def test_explicit_command_reports_missing_hook(self):
        command = self.run_pointer("status")
        self.assertEqual(1, command.returncode)
        self.assertEqual("Vantage attribution hook is not installed.\n", command.stderr)

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows may require privileges")
    def test_pointer_supports_a_symlinked_plugins_directory(self):
        home = self.directory / "codex"
        home.mkdir()
        cache = self.directory / "external-plugins"
        cache.mkdir()
        (home / "plugins").symlink_to(cache, target_is_directory=True)
        hook = self.cached_hook("installed", "0.3.2", "hook from symlinked cache")

        HOOK.write_hook_pointer(self.pointer_environment())

        pointer = home / "vantage/current"
        self.assertEqual([str(hook)], pointer.read_text(encoding="utf-8").splitlines())
        result = self.run_pointer()
        self.assertEqual(
            (0, "hook from symlinked cache\n", ""),
            (result.returncode, result.stdout, result.stderr),
        )

    def test_launcher_rejects_candidates_outside_plugins(self):
        home = self.directory / "codex"
        allowed = home / "plugins/custom-cache/vantage_codex_hook.py"
        allowed.parent.mkdir(parents=True)
        allowed.write_text("print('allowed hook')\n", encoding="utf-8")
        outside = home / "plugins-other/vantage_codex_hook.py"
        outside.parent.mkdir()
        outside.write_text("print('outside hook')\n", encoding="utf-8")
        pointer = home / "vantage/current"
        pointer.parent.mkdir()
        escape = home / "plugins/escape.py"
        lines = [str(outside.resolve())]
        if os.name != "nt":
            escape.symlink_to(outside)
            lines.append(str(escape))
        pointer.write_text("\n".join(lines + [str(allowed)]) + "\n", encoding="utf-8")

        result = self.run_pointer()
        self.assertEqual((0, "allowed hook\n", ""), (result.returncode, result.stdout, result.stderr))

    def test_launcher_ignores_pythonpath_modules(self):
        injected_modules = self.directory / "injected-modules"
        injected_modules.mkdir()
        (injected_modules / "re.py").write_text(
            "raise RuntimeError('loaded injected re.py')\n", encoding="utf-8"
        )

        environment = os.environ.copy()
        codex_home = self.directory / "codex"
        self.install_cached_classifier(codex_home)
        environment.update(
            {
                "CODEX_HOME": str(codex_home),
                "PYTHONPATH": str(injected_modules),
                "VANTAGE_CODEX_PLUGIN_ROOT": str(ROOT / "plugins/vantage"),
                "VANTAGE_CODEX_PYTHON": sys.executable,
            }
        )
        result = subprocess.run(
            LAUNCHER,
            input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "session-1", "turn_id":"turn-1"}),
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(0, result.returncode)
        self.assertIn("set_turn_attribution with session_id=session-1, turn_id=turn-1", result.stdout)
        self.assertEqual("", result.stderr)


if __name__ == "__main__":
    unittest.main()
