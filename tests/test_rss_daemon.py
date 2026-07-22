import os
import plistlib
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import rss_daemon


TASK_NAMESPACE = {"task": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class WindowsStartupTests(unittest.TestCase):
    def test_boot_task_has_system_boot_and_login_recovery(self) -> None:
        root = ET.fromstring(rss_daemon.windows_boot_task_xml())

        self.assertEqual(root.findtext("task:Principals/task:Principal/task:UserId", namespaces=TASK_NAMESPACE), "S-1-5-18")
        self.assertEqual(
            root.findtext("task:Principals/task:Principal/task:LogonType", namespaces=TASK_NAMESPACE),
            "ServiceAccount",
        )
        self.assertEqual(root.findtext("task:Triggers/task:BootTrigger/task:Delay", namespaces=TASK_NAMESPACE), "PT1M")
        self.assertEqual(root.findtext("task:Triggers/task:LogonTrigger/task:Delay", namespaces=TASK_NAMESPACE), "PT30S")
        self.assertEqual(
            root.findtext("task:Settings/task:MultipleInstancesPolicy", namespaces=TASK_NAMESPACE),
            "IgnoreNew",
        )
        self.assertEqual(root.findtext("task:Settings/task:RestartOnFailure/task:Count", namespaces=TASK_NAMESPACE), "3")
        self.assertIn(
            "--managed-watch",
            root.findtext("task:Actions/task:Exec/task:Arguments", namespaces=TASK_NAMESPACE) or "",
        )

    def test_logon_task_targets_user_and_runs_on_battery(self) -> None:
        sid = "S-1-5-21-123-456-789-1001"
        root = ET.fromstring(rss_daemon.windows_logon_task_xml(sid))

        self.assertEqual(root.findtext("task:Triggers/task:LogonTrigger/task:UserId", namespaces=TASK_NAMESPACE), sid)
        self.assertEqual(root.findtext("task:Principals/task:Principal/task:UserId", namespaces=TASK_NAMESPACE), sid)
        self.assertEqual(
            root.findtext("task:Principals/task:Principal/task:LogonType", namespaces=TASK_NAMESPACE),
            "InteractiveToken",
        )
        self.assertEqual(
            root.findtext("task:Settings/task:DisallowStartIfOnBatteries", namespaces=TASK_NAMESPACE),
            "false",
        )
        self.assertEqual(root.findtext("task:Settings/task:StopIfGoingOnBatteries", namespaces=TASK_NAMESPACE), "false")

    def test_successful_registration_starts_task_immediately(self) -> None:
        created = subprocess.CompletedProcess(["schtasks"], 0, stdout="created\n", stderr="")
        started = subprocess.CompletedProcess(["schtasks"], 0, stdout="started\n", stderr="")
        with patch.object(rss_daemon.subprocess, "run", return_value=started) as run:
            result = rss_daemon.start_installed_windows_task(created)

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "created\nstarted")
        run.assert_called_once_with(
            ["schtasks", "/Run", "/TN", rss_daemon.TASK_NAME],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_current_user_sid_is_parsed_from_whoami_csv(self) -> None:
        output = '"DESKTOP\\user","S-1-5-21-123-456-789-1001"\n'
        completed = subprocess.CompletedProcess(["whoami"], 0, stdout=output, stderr="")
        with patch.object(rss_daemon.subprocess, "run", return_value=completed):
            self.assertEqual(rss_daemon.windows_current_user_sid(), "S-1-5-21-123-456-789-1001")

    def test_windows_pid_check_requires_an_exact_csv_pid(self) -> None:
        output = '"python.exe","3123","Console","1","10,000 K"\n'
        completed = subprocess.CompletedProcess(["tasklist"], 0, stdout=output, stderr="")
        with patch.object(rss_daemon.os, "name", "nt"), patch.object(
            rss_daemon.subprocess, "run", return_value=completed
        ):
            self.assertFalse(rss_daemon.is_pid_running(123))
            self.assertTrue(rss_daemon.is_pid_running(3123))


class MacStartupTests(unittest.TestCase):
    def test_init_env_uses_owner_only_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / ".env"
            self.assertTrue(rss_daemon.init_env_file(env_path))
            self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)
            self.assertFalse(rss_daemon.init_env_file(env_path))

    def test_launch_agent_install_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            plist_path = Path(temp_dir) / "Library" / "LaunchAgents" / "watcher.plist"
            calls: list[list[str]] = []

            def fake_run(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            with patch.object(rss_daemon, "LAUNCH_AGENT_PATH", plist_path), patch.object(
                rss_daemon.subprocess, "run", side_effect=fake_run
            ):
                result = rss_daemon.install_startup_task()
                launch_agent = plistlib.loads(plist_path.read_bytes())
                self.assertEqual(result.returncode, 0)
                self.assertEqual(launch_agent["Label"], rss_daemon.LAUNCH_AGENT_LABEL)
                self.assertEqual(launch_agent["ProgramArguments"][-1], "--managed-watch")
                self.assertEqual(launch_agent["KeepAlive"], {"SuccessfulExit": False})
                self.assertEqual(calls[-1][:3], ["launchctl", "bootstrap", f"gui/{os.getuid()}"])
                self.assertTrue(rss_daemon.task_installed())

                result = rss_daemon.uninstall_startup_task()
                self.assertEqual(result.returncode, 0)
                self.assertFalse(plist_path.exists())


if __name__ == "__main__":
    unittest.main()
