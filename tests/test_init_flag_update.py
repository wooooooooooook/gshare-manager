"""설정 부분 업데이트 후 초기화 플래그(.init_complete) 유지 테스트.

재현 대상 버그:
- `/update_config`(또는 MQTT `auto_reboot_hours` 저장, 로그 레벨 변경 등)로
  config.yaml만 갱신되고 `.init_complete`는 그대로면, 재시작 시
  `check_config_complete()`가 False가 되어 셋업(랜딩) 화면으로 빠진다.

검증 항목:
- 이미 설정이 완료된 상태의 부분 업데이트는 플래그를 config.yaml mtime 이후로 함께 갱신한다.
- 초기 설정 전(플래그 없음)에는 플래그를 만들어 완료로 넘기지 않는다.
- config.yaml이 나중에 수정되어 미완료가 된 상태는 부분 업데이트로 되살리지 않는다.
- 같은 초에 저장되어도 소수점 이하 mtime 때문에 미완료로 판정되지 않는다.
"""
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yaml

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'app'))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import config as config_module  # noqa: E402
import main as main_module  # noqa: E402
import web_server as web_server_module  # noqa: E402
from config import GshareConfig  # noqa: E402

TIME_FORMAT = '%Y-%m-%d %H:%M:%S'

BASE_CONFIG = {
    'proxmox': {
        'node_name': 'pve',
        'vm_id': '100',
        'cpu': {'threshold': 10, 'check_interval': 60, 'threshold_count': 3},
    },
    'mount': {'path': '/mnt/gshare'},
    'smb': {'share_name': 'gshare'},
    'nfs': {},
    'mqtt': {'broker': ''},
    'credentials': {'proxmox_host': 'pve.test', 'token_id': 'token', 'secret': 'secret'},
    'monitoring': {'mode': 'event'},
    'timezone': 'Asia/Seoul',
    'log_level': 'INFO',
}


class InitFlagTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix='gshare-init-flag-')
        self.addCleanup(self._cleanup_tmp)
        self.config_path = os.path.join(self.tmp_dir, 'config.yaml')
        self.flag_path = os.path.join(self.tmp_dir, '.init_complete')

    def _cleanup_tmp(self):
        for name in os.listdir(self.tmp_dir):
            os.remove(os.path.join(self.tmp_dir, name))
        os.rmdir(self.tmp_dir)

    def write_config(self, config_data=None):
        with open(self.config_path, 'w', encoding='utf-8') as f:
            yaml.dump(config_data or BASE_CONFIG, f, allow_unicode=True)

    def set_mtime(self, path, when):
        ts = when.timestamp()
        os.utime(path, (ts, ts))

    def write_flag(self, when):
        with open(self.flag_path, 'w', encoding='utf-8') as f:
            f.write(when.strftime(TIME_FORMAT))

    def read_flag(self):
        with open(self.flag_path, 'r', encoding='utf-8') as f:
            return f.read().strip()

    def complete_state(self, config_age=120, flag_age=60):
        """설정 완료 상태: config.yaml이 플래그보다 먼저 수정된 상태."""
        now = datetime.now().replace(microsecond=0)
        self.write_config()
        self.set_mtime(self.config_path, now - timedelta(seconds=config_age))
        self.write_flag(now - timedelta(seconds=flag_age))
        return now

    def patched_paths(self):
        """config/main/web_server 모듈의 경로 상수를 임시 디렉터리로 바꾼다."""
        return [
            patch.object(config_module, 'CONFIG_PATH', self.config_path),
            patch.object(config_module, 'INIT_FLAG_PATH', self.flag_path),
            patch.object(main_module, 'CONFIG_PATH', self.config_path),
            patch.object(main_module, 'INIT_FLAG_PATH', self.flag_path),
            patch.object(web_server_module, 'CONFIG_PATH', self.config_path),
            patch.object(web_server_module, 'INIT_FLAG_PATH', self.flag_path),
        ]

    def in_patched_env(self):
        stack = self.patched_paths()

        class _Ctx:
            def __enter__(_self):
                for p in stack:
                    p.start()
                return _self

            def __exit__(_self, *args):
                for p in reversed(stack):
                    p.stop()
                return False

        return _Ctx()


class TestCompleteCheck(InitFlagTestBase):
    def test_same_second_save_is_complete(self):
        """플래그와 config.yaml이 같은 초에 기록돼도 완료로 판정한다(sub-second mtime 회귀)."""
        when = datetime.now().replace(microsecond=0) - timedelta(minutes=5)
        self.write_config()
        # mtime에 소수점 이하를 넣어 같은 초의 플래그보다 뒤로 만든다.
        ts = when.timestamp() + 0.6
        os.utime(self.config_path, (ts, ts))
        self.write_flag(when)

        with self.in_patched_env():
            self.assertTrue(config_module.is_config_complete())
            self.assertTrue(main_module.check_config_complete())

    def test_config_newer_than_flag_is_incomplete(self):
        now = datetime.now().replace(microsecond=0)
        self.write_config()
        self.set_mtime(self.config_path, now)
        self.write_flag(now - timedelta(minutes=10))

        with self.in_patched_env():
            self.assertFalse(config_module.is_config_complete())
            self.assertFalse(main_module.check_config_complete())


