"""Android VM 가동 시간 기반 자동 재부팅 테스트.

- 설정값(시간)이 0이면 비활성화(하위 호환 기본값)
- 가동 시간이 임계값 미만이면 동작하지 않음
- 임계값 이상이면 SMB 공유는 유지한 채 VM만 재부팅
- 재부팅 중복 방지(진행 플래그 + 쿨다운)
- 재부팅 중 유휴 종료가 끼어들어 SMB를 내리지 않음
"""
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yaml

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'app'))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)


def _ensure_optional_dependencies() -> None:
    """requests/urllib3 가 없는 환경에서도 main을 import할 수 있게 최소 스텁을 넣는다."""
    try:
        import requests  # noqa: F401
    except ModuleNotFoundError:
        requests_module = types.ModuleType("requests")

        class _Response:
            pass

        class _Session:
            def __init__(self):
                self.headers = {}
                self.verify = True

            def mount(self, prefix, adapter):
                pass

            def request(self, **kwargs):
                raise RuntimeError("스텁 세션은 실제 요청을 보내지 않습니다.")

        requests_module.Response = _Response
        requests_module.Session = _Session
        adapters_module = types.ModuleType("requests.adapters")

        class _HTTPAdapter:
            def __init__(self, *args, **kwargs):
                pass

        adapters_module.HTTPAdapter = _HTTPAdapter
        requests_module.adapters = adapters_module
        sys.modules["requests"] = requests_module
        sys.modules["requests.adapters"] = adapters_module

    try:
        import urllib3  # noqa: F401
    except ModuleNotFoundError:
        urllib3_module = types.ModuleType("urllib3")
        util_module = types.ModuleType("urllib3.util")
        retry_module = types.ModuleType("urllib3.util.retry")

        class _Retry:
            def __init__(self, *args, **kwargs):
                pass

        retry_module.Retry = _Retry
        util_module.retry = retry_module
        urllib3_module.util = util_module
        urllib3_module.exceptions = types.SimpleNamespace(InsecureRequestWarning=Warning)
        urllib3_module.disable_warnings = lambda *args, **kwargs: None
        sys.modules["urllib3"] = urllib3_module
        sys.modules["urllib3.util"] = util_module
        sys.modules["urllib3.util.retry"] = retry_module


_ensure_optional_dependencies()

import config as config_module  # noqa: E402
import main as main_module  # noqa: E402
import mqtt_manager as mqtt_module  # noqa: E402
from config import GshareConfig  # noqa: E402
from main import GShareManager  # noqa: E402


class FakeProxmox:
    """ProxmoxAPI 대신 쓰는 가짜 객체. stop/start 호출 횟수와 상태를 기록한다."""

    def __init__(self, running: bool = True, uptime: float = 0.0):
        self.running = running
        self.uptime = uptime
        self.stop_calls = 0
        self.start_calls = 0
        self.is_running_calls = 0

    def is_vm_running(self) -> bool:
        self.is_running_calls += 1
        return self.running

    def get_vm_uptime(self):
        return self.uptime

    def stop_vm(self) -> bool:
        self.stop_calls += 1
        self.running = False
        return True

    def start_vm(self) -> bool:
        self.start_calls += 1
        self.running = True
        self.uptime = 0.0
        return True


def _make_manager(hours: float = 0, running: bool = True, uptime: float = 0.0) -> GShareManager:
    """__init__의 NFS 마운트/스캔 없이 필요한 속성만 채운 GShareManager."""
    manager = GShareManager.__new__(GShareManager)
    manager.config = SimpleNamespace(
        VM_AUTO_REBOOT_HOURS=hours,
        VM_MONITOR_ENABLED=True,
        SHUTDOWN_WEBHOOK_URL='http://macrodroid.test/shutdown',
    )
    manager.proxmox_api = FakeProxmox(running=running, uptime=uptime)
    manager._reboot_in_progress = False
    manager._reboot_lock = threading.Lock()
    manager._last_reboot_attempt = 0.0
    manager._reboot_cooldown_seconds = 600.0
    manager.pending_stop_at = None
    manager.low_cpu_count = 0
    manager.last_action = ''
    manager.current_state = None
    manager.smb_manager = MagicMock()
    manager.save_last_shutdown_time = MagicMock()
    manager.update_state = MagicMock(return_value=None)
    return manager


