#!/usr/bin/env python3
"""Background runner and startup helpers for the RSS watcher."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

try:
    import ssl  # Validate the interpreter before importing network-dependent modules.
    import rss_watcher
except ImportError as exc:
    if sys.platform == "darwin" and any(marker in str(exc) for marker in ("_ssl", "libssl", "libcrypto")):
        raise SystemExit(
            "This Python installation cannot load SSL. Its OpenSSL library is missing or incompatible.\n"
            "Run the daemon with the working Homebrew interpreter instead:\n"
            "  /opt/homebrew/bin/python3 rss_daemon.py <command>\n"
            "If a startup service was installed with the broken interpreter, reinstall it using that command."
        ) from None
    raise

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "rss_config.json"
ENV_PATH = ROOT / ".env"
LOG_PATH = ROOT / "rss_watcher.log"
PID_PATH = ROOT / "rss_daemon.pid"
STOP_PATH = ROOT / "rss_daemon.stop"
TASK_NAME = "RSS-Notion-Watcher"
LAUNCH_AGENT_LABEL = "com.rss-notion.watcher"
LAUNCH_AGENT_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"

DEFAULT_CONFIG: dict[str, Any] = {
    "notion_token": "",
    "notion_database_id": "",
    "notion_data_source_id": "",
    "notion_data_source_name": "",
    "notion_database_name": rss_watcher.DEFAULT_DATABASE_NAME,
    "notion_request_retries": rss_watcher.DEFAULT_NOTION_REQUEST_RETRIES,
    "notion_retry_delay_seconds": rss_watcher.DEFAULT_NOTION_RETRY_DELAY_SECONDS,
    "rss_url": rss_watcher.DEFAULT_RSS_URL,
    "rss_source_name": rss_watcher.DEFAULT_SOURCE_NAME,
    "rss_user_agent": "",
    "rss_fetch_retries": rss_watcher.DEFAULT_FETCH_RETRIES,
    "rss_fetch_retry_delay_seconds": rss_watcher.DEFAULT_FETCH_RETRY_DELAY_SECONDS,
    "interval_minutes": 60,
    "seen_state_path": "",
    "seen_state_max_items": rss_watcher.DEFAULT_SEEN_STATE_MAX_ITEMS,
    "bootstrap_seen": "1",
    "log_max_bytes": 1_000_000,
    "log_backup_count": 3,
}

ENV_OVERRIDES = {
    "notion_token": "NOTION_TOKEN",
    "notion_database_id": "NOTION_DATABASE_ID",
    "notion_data_source_id": "NOTION_DATA_SOURCE_ID",
    "notion_data_source_name": "NOTION_DATA_SOURCE_NAME",
    "notion_database_name": "NOTION_DATABASE_NAME",
    "notion_request_retries": "NOTION_REQUEST_RETRIES",
    "notion_retry_delay_seconds": "NOTION_RETRY_DELAY_SECONDS",
    "rss_url": "RSS_URL",
    "rss_source_name": "RSS_SOURCE_NAME",
    "rss_user_agent": "RSS_USER_AGENT",
    "rss_fetch_retries": "RSS_FETCH_RETRIES",
    "rss_fetch_retry_delay_seconds": "RSS_FETCH_RETRY_DELAY_SECONDS",
    "interval_minutes": "RSS_INTERVAL_MINUTES",
    "seen_state_path": "RSS_SEEN_STATE_PATH",
    "seen_state_max_items": "RSS_SEEN_STATE_MAX_ITEMS",
    "bootstrap_seen": "RSS_BOOTSTRAP_SEEN",
    "log_max_bytes": "RSS_LOG_MAX_BYTES",
    "log_backup_count": "RSS_LOG_BACKUP_COUNT",
}

ENV_TEMPLATE = """# Local RSS-to-Notion settings. This file is ignored by git.
NOTION_TOKEN=
NOTION_DATABASE_ID=
NOTION_DATA_SOURCE_ID=
NOTION_DATA_SOURCE_NAME=
NOTION_DATABASE_NAME=RSS Feeds
NOTION_REQUEST_RETRIES=3
NOTION_RETRY_DELAY_SECONDS=2
RSS_URL=https://eprint.iacr.org/rss/rss.xml?format=nonstandard
RSS_SOURCE_NAME=IACR ePrint
RSS_USER_AGENT=
RSS_FETCH_RETRIES=3
RSS_FETCH_RETRY_DELAY_SECONDS=5
RSS_INTERVAL_MINUTES=60
RSS_SEEN_STATE_PATH=
RSS_SEEN_STATE_MAX_ITEMS=10000
RSS_BOOTSTRAP_SEEN=1
RSS_LOG_MAX_BYTES=1000000
RSS_LOG_BACKUP_COUNT=3
"""


def normalize_config(config: dict[str, Any]) -> dict[str, Any]:
    normalized = DEFAULT_CONFIG | {key: config.get(key, value) for key, value in DEFAULT_CONFIG.items()}
    integer_defaults = {
        "interval_minutes": 60,
        "notion_request_retries": rss_watcher.DEFAULT_NOTION_REQUEST_RETRIES,
        "notion_retry_delay_seconds": rss_watcher.DEFAULT_NOTION_RETRY_DELAY_SECONDS,
        "seen_state_max_items": rss_watcher.DEFAULT_SEEN_STATE_MAX_ITEMS,
        "rss_fetch_retries": rss_watcher.DEFAULT_FETCH_RETRIES,
        "rss_fetch_retry_delay_seconds": rss_watcher.DEFAULT_FETCH_RETRY_DELAY_SECONDS,
        "log_max_bytes": 1_000_000,
        "log_backup_count": 3,
    }
    minimums = {
        "notion_retry_delay_seconds": 0,
        "rss_fetch_retry_delay_seconds": 0,
    }
    for key, default in integer_defaults.items():
        try:
            raw_value = normalized.get(key)
            if raw_value is None or raw_value == "":
                raw_value = default
            normalized[key] = max(minimums.get(key, 1), int(raw_value))
        except (TypeError, ValueError):
            normalized[key] = default
    for key in DEFAULT_CONFIG:
        if key not in integer_defaults:
            normalized[key] = str(normalized.get(key, "")).strip()
    return normalized


def parse_env_file(path: Path = ENV_PATH) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key.strip()] = value
    return values


def apply_env_values(config: dict[str, Any], values: dict[str, str]) -> None:
    for key, env_name in ENV_OVERRIDES.items():
        value = values.get(env_name)
        if value:
            config[key] = value


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    config = DEFAULT_CONFIG.copy()
    if path.exists():
        with path.open("r", encoding="utf-8") as file:
            saved = json.load(file)
        if not isinstance(saved, dict):
            raise RuntimeError(f"{path} must contain a JSON object.")
        config.update(saved)
    apply_env_values(config, parse_env_file())
    apply_env_values(config, os.environ)
    return normalize_config(config)


def save_config(config: dict[str, Any], path: Path = CONFIG_PATH) -> None:
    normalized = normalize_config(config)
    path.write_text(json.dumps(normalized, indent=2) + "\n", encoding="utf-8")


def init_env_file(path: Path = ENV_PATH) -> bool:
    created = not path.exists()
    if created:
        path.write_text(ENV_TEMPLATE, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)
    return created


@contextmanager
def watcher_environment(config: dict[str, Any]):
    mapping = {
        "NOTION_TOKEN": config["notion_token"],
        "NOTION_DATABASE_ID": config["notion_database_id"],
        "NOTION_DATA_SOURCE_ID": config["notion_data_source_id"],
        "NOTION_DATA_SOURCE_NAME": config["notion_data_source_name"],
        "NOTION_DATABASE_NAME": config["notion_database_name"],
        "NOTION_REQUEST_RETRIES": str(config["notion_request_retries"]),
        "NOTION_RETRY_DELAY_SECONDS": str(config["notion_retry_delay_seconds"]),
        "RSS_URL": config["rss_url"],
        "RSS_SOURCE_NAME": config["rss_source_name"],
        "RSS_USER_AGENT": config["rss_user_agent"],
        "RSS_FETCH_RETRIES": str(config["rss_fetch_retries"]),
        "RSS_FETCH_RETRY_DELAY_SECONDS": str(config["rss_fetch_retry_delay_seconds"]),
        "RSS_SEEN_STATE_PATH": config["seen_state_path"],
        "RSS_SEEN_STATE_MAX_ITEMS": str(config["seen_state_max_items"]),
        "RSS_BOOTSTRAP_SEEN": config["bootstrap_seen"],
    }
    previous = {key: os.environ.get(key) for key in mapping}
    try:
        for key, value in mapping.items():
            if value:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def run_once(config: dict[str, Any] | None = None, item_limit: int | None = None) -> dict[str, Any]:
    config = load_config() if config is None else normalize_config(config)
    if not config["notion_token"]:
        raise RuntimeError("Missing Notion token. Save it in the wrapper or set NOTION_TOKEN.")
    if not config["rss_url"]:
        raise RuntimeError("Missing RSS URL.")

    with watcher_environment(config):
        token = config["notion_token"]
        all_items = rss_watcher.parse_rss(rss_watcher.fetch_text(config["rss_url"]))
        items = all_items
        if item_limit is not None:
            items = items[:item_limit]
        result = rss_watcher.create_new_items(
            config["notion_database_id"] or None,
            token,
            items,
            config["rss_source_name"],
            seen_items=all_items,
            database_name=config["notion_database_name"],
            data_source_id=config["notion_data_source_id"] or None,
            data_source_name_value=config["notion_data_source_name"] or None,
        )
        return {
            "rss_url": config["rss_url"],
            "database_id": config["notion_database_id"],
            "data_source_id": config["notion_data_source_id"],
            "processed": result.processed,
            "created": result.created,
            "skipped_existing": result.skipped_existing,
            "skipped_seen": result.skipped_seen,
            "bootstrapped_seen": result.bootstrapped_seen,
        }


def setup_logging(config: dict[str, Any] | None = None) -> logging.Logger:
    config = load_config() if config is None else normalize_config(config)
    logger = logging.getLogger("rss_daemon")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = RotatingFileHandler(
            LOG_PATH,
            maxBytes=int(config["log_max_bytes"]),
            backupCount=int(config["log_backup_count"]),
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    return logger


def read_pid() -> int | None:
    try:
        return int(PID_PATH.read_text(encoding="utf-8").strip())
    except (FileNotFoundError, ValueError):
        return None


def is_pid_running(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        for row in csv.reader(result.stdout.splitlines()):
            if len(row) >= 2 and row[1].strip() == str(pid):
                return True
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def sleep_until_next_run(seconds: int) -> bool:
    end_time = time.monotonic() + seconds
    while time.monotonic() < end_time:
        if STOP_PATH.exists():
            return False
        time.sleep(min(5, max(0, end_time - time.monotonic())))
    return not STOP_PATH.exists()


def watch_forever() -> None:
    config = load_config()
    logger = setup_logging(config)
    STOP_PATH.unlink(missing_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    logger.info("RSS watcher background service started.")
    try:
        while not STOP_PATH.exists():
            config = load_config()
            try:
                result = run_once(config)
                logger.info(
                    "Run complete: processed=%s created=%s skipped_existing=%s skipped_seen=%s bootstrapped_seen=%s",
                    result["processed"],
                    result["created"],
                    result["skipped_existing"],
                    result["skipped_seen"],
                    result["bootstrapped_seen"],
                )
            except rss_watcher.TransientRSSFetchError as exc:
                logger.warning("Run skipped after transient RSS fetch failure: %s", exc)
            except rss_watcher.TransientNotionAPIError as exc:
                logger.warning("Run skipped after transient Notion API failure: %s", exc)
            except Exception:
                logger.exception("Run failed.")
            interval_seconds = int(config["interval_minutes"]) * 60
            if not sleep_until_next_run(interval_seconds):
                break
    finally:
        logger.info("RSS watcher background service stopped.")
        PID_PATH.unlink(missing_ok=True)
        STOP_PATH.unlink(missing_ok=True)


def pythonw_executable() -> str:
    executable = Path(sys.executable)
    if os.name == "nt":
        candidate = executable.with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return str(executable)


def background_command(*, managed: bool = False) -> list[str]:
    action = "--managed-watch" if managed else "--watch"
    return [pythonw_executable(), str(ROOT / "rss_daemon.py"), action]


def start_background() -> bool:
    if is_pid_running(read_pid()):
        return False
    STOP_PATH.unlink(missing_ok=True)
    kwargs: dict[str, Any] = {
        "cwd": str(ROOT),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        # Detach the watcher from the terminal that invoked --start.
        kwargs["start_new_session"] = True
    subprocess.Popen(background_command(), **kwargs)
    return True


def stop_background(timeout_seconds: int = 30) -> bool:
    pid = read_pid()
    if not is_pid_running(pid):
        PID_PATH.unlink(missing_ok=True)
        STOP_PATH.unlink(missing_ok=True)
        return True
    STOP_PATH.write_text("stop\n", encoding="utf-8")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not is_pid_running(pid):
            return True
        time.sleep(1)
    return False


def windows_boot_task_xml() -> bytes:
    """Build a resilient SYSTEM task with boot and login fallback triggers."""
    namespace = "http://schemas.microsoft.com/windows/2004/02/mit/task"
    ET.register_namespace("", namespace)

    def element(parent: ET.Element, name: str, text: str | None = None) -> ET.Element:
        child = ET.SubElement(parent, f"{{{namespace}}}{name}")
        child.text = text
        return child

    task = ET.Element(f"{{{namespace}}}Task", {"version": "1.4"})
    registration = element(task, "RegistrationInfo")
    element(registration, "Description", "RSS-to-Notion watcher; starts at boot with a login fallback.")

    triggers = element(task, "Triggers")
    boot_trigger = element(triggers, "BootTrigger")
    element(boot_trigger, "Enabled", "true")
    element(boot_trigger, "Delay", "PT1M")
    logon_trigger = element(triggers, "LogonTrigger")
    element(logon_trigger, "Enabled", "true")
    element(logon_trigger, "Delay", "PT30S")

    principals = element(task, "Principals")
    principal = element(principals, "Principal")
    principal.set("id", "System")
    element(principal, "UserId", "S-1-5-18")
    element(principal, "RunLevel", "HighestAvailable")

    settings = element(task, "Settings")
    element(settings, "MultipleInstancesPolicy", "IgnoreNew")
    element(settings, "DisallowStartIfOnBatteries", "false")
    element(settings, "StopIfGoingOnBatteries", "false")
    element(settings, "AllowHardTerminate", "true")
    element(settings, "StartWhenAvailable", "true")
    element(settings, "RunOnlyIfNetworkAvailable", "false")
    element(settings, "ExecutionTimeLimit", "PT0S")
    restart = element(settings, "RestartOnFailure")
    element(restart, "Interval", "PT1M")
    element(restart, "Count", "3")

    actions = element(task, "Actions")
    actions.set("Context", "System")
    exec_action = element(actions, "Exec")
    element(exec_action, "Command", pythonw_executable())
    element(exec_action, "Arguments", subprocess.list2cmdline([str(ROOT / "rss_daemon.py"), "--managed-watch"]))
    element(exec_action, "WorkingDirectory", str(ROOT))
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def windows_current_user_sid() -> str:
    result = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        rows = list(csv.reader(result.stdout.splitlines()))
        if rows and len(rows[0]) >= 2 and rows[0][1].strip().startswith("S-"):
            return rows[0][1].strip()
    details = (result.stderr or result.stdout).strip()
    raise RuntimeError(f"Could not determine the current Windows user SID: {details}")


def windows_logon_task_xml(user_sid: str) -> bytes:
    """Build a per-user task that tolerates battery use and process failures."""
    namespace = "http://schemas.microsoft.com/windows/2004/02/mit/task"
    ET.register_namespace("", namespace)

    def element(parent: ET.Element, name: str, text: str | None = None) -> ET.Element:
        child = ET.SubElement(parent, f"{{{namespace}}}{name}")
        child.text = text
        return child

    task = ET.Element(f"{{{namespace}}}Task", {"version": "1.4"})
    registration = element(task, "RegistrationInfo")
    element(registration, "Description", "RSS-to-Notion watcher; starts when the current user signs in.")

    triggers = element(task, "Triggers")
    logon_trigger = element(triggers, "LogonTrigger")
    element(logon_trigger, "Enabled", "true")
    element(logon_trigger, "UserId", user_sid)
    element(logon_trigger, "Delay", "PT30S")

    principals = element(task, "Principals")
    principal = element(principals, "Principal")
    principal.set("id", "User")
    element(principal, "UserId", user_sid)
    element(principal, "LogonType", "InteractiveToken")
    element(principal, "RunLevel", "LeastPrivilege")

    settings = element(task, "Settings")
    element(settings, "MultipleInstancesPolicy", "IgnoreNew")
    element(settings, "DisallowStartIfOnBatteries", "false")
    element(settings, "StopIfGoingOnBatteries", "false")
    element(settings, "AllowHardTerminate", "true")
    element(settings, "StartWhenAvailable", "true")
    element(settings, "RunOnlyIfNetworkAvailable", "false")
    element(settings, "ExecutionTimeLimit", "PT0S")
    restart = element(settings, "RestartOnFailure")
    element(restart, "Interval", "PT1M")
    element(restart, "Count", "3")

    actions = element(task, "Actions")
    actions.set("Context", "User")
    exec_action = element(actions, "Exec")
    element(exec_action, "Command", pythonw_executable())
    element(exec_action, "Arguments", subprocess.list2cmdline([str(ROOT / "rss_daemon.py"), "--managed-watch"]))
    element(exec_action, "WorkingDirectory", str(ROOT))
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def start_installed_windows_task(create_result: subprocess.CompletedProcess[str]) -> subprocess.CompletedProcess[str]:
    if create_result.returncode != 0:
        return create_result
    start_result = subprocess.run(
        ["schtasks", "/Run", "/TN", TASK_NAME],
        capture_output=True,
        text=True,
        check=False,
    )
    if start_result.returncode != 0:
        return start_result
    messages = [message.strip() for message in (create_result.stdout, start_result.stdout) if message.strip()]
    start_result.stdout = "\n".join(messages)
    return start_result


def register_windows_task(task_xml: bytes) -> subprocess.CompletedProcess[str]:
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as task_file:
            temp_path = Path(task_file.name)
            task_file.write(task_xml)
        create_result = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(temp_path), "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
        return start_installed_windows_task(create_result)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def install_windows_boot_task() -> subprocess.CompletedProcess[str]:
    return register_windows_task(windows_boot_task_xml())


def install_windows_logon_task() -> subprocess.CompletedProcess[str]:
    return register_windows_task(windows_logon_task_xml(windows_current_user_sid()))


def install_startup_task(trigger: str = "logon") -> subprocess.CompletedProcess[str]:
    if os.name == "nt":
        if trigger == "boot":
            return install_windows_boot_task()
        return install_windows_logon_task()

    if sys.platform != "darwin":
        raise RuntimeError("Automatic startup is supported on Windows and macOS only.")
    if trigger == "boot":
        raise RuntimeError(
            "macOS boot services require a system LaunchDaemon and administrator privileges. "
            "Use --install-startup to install a per-user LaunchAgent instead."
        )

    LAUNCH_AGENT_PATH.parent.mkdir(parents=True, exist_ok=True)
    launch_agent = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": background_command(managed=True),
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": True,
        "ProcessType": "Background",
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
    }
    LAUNCH_AGENT_PATH.write_bytes(plistlib.dumps(launch_agent, sort_keys=False))

    domain = f"gui/{os.getuid()}"
    # Unregister an older definition before loading the newly written plist.
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{LAUNCH_AGENT_LABEL}"],
        capture_output=True,
        text=True,
        check=False,
    )
    result = subprocess.run(
        ["launchctl", "bootstrap", domain, str(LAUNCH_AGENT_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0 and not result.stdout.strip():
        result.stdout = f"Installed and loaded {LAUNCH_AGENT_PATH}"
    return result


def uninstall_startup_task() -> subprocess.CompletedProcess[str]:
    if os.name == "nt":
        return subprocess.run(
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
    if sys.platform != "darwin":
        raise RuntimeError("Automatic startup is supported on Windows and macOS only.")

    domain = f"gui/{os.getuid()}"
    args = ["launchctl", "bootout", f"{domain}/{LAUNCH_AGENT_LABEL}"]
    subprocess.run(args, capture_output=True, text=True, check=False)
    existed = LAUNCH_AGENT_PATH.exists()
    LAUNCH_AGENT_PATH.unlink(missing_ok=True)
    message = f"Removed {LAUNCH_AGENT_PATH}" if existed else f"No LaunchAgent found at {LAUNCH_AGENT_PATH}"
    return subprocess.CompletedProcess(args, 0, stdout=message, stderr="")


def task_installed() -> bool:
    if os.name == "nt":
        result = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode == 0
    if sys.platform == "darwin":
        return LAUNCH_AGENT_PATH.exists()
    return False


def startup_backend() -> str:
    if os.name == "nt":
        return "windows-task-scheduler"
    if sys.platform == "darwin":
        return "macos-launchagent"
    return "unsupported"


def service_status() -> dict[str, Any]:
    pid = read_pid()
    config = load_config()
    configured_seen_path = Path(config["seen_state_path"]) if config["seen_state_path"] else rss_watcher.DEFAULT_SEEN_STATE_PATH
    seen_path = configured_seen_path if configured_seen_path.is_absolute() else ROOT / configured_seen_path
    return {
        "pid": pid,
        "running": is_pid_running(pid),
        "startup_installed": task_installed(),
        "startup_backend": startup_backend(),
        "config_path": str(CONFIG_PATH),
        "env_path": str(ENV_PATH),
        "seen_state_path": str(seen_path),
        "seen_state_max_items": config["seen_state_max_items"],
        "rss_fetch_retries": config["rss_fetch_retries"],
        "rss_fetch_retry_delay_seconds": config["rss_fetch_retry_delay_seconds"],
        "notion_request_retries": config["notion_request_retries"],
        "notion_retry_delay_seconds": config["notion_retry_delay_seconds"],
        "log_path": str(LOG_PATH),
        "log_max_bytes": config["log_max_bytes"],
        "log_backup_count": config["log_backup_count"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run or manage the RSS-to-Notion background watcher.")
    parser.add_argument("--once", action="store_true", help="Run the watcher one time.")
    parser.add_argument("--watch", action="store_true", help="Run forever, sleeping between checks.")
    parser.add_argument("--managed-watch", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--start", action="store_true", help="Start the background watcher.")
    parser.add_argument("--stop", action="store_true", help="Ask the background watcher to stop.")
    parser.add_argument("--status", action="store_true", help="Print background watcher status.")
    parser.add_argument("--install-startup", action="store_true", help="Start at login using Task Scheduler or launchd.")
    parser.add_argument("--install-boot", action="store_true", help="Install a Windows task that starts at boot.")
    parser.add_argument("--uninstall-startup", action="store_true", help="Remove the login startup service.")
    parser.add_argument("--init-env", action="store_true", help="Create an ignored .env template for local settings.")
    parser.add_argument("--limit", type=int, help="Limit feed items for --once.")
    args = parser.parse_args()

    if args.watch:
        watch_forever()
        return 0
    if args.managed_watch:
        if not is_pid_running(read_pid()):
            watch_forever()
        return 0
    if args.once:
        result = run_once(item_limit=args.limit)
        print(
            "Processed {processed} feed items; created={created}, skipped_existing={skipped_existing}, "
            "skipped_seen={skipped_seen}, bootstrapped_seen={bootstrapped_seen}".format(
                **result
            )
        )
        return 0
    if args.start:
        print("started" if start_background() else "already-running")
        return 0
    if args.stop:
        print("stopped" if stop_background() else "stop-requested")
        return 0
    if args.install_startup or args.install_boot:
        try:
            result = install_startup_task("boot" if args.install_boot else "logon")
        except RuntimeError as exc:
            parser.error(str(exc))
        print((result.stdout or result.stderr).strip())
        return result.returncode
    if args.uninstall_startup:
        try:
            result = uninstall_startup_task()
        except RuntimeError as exc:
            parser.error(str(exc))
        print((result.stdout or result.stderr).strip())
        return 0 if result.returncode in {0, 1} else result.returncode
    if args.init_env:
        print(f"created {ENV_PATH}" if init_env_file() else f"already exists {ENV_PATH}")
        return 0

    status = service_status()
    print(
        f"running={status['running']} pid={status['pid'] or ''} "
        f"startup_installed={status['startup_installed']} startup_backend={status['startup_backend']} "
        f"config={status['config_path']} "
        f"env={status['env_path']} seen_state={status['seen_state_path']} "
        f"seen_state_max_items={status['seen_state_max_items']} "
        f"rss_fetch_retries={status['rss_fetch_retries']} "
        f"rss_fetch_retry_delay_seconds={status['rss_fetch_retry_delay_seconds']} log={status['log_path']} "
        f"notion_request_retries={status['notion_request_retries']} "
        f"notion_retry_delay_seconds={status['notion_retry_delay_seconds']} "
        f"log_max_bytes={status['log_max_bytes']} log_backup_count={status['log_backup_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