class TestUpdateYamlKeepsFlag(InitFlagTestBase):
    def test_update_refreshes_init_flag(self):
        self.complete_state()

        with self.in_patched_env():
            GshareConfig.update_yaml_config({'VM_AUTO_REBOOT_HOURS': 4})

            self.assertTrue(config_module.is_config_complete())
            self.assertTrue(main_module.check_config_complete())

        with open(self.config_path, 'r', encoding='utf-8') as f:
            saved = yaml.safe_load(f)
        self.assertEqual(saved['proxmox']['auto_reboot_hours'], 4.0)

    def test_update_keeps_flag_after_same_second_save(self):
        """같은 초 안에서 연속 저장해도 완료 상태가 유지된다."""
        self.complete_state(config_age=0, flag_age=0)

        with self.in_patched_env():
            for hours in (1, 2, 3):
                GshareConfig.update_yaml_config({'VM_AUTO_REBOOT_HOURS': hours})
                self.assertTrue(config_module.is_config_complete())

    def test_update_before_setup_does_not_create_flag(self):
        self.write_config()

        with self.in_patched_env():
            GshareConfig.update_yaml_config({'VM_AUTO_REBOOT_HOURS': 4})

            self.assertFalse(os.path.exists(self.flag_path))
            self.assertFalse(config_module.is_config_complete())
            self.assertFalse(main_module.check_config_complete())

    def test_update_does_not_revive_stale_flag(self):
        """config.yaml이 나중에 수정되어 미완료가 된 상태는 부분 업데이트로 되살리지 않는다."""
        now = datetime.now().replace(microsecond=0)
        self.write_config()
        self.set_mtime(self.config_path, now - timedelta(minutes=10))
        self.write_flag(now - timedelta(hours=2))

        with self.in_patched_env():
            GshareConfig.update_yaml_config({'VM_AUTO_REBOOT_HOURS': 4})

            self.assertFalse(config_module.is_config_complete())
            self.assertFalse(main_module.check_config_complete())

    def test_mqtt_auto_reboot_hours_refreshes_flag(self):
        """MQTT number 엔티티 저장 경로(handle_number_set)도 플래그를 갱신한다."""
        self.complete_state()

        manager = main_module.GShareManager.__new__(main_module.GShareManager)
        manager.config = SimpleNamespace(VM_AUTO_REBOOT_HOURS=0.0)

        with self.in_patched_env():
            manager.handle_number_set('auto_reboot_hours', 6)

            self.assertEqual(manager.config.VM_AUTO_REBOOT_HOURS, 6.0)
            self.assertTrue(config_module.is_config_complete())
            self.assertTrue(main_module.check_config_complete())

    def test_load_config_log_level_rewrite_refreshes_flag(self):
        """환경 변수 로그 레벨로 config.yaml을 다시 써도 완료 상태가 유지된다."""
        self.complete_state()

        with self.in_patched_env(), patch.dict(os.environ, {'LOG_LEVEL': 'DEBUG'}):
            cfg = GshareConfig.load_config()

            self.assertEqual(cfg.LOG_LEVEL, 'DEBUG')
            self.assertTrue(config_module.is_config_complete())
            self.assertTrue(main_module.check_config_complete())


class TestWebRoutes(InitFlagTestBase):
    def make_server(self):
        server = web_server_module.GshareWebServer()
        server.set_config(MagicMock())
        server.manager = None
        return server

    def test_update_config_route_keeps_setup_complete(self):
        """/update_config 호출 후에도 check_config_complete()가 True를 유지한다."""
        self.complete_state()
        server = self.make_server()

        with self.in_patched_env():
            response = server.app.test_client().post(
                '/update_config', json={'VM_AUTO_REBOOT_HOURS': 7})

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()['status'], 'success')
            self.assertTrue(config_module.is_config_complete())
            self.assertTrue(main_module.check_config_complete())

    def test_save_config_route_marks_complete(self):
        """최초 /save-config는 플래그를 만들고 완료 상태로 만든다('sleep 1' 없이도)."""
        server = self.make_server()
        form = {
            'PROXMOX_HOST': 'pve.test',
            'NODE_NAME': 'pve',
            'VM_ID': '100',
            'TOKEN_ID': 'token',
            'SECRET': 'secret',
            'MOUNT_PATH': '/mnt/gshare',
            'TIMEZONE': 'Asia/Seoul',
            'LOG_LEVEL': 'INFO',
        }

        with self.in_patched_env():
            started = time.monotonic()
            response = server.app.test_client().post('/save-config', data=form)
            elapsed = time.monotonic() - started

            self.assertEqual(response.status_code, 200)
            self.assertTrue(os.path.exists(self.flag_path))
            self.assertTrue(config_module.is_config_complete())
            self.assertTrue(main_module.check_config_complete())
            self.assertLess(elapsed, 0.9)

    def test_save_config_route_after_manual_edit(self):
        """config.yaml을 손으로 고쳐 미완료가 된 뒤 /save-config를 다시 하면 완료로 돌아온다."""
        now = datetime.now().replace(microsecond=0)
        self.write_config()
        self.set_mtime(self.config_path, now)
        self.write_flag(now - timedelta(hours=1))
        server = self.make_server()

        with self.in_patched_env():
            self.assertFalse(main_module.check_config_complete())

            response = server.app.test_client().post(
                '/save-config', data={'PROXMOX_HOST': 'pve.test', 'NODE_NAME': 'pve'})

            self.assertEqual(response.status_code, 200)
            self.assertTrue(main_module.check_config_complete())


if __name__ == '__main__':
    unittest.main()