def _wait_reboot_finished(manager: GShareManager, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while manager._reboot_in_progress and time.monotonic() < deadline:
        time.sleep(0.001)
    if manager._reboot_in_progress:
        raise AssertionError("재부팅 스레드가 시간 안에 끝나지 않았습니다.")


class TestAutoRebootDecision(unittest.TestCase):
    def test_disabled_by_default(self):
        """설정값이 0이면 가동 시간과 무관하게 동작하지 않는다."""
        manager = _make_manager(hours=0, running=True, uptime=999 * 3600)

        self.assertFalse(manager.check_auto_reboot())
        self.assertEqual(manager.proxmox_api.stop_calls, 0)
        self.assertEqual(manager.proxmox_api.start_calls, 0)

    def test_below_threshold_does_not_reboot(self):
        manager = _make_manager(hours=6, running=True, uptime=6 * 3600 - 1)

        self.assertFalse(manager.check_auto_reboot())
        self.assertEqual(manager.proxmox_api.stop_calls, 0)
        self.assertEqual(manager.proxmox_api.start_calls, 0)

    def test_stopped_vm_does_not_reboot(self):
        manager = _make_manager(hours=6, running=False, uptime=99 * 3600)

        self.assertFalse(manager.check_auto_reboot())
        self.assertEqual(manager.proxmox_api.stop_calls, 0)

    @patch('main.time.sleep', return_value=None)
    def test_threshold_reached_reboots_vm_and_keeps_smb(self, _sleep):
        manager = _make_manager(hours=6, running=True, uptime=6 * 3600)

        self.assertTrue(manager.check_auto_reboot())
        _wait_reboot_finished(manager)

        self.assertEqual(manager.proxmox_api.stop_calls, 1)
        self.assertEqual(manager.proxmox_api.start_calls, 1)
        # SMB 공유는 내리지 않고, 종료 시각도 VM 종료로 기록하지 않는다.
        manager.smb_manager.deactivate_smb_share.assert_not_called()
        manager.save_last_shutdown_time.assert_not_called()
        self.assertIn('자동 재부팅', manager.last_action)


class TestAutoRebootDedup(unittest.TestCase):
    @patch('main.time.sleep', return_value=None)
    def test_stale_uptime_does_not_trigger_second_reboot(self, _sleep):
        """재부팅 직후 uptime이 아직 리셋되지 않아도 쿨다운 동안 다시 재부팅하지 않는다."""
        manager = _make_manager(hours=6, running=True, uptime=7 * 3600)
        original_uptime = manager.proxmox_api.uptime

        self.assertTrue(manager.check_auto_reboot())
        _wait_reboot_finished(manager)

        # Proxmox 응답이 아직 이전 uptime을 주는 상황을 흉내낸다.
        manager.proxmox_api.running = True
        manager.proxmox_api.uptime = original_uptime
        self.assertFalse(manager.check_auto_reboot())

        self.assertEqual(manager.proxmox_api.stop_calls, 1)
        self.assertEqual(manager.proxmox_api.start_calls, 1)

    def test_in_progress_blocks_new_reboot(self):
        manager = _make_manager(hours=6, running=True, uptime=7 * 3600)
        manager._reboot_in_progress = True

        self.assertFalse(manager.check_auto_reboot())
        self.assertFalse(manager.reboot_vm(reason='중복'))
        self.assertEqual(manager.proxmox_api.stop_calls, 0)

    @patch('main.time.sleep', return_value=None)
    def test_reboot_cooldown_blocks_immediate_repeat(self, _sleep):
        manager = _make_manager(hours=6, running=True, uptime=7 * 3600)

        self.assertTrue(manager.reboot_vm(reason='첫 번째'))
        _wait_reboot_finished(manager)

        # 쿨다운 안에서는 force 없이 다시 재부팅하지 않는다.
        self.assertFalse(manager.reboot_vm(reason='두 번째'))
        self.assertEqual(manager.proxmox_api.stop_calls, 1)

    @patch('main.time.sleep', return_value=None)
    def test_force_reboot_bypasses_cooldown(self, _sleep):
        manager = _make_manager(hours=6, running=True, uptime=7 * 3600)

        self.assertTrue(manager.reboot_vm(reason='자동'))
        _wait_reboot_finished(manager)

        self.assertTrue(manager.reboot_vm(reason='웹 요청', force=True))
        _wait_reboot_finished(manager)
        self.assertEqual(manager.proxmox_api.stop_calls, 2)


class TestIdleShutdownConflict(unittest.TestCase):
    def test_smb_deactivation_is_skipped_during_reboot(self):
        manager = _make_manager(hours=6, running=False, uptime=0)
        manager._reboot_in_progress = True

        # VM이 재부팅을 위해 멈춘 상태(true -> false)를 재부팅 중에는 SMB 종료로 보지 않는다.
        self.assertFalse(manager._should_deactivate_smb(True, False))
        manager._reboot_in_progress = False
        self.assertTrue(manager._should_deactivate_smb(True, False))
        self.assertFalse(manager._should_deactivate_smb(True, True))
        self.assertFalse(manager._should_deactivate_smb(None, False))

    def test_shutdown_webhook_skipped_during_reboot(self):
        manager = _make_manager(hours=6, running=True, uptime=0)
        manager._reboot_in_progress = True

        with patch('main.requests.post') as post:
            manager._send_shutdown_webhook()

        post.assert_not_called()
        manager.smb_manager.deactivate_smb_share.assert_not_called()
        manager.save_last_shutdown_time.assert_not_called()
        self.assertEqual(manager.proxmox_api.is_running_calls, 0)

    def test_shutdown_workflow_skipped_during_reboot(self):
        manager = _make_manager(hours=6, running=False, uptime=0)
        manager._reboot_in_progress = True

        manager._run_vm_shutdown_workflow()

        manager.save_last_shutdown_time.assert_not_called()
        manager.smb_manager.deactivate_smb_share.assert_not_called()


class TestConfigAutoRebootHours(unittest.TestCase):
    def _write_config(self, proxmox: dict) -> str:
        config_data = {
            'proxmox': proxmox,
            'mount': {'path': '/mnt/gshare'},
            'smb': {},
            'nfs': {},
            'mqtt': {},
            'credentials': {},
            'monitoring': {'mode': 'event'},
        }
        handle = tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False)
        yaml.dump(config_data, handle, allow_unicode=True)
        handle.close()
        self.addCleanup(lambda: os.path.exists(handle.name) and os.remove(handle.name))
        return handle.name

    def test_missing_key_defaults_to_disabled(self):
        path = self._write_config({'node_name': 'pve', 'vm_id': '100', 'cpu': {}})

        with patch.object(config_module, 'CONFIG_PATH', path), \
                patch.dict(os.environ, {'LOG_LEVEL': 'INFO'}):
            cfg = GshareConfig.load_config()

        self.assertEqual(cfg.VM_AUTO_REBOOT_HOURS, 0.0)

    def test_reads_configured_hours(self):
        path = self._write_config({'node_name': 'pve', 'vm_id': '100', 'cpu': {}, 'auto_reboot_hours': 8})

        with patch.object(config_module, 'CONFIG_PATH', path), \
                patch.dict(os.environ, {'LOG_LEVEL': 'INFO'}):
            cfg = GshareConfig.load_config()

        self.assertEqual(cfg.VM_AUTO_REBOOT_HOURS, 8.0)

    def test_negative_value_is_treated_as_disabled(self):
        path = self._write_config({'node_name': 'pve', 'vm_id': '100', 'cpu': {}, 'auto_reboot_hours': -3})

        with patch.object(config_module, 'CONFIG_PATH', path), \
                patch.dict(os.environ, {'LOG_LEVEL': 'INFO'}):
            cfg = GshareConfig.load_config()

        self.assertEqual(cfg.VM_AUTO_REBOOT_HOURS, 0.0)

    def test_update_yaml_config_writes_hours(self):
        path = self._write_config({'node_name': 'pve', 'vm_id': '100', 'cpu': {}})

        with patch.object(config_module, 'CONFIG_PATH', path):
            GshareConfig.update_yaml_config({'VM_AUTO_REBOOT_HOURS': 12})
            with open(path, 'r', encoding='utf-8') as f:
                saved = yaml.safe_load(f)

        self.assertEqual(saved['proxmox']['auto_reboot_hours'], 12.0)


class TestMqttAutoRebootEntity(unittest.TestCase):
    def test_publish_state_includes_auto_reboot_hours(self):
        manager = mqtt_module.MQTTManager.__new__(mqtt_module.MQTTManager)
        manager.config = SimpleNamespace(MQTT_TOPIC_PREFIX='gshare', VM_AUTO_REBOOT_HOURS=6.0)
        manager.client = MagicMock()
        manager.connected = True

        manager.publish_state({'recent_mount_days': 3})

        topics = [call.args[0] for call in manager.client.publish.call_args_list]
        self.assertIn('gshare/auto_reboot_hours/state', topics)

    def test_handle_number_set_updates_config_and_yaml(self):
        manager = _make_manager(hours=0)
        manager.config.VM_AUTO_REBOOT_HOURS = 0.0

        with patch('main.GshareConfig.update_yaml_config') as update:
            manager.handle_number_set('auto_reboot_hours', 6)

        self.assertEqual(manager.config.VM_AUTO_REBOOT_HOURS, 6.0)
        update.assert_called_once_with({'VM_AUTO_REBOOT_HOURS': 6.0})


if __name__ == '__main__':
    unittest.main()
