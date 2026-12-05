from __future__ import annotations

import logging
from bisect import bisect_right
from logging.handlers import RotatingFileHandler
import time
from dataclasses import dataclass, asdict
from typing import Optional, Set, Dict, List, Tuple, Union
import requests  # type: ignore
import subprocess
from datetime import datetime, timedelta, date
import pytz  # type: ignore
import os
import threading
import queue
import math
import sys
import atexit
from config import (GshareConfig, CONFIG_PATH, INIT_FLAG_PATH,
                    LAST_SHUTDOWN_PATH, FOLDER_SCAN_CACHE_PATH, LOG_DIR, LOG_FILE_PATH)  # type: ignore
from proxmox_api import ProxmoxAPI
from web_server import GshareWebServer
from smb_manager import SMBManager
from mqtt_manager import MQTTManager
from transcoder import Transcoder
import yaml  # type: ignore
import traceback
import urllib3  # type: ignore
import json

# SSL 경고 메시지 비활성화
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 전역 변수로 상태와 관리자 객체 선언
gshare_manager = None
gshare_web_server = None


def _is_nfs_mount_present(mount_path: str, nfs_path: Optional[str] = None) -> bool:
    """/proc/mounts 기준으로 nfs/nfs4 마운트 여부를 확인한다."""
    try:
        target_mount = os.path.realpath(mount_path)
        target_nfs = nfs_path.rstrip('/') if nfs_path else None

        with open('/proc/mounts', 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue

                source = parts[0].replace('\\040', ' ')
                target = parts[1].replace('\\040', ' ')
                fs_type = parts[2]

                if fs_type not in ('nfs', 'nfs4'):
                    continue
                if os.path.realpath(target) != target_mount:
                    continue

                # NAS 주소는 IP/호스트명으로 다르게 설정될 수 있어 export 경로 기준으로도 허용한다.
                if target_nfs:
                    mounted_source = source.rstrip('/')
                    target_source = target_nfs.rstrip('/')
                    if mounted_source != target_source:
                        mounted_export = mounted_source.split(':', 1)[-1]
                        target_export = target_source.split(':', 1)[-1]
                        if mounted_export != target_export:
                            continue

                return True
    except Exception as e:
        logging.debug(f"/proc/mounts 기반 NFS 확인 실패: {e}")

    return False


@dataclass
class State:
    last_check_time: str
    vm_running: bool
    cpu_usage: float
    last_action: str
    cpu_threshold: float
    low_cpu_count: int
    threshold_count: int
    uptime: str
    last_shutdown_time: str
    monitored_folders: dict
    smb_running: bool
    check_interval: int
    nfs_mounted: bool = False
    monitor_mode: str = 'event'
    initial_scan_in_progress: bool = False
    relay_status: str = 'UNKNOWN'
    relay_last_seen: str = '-'
    gshare_enabled: bool = True
    mqtt_enabled: bool = True
    nfs_mount_enabled: bool = True
    polling_enabled: bool = True
    event_enabled: bool = True
    smb_enabled: bool = True
    vm_monitor_enabled: bool = True
    recent_mount_days: int = 3

    def to_dict(self):
        data = asdict(self)
        data['vm_status'] = 'ON' if self.vm_running else 'OFF'
        data['smb_status'] = 'ON' if self.smb_running else 'OFF'
        data['nfs_status'] = 'ON' if self.nfs_mounted else 'OFF'
        data['initial_scan_in_progress'] = self.initial_scan_in_progress
        return data


class RecentFileTracker:
    """최근 N일간(기본 3일) 이벤트가 발생한 파일 집합을 메모리에 유지하는 롤링 윈도우 매니저"""

    def __init__(self, tz: Optional[pytz.BaseTzInfo] = None, max_days: int = 3):
        self.tz = tz or pytz.timezone('Asia/Seoul')
        self.max_days = max_days
        self._daily_files: dict[str, set[str]] = {}
        self._lock = threading.RLock()

    def _get_current_date_str(self, now: Optional[datetime] = None) -> str:
        if now is None:
            now = datetime.now(self.tz)
        return now.strftime('%Y-%m-%d')

    def prune_old_dates(self, current_date_str: Optional[str] = None) -> None:
        """현재 날짜 기준으로 max_days일보다 오래된 날짜의 집합을 자동 제거"""
        with self._lock:
            if current_date_str is None:
                current_date_str = self._get_current_date_str()

            try:
                cur_date = datetime.strptime(current_date_str, '%Y-%m-%d').date()
            except ValueError:
                return

            cutoff_date = cur_date - timedelta(days=self.max_days - 1)
            cutoff_str = cutoff_date.strftime('%Y-%m-%d')

            keys_to_remove = [d for d in self._daily_files if d < cutoff_str]
            for d in keys_to_remove:
                del self._daily_files[d]

    def add_file_event(self, file_path: str, event_date_str: Optional[str] = None) -> None:
        """
        신규 파일 이벤트를 해당 날짜의 set에 추가하고 오래된 날짜를 정리합니다.
        
        Args:
            file_path: 정규화된 파일 경로
            event_date_str: 이벤트 발생 날짜 (YYYY-MM-DD, 기본값: 현재 KST 날짜)
        """
        if not file_path:
            return

        normalized_path = os.path.normpath(file_path).replace('\\', '/')

        with self._lock:
            ref_date_str = event_date_str or self._get_current_date_str()
            self.prune_old_dates(ref_date_str)

            if ref_date_str not in self._daily_files:
                self._daily_files[ref_date_str] = set()

            self._daily_files[ref_date_str].add(normalized_path)

    def get_recent_files(self, current_date_str: Optional[str] = None) -> set[str]:
        """
        최근 N일간 이벤트가 발생한 모든 파일의 중복 없는 집합(set)을 반환합니다.
        호출 시점의 날짜 기준으로 오래된 날짜를 정리합니다.
        """
        with self._lock:
            if current_date_str is None:
                current_date_str = self._get_current_date_str()

            self.prune_old_dates(current_date_str)

            all_files: set[str] = set()
            for files in self._daily_files.values():
                all_files.update(files)
            return all_files

    def get_daily_files(self) -> dict[str, set[str]]:
        """현재 메모리에 유지 중인 날짜별 파일 목록 반환 (복사본)"""
        with self._lock:
            return {k: set(v) for k, v in self._daily_files.items()}

    def clear(self) -> None:
        """메모리 초기화"""
        with self._lock:
            self._daily_files.clear()


class FolderMonitor:
    def __init__(self, config: GshareConfig, proxmox_api: ProxmoxAPI, last_shutdown_time: float):
        self.config = config
        # 성능 최적화: pytz.timezone()은 내부 룩업 비용이 있어 핫패스에서 반복 생성하지 않고 재사용한다.
        # (로컬 측정: 10만 회 기준 timezone 생성 대비 캐시 참조가 약 5~6배 빠름)
        self.local_tz = pytz.timezone(self.config.TIMEZONE)
        self.proxmox_api = proxmox_api
        self.previous_mtimes = {}  # 각 서브폴더별 이전 수정 시간을 저장
        self.last_shutdown_time = last_shutdown_time  # VM 마지막 종료 시간
        self.nfs_uid, self.nfs_gid = self._get_nfs_ownership()
        logging.debug(
            f"NFS 마운트 경로의 UID/GID 확인 완료: {self.nfs_uid}/{self.nfs_gid}")

        # 최근 3일간의 파일 이벤트 목록을 관리하는 롤링 트래커 초기화 (메모리 상태)
        self.recent_file_tracker = RecentFileTracker(tz=self.local_tz, max_days=3)

        # SMB 관리자 초기화
        logging.debug("SMB 관리자 초기화 중...")
        self.smb_manager = SMBManager(config, self.nfs_uid, self.nfs_gid)
        # 스캔 스레드 관리
        self._scan_queue = queue.Queue()
        self._scan_thread = None

        # 성능 최적화: NFS 상태 확인은 subprocess("mount -t nfs") 호출 비용이 큰 편이라
        # 짧은 TTL 캐시로 폴링 루프의 반복 syscall을 줄인다.
        # (로컬 측정: mount 호출 100회 약 1.9초, 캐시 hit 100회 약 0.00002초)
        self._nfs_status_cache: Optional[bool] = None
        self._nfs_status_checked_at = 0.0
        self._nfs_status_ttl = 5.0
        self._scan_cycle = 0
        self._full_scan_cycle_interval = 12

        # 서브폴더 정보 업데이트 및 초기 링크 생성은 initialize()에서 수행
        self.loaded_from_cache = self._load_scan_cache()
        logging.debug(
            f"FolderMonitor 객체 생성됨 (초기 스캔은 지연됨, 캐시 로드: {self.loaded_from_cache}, 폴더 수: {len(self.previous_mtimes)}개)")

    def add_file_event(self, file_path: str, event_date_str: Optional[str] = None) -> None:
        """최근 3일 메모리 파일 집합에 파일 추가"""
        self.recent_file_tracker.add_file_event(file_path, event_date_str)

    def get_recent_files(self, current_date_str: Optional[str] = None) -> set[str]:
        """최근 3일간 이벤트가 발생한 파일 집합 반환"""
        return self.recent_file_tracker.get_recent_files(current_date_str)

    def prune_old_dates(self, current_date_str: Optional[str] = None) -> None:
        """3일 이전 날짜의 파일 집합 정리"""
        self.recent_file_tracker.prune_old_dates(current_date_str)

    def initialize(self) -> None:
        """초기 파일시스템 스캔 및 링크 생성 수행"""
        logging.info("초기 파일시스템 스캔 시작...")
        start_time = time.time()

        # 초기 스캔 (mtime 포함 정밀 스캔)
        self._update_subfolder_mtimes()
        self._save_scan_cache()

        # 초기 실행 시 마지막 VM 시작 시간 이후에 수정된 폴더들의 링크 생성
        self._create_links_for_recently_modified()

        elapsed_time = time.time() - start_time
        logging.info(f"초기 파일시스템 스캔 완료 - 걸린 시간: {elapsed_time:.3f}초")

    def _get_nfs_ownership(self) -> tuple[int, int]:
        """마운트 경로의 소유자 UID/GID를 반환한다.

        마운트 경로가 아직 없거나 stat 조회에 실패하면 일반적인 컨테이너 기본값(1000:1000)을 사용한다.
        """
        default_uid = 1000
        default_gid = 1000

        try:
            mount_path = self.config.MOUNT_PATH
            if not mount_path:
                logging.warning("마운트 경로가 비어 있어 기본 UID/GID(1000/1000)를 사용합니다.")
                return default_uid, default_gid

            if not os.path.exists(mount_path):
                logging.warning(
                    f"마운트 경로가 존재하지 않아 기본 UID/GID(1000/1000)를 사용합니다: {mount_path}")
                return default_uid, default_gid

            stat_info = os.stat(mount_path)
            return stat_info.st_uid, stat_info.st_gid
        except Exception as e:
            logging.warning(f"NFS 소유자 UID/GID 조회 실패, 기본값(1000/1000) 사용: {e}")
            return default_uid, default_gid


    def _get_scan_cache_identity(self) -> dict[str, str]:
        """현재 스캔 캐시 유효성을 판단할 식별자 생성"""
        return {
            'mount_path': (self.config.MOUNT_PATH or '').rstrip('/'),
            'nfs_path': ((self.config.NFS_PATH or '') if hasattr(self.config, 'NFS_PATH') else '').rstrip('/'),
        }

    def _load_scan_cache(self) -> bool:
        """NFS 공유 설정이 동일하면 이전 폴더 스캔 결과를 로드한다."""
        try:
            if not os.path.exists(FOLDER_SCAN_CACHE_PATH):
                return False

            with open(FOLDER_SCAN_CACHE_PATH, 'r', encoding='utf-8') as f:
                payload = json.load(f)

            if not isinstance(payload, dict):
                return False

            identity = payload.get('identity')
            data = payload.get('previous_mtimes')
            if identity != self._get_scan_cache_identity() or not isinstance(data, dict):
                logging.info('폴더 스캔 캐시를 재사용하지 않습니다. (설정 변경 또는 데이터 형식 불일치)')
                return False

            loaded = {}
            for path, mtime in data.items():
                if not isinstance(path, str):
                    continue
                try:
                    loaded[path] = float(mtime)
                except (TypeError, ValueError):
                    continue

            self.previous_mtimes = loaded
            logging.info(f'폴더 스캔 캐시 로드 완료: {len(self.previous_mtimes)}개')
            return True
        except Exception as e:
            logging.warning(f'폴더 스캔 캐시 로드 실패: {e}')
            return False

    def _save_scan_cache(self) -> None:
        """현재 폴더 스캔 결과를 캐시에 저장한다."""
        try:
            payload = {
                'saved_at': time.time(),
                'identity': self._get_scan_cache_identity(),
                'previous_mtimes': self.previous_mtimes,
            }
            os.makedirs(os.path.dirname(FOLDER_SCAN_CACHE_PATH), exist_ok=True)
            with open(FOLDER_SCAN_CACHE_PATH, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False)
        except Exception as e:
            logging.warning(f'폴더 스캔 캐시 저장 실패: {e}')



    def _polling_recent_window_mmin(self) -> int:
        """polling 스캔 시 최근 변경 탐지에 사용할 mmin 창(분)"""
        # (현재 시간 - 마지막 VM 종료 시간) * 2 로 스캔 범위를 동적으로 설정
        current_time = time.time()
        
        # 마지막 종료 시간이 아직 없거나 미래의 값인 경우의 예외 처리
        if self.last_shutdown_time <= 0 or current_time < self.last_shutdown_time:
            # 안전하게 최소 60분 전으로 설정
            recent_window_seconds = 3600 
        else:
            diff_seconds = current_time - self.last_shutdown_time
            recent_window_seconds = diff_seconds * 2

        # 최소 1분 이상 할당
        return max(1, math.ceil(recent_window_seconds / 60))

    def _scan_folders(self, full_scan: bool = False) -> dict[str, float]:
        """마운트 경로의 서브폴더 목록과 수정 시간을 find -printf 로 빠르고 완벽하게 수집하여 반환합니다."""
        results = {}
        if not os.path.exists(self.config.MOUNT_PATH):
            logging.error(f"마운트 경로가 존재하지 않음: {self.config.MOUNT_PATH}")
            return results

        try:
            # -printf '%T@\t%P\n' 
            #   %T@: Epoch seconds (float 형태)
            #   \t: 탭 구분자
            #   %P: 검색 시작점('.')을 제외한 상대 경로
            cmd = [
                'find', '.',
                '-mindepth', '1',
                '-type', 'd',
                '(',
                '-name', '@*', '-o',
                '-name', '.*', '-o',
                '-name', '#recycle',
                ')',
                '-prune',
                '-o',
                '-type', 'd',
                '-printf', r'%T@\t%P\n'
            ]

            result = subprocess.run(
                cmd,
                cwd=self.config.MOUNT_PATH,
                capture_output=True,
                text=True,
                check=True,
                errors='surrogateescape'
            )

            if not result.stdout:
                return results

            # 파이썬 메모리상에서 시간 계산 (NFS stat 병목 제거)
            window_seconds = self._polling_recent_window_mmin() * 60
            current_time = time.time()

            for line in result.stdout.splitlines():
                if not line.strip():
                    continue

                parts = line.split('\t', 1)
                if len(parts) == 2:
                    mtime_str, path = parts
                    try:
                        folder_mtime = float(mtime_str)
                        if full_scan:
                            results[path] = folder_mtime
                        else:
                            # 최근 변경 분(window_seconds) 이내인 경우만 추가
                            if (current_time - folder_mtime) <= window_seconds:
                                results[path] = folder_mtime
                    except ValueError:
                        continue

            return results
        except subprocess.CalledProcessError as e:
            logging.error(f"Folder scan error: {e}")
            self._nfs_status_cache = False
            return results
        except Exception as e:
            logging.error(f"Folder scan error: {e}")
            return results



    def _run_scan_worker(self) -> None:
        """Background worker for folder scanning."""
        try:
            logging.debug("백그라운드 스캔 스레드 시작")
            self._scan_cycle += 1
            full_scan = (self._scan_cycle % self._full_scan_cycle_interval == 0)
            result = self._scan_folders(full_scan=full_scan)
            self._scan_queue.put((result, full_scan))
            logging.debug("백그라운드 스캔 완료 및 결과 큐에 추가")
        except Exception as e:
            logging.error(f"백그라운드 스캔 중 오류 발생: {e}")

    def _update_subfolder_mtimes(self) -> None:
        """모든 서브폴더의 수정 시간을 업데이트하고 삭제된 폴더 제거"""
        start_time = time.time()

        # Use optimized scan
        current_scan = self._scan_folders(full_scan=True)

        # Identify new folders for logging
        new_folders = set(current_scan.keys()) - set(self.previous_mtimes.keys())
        for folder in new_folders:
            logging.debug(f"새 폴더 감지: {folder}")

        # Update cache with current scan results (adds new, updates existing)
        self.previous_mtimes.update(current_scan)

        # Identify and remove deleted folders
        deleted_folders = set(self.previous_mtimes.keys()) - set(current_scan.keys())
        for folder in deleted_folders:
            logging.info(f"폴더 삭제 감지: {folder}")
            # 심볼릭 링크 제거
            self.smb_manager.remove_symlink(folder)
            if folder in self.previous_mtimes:
                del self.previous_mtimes[folder]

        elapsed_time = time.time() - start_time
        logging.debug(
            f"폴더 구조 업데이트 완료 - 걸린 시간: {elapsed_time:.3f}초, 총 폴더: {len(self.previous_mtimes)}개, 새 폴더: {len(new_folders)}개, 삭제된 폴더: {len(deleted_folders)}개")

    def check_modifications(self, current_vm_status: bool = False) -> tuple[list[str], bool, list[str]]:
        """수정 시간이 변경된 서브폴더 목록, VM 시작 필요 여부, 마운트/트랜스코딩 대상 폴더를 반환 (Async)"""
        start_time = time.time()
        changed_folders = []
        should_start_vm = False

        # Check for async scan results
        try:
            current_scan, full_scan = self._scan_queue.get_nowait()

            # 1. Handle Deleted Folders (정기 Full Scan에서만 수행)
            if full_scan:
                deleted_folders = set(self.previous_mtimes.keys()) - set(current_scan.keys())
                for folder in deleted_folders:
                    logging.info(f"폴더 삭제 감지: {folder}")
                    self.smb_manager.remove_symlink(folder)
                    if folder in self.previous_mtimes:
                        del self.previous_mtimes[folder]

            # 2. Handle Updates (New and Modified)
            for path, current_mtime in current_scan.items():
                prev_mtime = self.previous_mtimes.get(path)

                if prev_mtime is None:
                    logging.debug(f"새 폴더 감지: {path}")
                    self.previous_mtimes[path] = current_mtime

                elif current_mtime != prev_mtime:
                    last_modified = datetime.fromtimestamp(current_mtime, self.local_tz).strftime("%Y-%m-%d %H:%M:%S")
                    if self.config.SMB_SHARE_MODE == 'file':
                        logging.debug(f"폴더 수정 시간 변화 감지 ({path}): {last_modified} (파일 공유 모드)")
                    else:
                        logging.info(f"폴더 수정 시간 변화 감지 ({path}): {last_modified}")
                    changed_folders.append(path)
                    self.previous_mtimes[path] = current_mtime

                    if current_mtime > self.last_shutdown_time:
                        if not current_vm_status:
                            should_start_vm = True
                            logging.info(f"VM 시작 조건 충족 - 수정 시간: {last_modified}")
                        else:
                            logging.debug(f"수정 시간 변화 감지되었으나 VM이 이미 실행 중입니다 - 수정 시간: {last_modified}")

            mount_targets = self._filter_mount_targets(changed_folders)
            if self.config.SMB_SHARE_MODE == 'folder':
                for path in mount_targets:
                    self.smb_manager.create_symlink(path)
            else:
                logging.debug("파일 단위 공유 모드이므로 폴링 스캔에 의한 폴더 단위 마운트를 건너뜁니다.")

            if full_scan:
                self._save_scan_cache()

            elapsed_time = time.time() - start_time
            logging.debug(
                f"폴더 수정 시간 확인 완료 (Async) - 걸린 시간: {elapsed_time:.3f}초, 변경된 폴더: {len(changed_folders)}개")

            return changed_folders, should_start_vm, mount_targets

        except queue.Empty:
            pass

        # Trigger new scan if needed
        if self._scan_thread is None or not self._scan_thread.is_alive():
            self._scan_thread = threading.Thread(target=self._run_scan_worker)
            self._scan_thread.daemon = True
            self._scan_thread.start()

        return [], False, []

    def get_monitored_folders(self) -> dict:
        """감시 중인 모든 폴더와 수정 시간, 링크 상태를 반환"""
        folders_with_mtime: dict[str, Optional[float]] = dict(self.previous_mtimes)

        def sort_key(item: tuple[str, Optional[float]]) -> tuple[int, float, str]:
            path, mtime = item
            # mtime가 있는 항목 우선, 이후 최신순, 마지막으로 경로명 순 정렬
            return (0 if mtime is not None else 1, -(mtime or 0.0), path)

        # 파일 단위 공유 모드: links_dir 내 단일 파일 심링크를 직접 스캔하여
        # 1) 어떤 파일이 공유 중인지, 2) 어느 감시 폴더에 속하는지 복원합니다.
        # 심링크 target은 "<MOUNT_PATH>/<subfolder>/<file_name>" 형식이므로,
        # MOUNT_PATH prefix를 제거하여 subfolder와 file_name을 얻습니다.
        active_folders = set()
        file_shares = {}  # file_name -> subfolder
        if self.config.SMB_SHARE_MODE == 'file' and hasattr(self.smb_manager, '_active_links'):
            mount_path = self.config.MOUNT_PATH
            mount_prefix = mount_path.rstrip(os.sep) + os.sep
            links_dir = self.smb_manager.links_dir
            if os.path.isdir(links_dir):
                try:
                    for entry in os.listdir(links_dir):
                        if entry == ".tmp":
                            continue
                        entry_path = os.path.join(links_dir, entry)
                        if not (os.path.lexists(entry_path) and os.path.islink(entry_path)):
                            continue
                        try:
                            target = os.readlink(entry_path)
                        except OSError:
                            continue
                        # target이 MOUNT_PATH 하위인지 확인
                        if target.startswith(mount_prefix):
                            rel = target[len(mount_prefix):]
                            if '/' in rel:
                                subfolder, file_name = rel.rsplit('/', 1)
                                if subfolder and file_name == entry:
                                    file_shares[entry] = subfolder
                except Exception as e:
                    logging.error(f"links_dir 스캔 중 오류: {e}")

            # 어떤 감시 폴더가 자신의 자식 파일을 공유 중인지
            active_folders = {subfolder for subfolder in file_shares.values()}

        monitored_folders = {}
        for path, mtime in sorted(folders_with_mtime.items(), key=sort_key):
            # 실제 심볼릭 링크가 존재하는지 확인 (메모리 캐시 사용)
            is_mounted = False
            is_folder_mount = False
            if self.config.SMB_SHARE_MODE == 'file':
                is_folder_mount = self.smb_manager.is_folder_mount_active(path)
                is_mounted = is_folder_mount or (path in active_folders)
            else:
                is_mounted = self.smb_manager.is_link_active(path)

            mtime_str = datetime.fromtimestamp(mtime, self.local_tz).strftime('%Y-%m-%d %H:%M:%S') if mtime is not None else '-'

            monitored_folders[path] = {
                'mtime': mtime_str,
                'is_mounted': is_mounted,
                'is_folder_mount': is_folder_mount
            }

        # 파일 모드: 실제 공유 중인 개별 파일을 목록에 주입
        if self.config.SMB_SHARE_MODE == 'file' and file_shares:
            for file_name, subfolder in file_shares.items():
                file_path = f"{subfolder}/{file_name}"
                if file_path not in monitored_folders:
                    monitored_folders[file_path] = {
                        'mtime': '-',
                        'is_mounted': True,
                        'is_file': True
                    }

        return monitored_folders

    def _create_links_for_recently_modified(self) -> None:
        """마지막 VM 시작 시간 이후에 수정된 폴더들의 링크 생성"""
        try:
            recently_modified = []
            for path, mtime in self.previous_mtimes.items():
                if mtime > self.last_shutdown_time:
                    recently_modified.append(path)
                    last_modified = datetime.fromtimestamp(mtime, self.local_tz).strftime('%Y-%m-%d %H:%M:%S')
                    logging.info(f"최근 수정된 폴더 감지 ({path}): {last_modified}")

            mount_targets = self._filter_mount_targets(recently_modified)
            if mount_targets:
                logging.info(
                    f"마지막 VM 종료({datetime.fromtimestamp(self.last_shutdown_time, self.local_tz).strftime('%Y-%m-%d %H:%M:%S')}) 이후 수정된 폴더 {len(mount_targets)}개의 링크 처리를 확인합니다.")
                if self.config.SMB_SHARE_MODE == 'folder':
                    for folder in mount_targets:
                        if self.smb_manager.create_symlink(folder):
                            logging.debug(f"초기 링크 생성 성공: {folder}")
                        else:
                            logging.error(f"초기 링크 생성 실패: {folder}")
                else:
                    logging.debug("파일 단위 공유 모드이므로 초기 폴더 단위 마운트를 건너뜁니다.")

                # SMB 공유 활성화
                self.smb_manager.activate_smb_share()

                # VM이 정지 상태이고 최근 수정된 파일이 있는 경우 VM 시작
                if not self.proxmox_api.is_vm_running():
                    logging.info("최근 수정된 폴더가 있어 VM을 시작합니다.")
                    if self.proxmox_api.start_vm():
                        logging.info("VM 시작 성공")
                    else:
                        logging.error("VM 시작 실패")
        except Exception as e:
            logging.error(f"최근 수정된 폴더 링크 생성 중 오류 발생: {e}")

    def _has_direct_changes(self, path: str) -> bool:
        """폴더 내에 최근 수정된 파일이 있는지 확인 (직접적인 변경 여부)"""
        try:
            full_path = os.path.join(self.config.MOUNT_PATH, path)
            if not os.path.exists(full_path):
                return False

            # 디렉토리의 mtime 가져오기
            dir_mtime = os.stat(full_path).st_mtime

            # 디렉토리 내 파일 스캔
            with os.scandir(full_path) as it:
                for entry in it:
                    if entry.is_file():
                        # 파일의 수정 시간이 디렉토리 수정 시간과 매우 가까우면 직접 변경으로 간주 (2초 이내)
                        if abs(entry.stat().st_mtime - dir_mtime) <= 2.0:
                            return True
            return False
        except Exception as e:
            logging.warning(f"직접 변경 확인 중 오류 ({path}): {e}")
            return False

    def _filter_mount_targets(self, folders: list[str]) -> list[str]:
        """변경된 폴더 중 중복 마운트를 방지하고 최적의 폴더 선택"""
        if not folders:
            return []

        folder_set = set(folders)
        lexicographic_paths = sorted(folder_set)

        # 성능 최적화: O(n) 루프 안에서 전체 폴더셋을 다시 순회(O(n^2))하지 않고,
        # 정렬 + 이진 탐색으로 하위 폴더 존재 여부를 O(log n)에 판별한다.
        def has_child_folder(path: str) -> bool:
            path_prefix = path + os.sep
            next_idx = bisect_right(lexicographic_paths, path)
            return next_idx < len(lexicographic_paths) and lexicographic_paths[next_idx].startswith(path_prefix)

        # 상위 폴더부터 처리하기 위해 경로 길이로 정렬 (짧은 순)
        sorted_folders = sorted(folders, key=lambda path: len(path.split(os.sep)))
        final_mounts = set()

        for path in sorted_folders:
            # 1. 이미 선택된 마운트 포인트에 포함되는지 확인 (중복 방지)
            is_covered = False
            for mount in final_mounts:
                if path.startswith(mount + os.sep):
                    is_covered = True
                    break

            if is_covered:
                continue

            # 2. 직접적인 파일 변경이 있는지 확인
            if self._has_direct_changes(path):
                final_mounts.add(path)
            else:
                # 3. 직접 변경이 없다면, 하위 폴더가 변경 목록에 있는지 확인
                has_child_in_set = has_child_folder(path)

                # 하위 폴더가 변경 목록에 없다면(Leaf 노드), 선택해야 함
                # (예: 파일 삭제되거나 감지되지 않은 변경사항 등)
                if not has_child_in_set:
                    final_mounts.add(path)
                # 하위 폴더가 있다면, 하위 폴더에게 처리를 위임 (현재 폴더 스킵)

        return list(final_mounts)

    def check_nfs_status(self) -> bool:
        """NFS 마운트가 정상적으로 되어 있고 접근 가능한지 확인"""
        try:
            if not self.config.NFS_PATH or not self.config.MOUNT_PATH:
                return False

            now = time.monotonic()
            if self._nfs_status_cache is not None and (now - self._nfs_status_checked_at) < self._nfs_status_ttl:
                return self._nfs_status_cache

            is_mounted = _is_nfs_mount_present(self.config.MOUNT_PATH, self.config.NFS_PATH)
            if is_mounted:
                # 실제로 마운트 디렉토리에 접근 가능한지 확인 (Stale file handle / IO stall 감지)
                try:
                    os.stat(self.config.MOUNT_PATH)
                    os.listdir(self.config.MOUNT_PATH)
                except OSError as e:
                    logging.warning(f"NFS 마운트 접근 불가 (Stale 또는 IO 오류): {e}")
                    is_mounted = False

            self._nfs_status_cache = is_mounted
            self._nfs_status_checked_at = now
            return is_mounted
        except Exception as e:
            logging.error(f"NFS 마운트 상태 확인 중 오류: {e}")
            return False

    def keepalive_nfs(self) -> None:
        """NFS attribute 캐시를 따뜻하게 유지하여 IO stall 시 폴더 깜박임 방지

        마운트 경로에 주기적으로 stat()을 수행하여 NFS 클라이언트의 attribute 캐시가
        만료되지 않도록 합니다. 캐시가 유효하면 Samba가 NFS 스톨 중에도
        캐시된 속성으로 SMB 응답을 할 수 있습니다.
        """
        try:
            mount_path = self.config.MOUNT_PATH
            if not mount_path or not os.path.exists(mount_path):
                return

            # 마운트 루트 stat (attribute 캐시 갱신)
            os.stat(mount_path)

            # 활성 심볼릭 링크의 대상 경로도 stat하여 캐시 유지
            for subfolder in list(self.previous_mtimes.keys())[:50]:
                try:
                    full_path = os.path.join(mount_path, subfolder)
                    os.stat(full_path)
                except OSError:
                    pass

            logging.debug("NFS keepalive 완료")
        except Exception as e:
            logging.debug(f"NFS keepalive 실패 (무시): {e}")

    def cleanup_resources(self) -> None:
        """리소스 정리: 활성 심볼릭 링크 제거"""
        # 모든 링크 제거
        self.smb_manager.cleanup_all_symlinks()
        logging.debug("모든 리소스가 정리되었습니다.")


class GShareManager:
    def __init__(self, config: GshareConfig, proxmox_api: ProxmoxAPI, mqtt_manager: Optional[MQTTManager] = None):
        self.config = config
        # 상태 갱신 루프에서 pytz.timezone() 반복 호출을 피하기 위해 1회만 생성해 재사용한다.
        self.local_tz = pytz.timezone(self.config.TIMEZONE)
        self.proxmox_api = proxmox_api
        self.mqtt_manager = mqtt_manager
        self.low_cpu_count = 0
        self.last_action = "프로그램 시작"
        self.restart_required = False
        self.event_relay_last_seen_epoch: Optional[float] = None
        self.event_relay_timeout_seconds = 90
        self.pending_stop_at: Optional[float] = None
        self.last_file_event_time: Optional[float] = None
        self.recent_mount_days: int = 3

        # VM 재부팅 상태
        # - _reboot_in_progress: 재부팅 절차(종료 대기/시작) 진행 중
        # - _last_reboot_attempt: 마지막 재부팅 명령 시각(monotonic). uptime이 0으로
        #   리셋되기 전 체크 주기가 돌아도 중복 재부팅하지 않도록 쿨다운에 사용한다.
        self._reboot_in_progress = False
        self._reboot_lock = threading.Lock()
        self._last_reboot_attempt = 0.0
        self._reboot_cooldown_seconds = 600.0

        # VM 마지막 종료 시간 로드
        self.last_shutdown_time = self._load_last_shutdown_time()

        # NFS 마운트 먼저 시도
        if self.config.NFS_MOUNT_ENABLED:
            self._mount_nfs()
        else:
            logging.info('NFS 마운트 기능이 비활성화되어 있어 마운트를 건너뜁니다.')

        # FolderMonitor 초기화 (NFS 마운트 이후에 수행)
        logging.info("FolderMonitor 초기화 시작")
        self.folder_monitor = FolderMonitor(
            config, proxmox_api, self.last_shutdown_time)
        self.last_shutdown_time_str = datetime.fromtimestamp(
            self.last_shutdown_time, self.local_tz).isoformat()
        logging.info("FolderMonitor 초기화 완료")

        # SMBManager 초기화 (FolderMonitor의 SMBManager를 사용)
        self.smb_manager = self.folder_monitor.smb_manager
        logging.debug("SMBManager 참조 완료")

        # 최근 3일 파일 롤링 트래커 참조
        self.recent_file_tracker = self.folder_monitor.recent_file_tracker

        # Transcoder 초기화
        self.transcoder = Transcoder(config)
        if self.transcoder.enabled:
            logging.info(f"트랜스코딩 활성화됨 (규칙 {len(self.transcoder.rules)}개)")
        else:
            logging.debug("트랜스코딩 비활성화")

        # 상태 업데이트는 initialize() 호출 시 수행
        # 모니터링 방식과 무관하게 초기 스캔은 항상 수행하므로 기본값은 False로 둔다.
        self.initial_scan_in_progress = False
        logging.info(
            f"초기 상태 계산 시작 (monitor_mode={self.config.MONITOR_MODE}, initial_scan_in_progress={self.initial_scan_in_progress})")
        self.current_state = self.update_state(update_monitored_folders=False)
        logging.info("초기 상태 계산 완료")
        logging.debug("GShareManager 객체 생성됨")

    def initialize(self) -> None:
        """GShareManager 초기화 수행 (무거운 작업 포함)"""
        logging.debug("GShareManager 초기화 작업 시작...")

        # FolderMonitor 초기화 (모든 모드에서 비동기 초기 스캔 실행)
        logging.info(f'{self.config.MONITOR_MODE} 모드 초기 스캔을 백그라운드에서 시작합니다.')
        self.initial_scan_in_progress = True
        self._initial_scan_thread = threading.Thread(target=self._run_initial_scan_async, daemon=True)
        self._initial_scan_thread.start()

        # 초기 상태 업데이트
        self.current_state = self.update_state()

        logging.debug("GShareManager 초기화 작업 완료")

    def _run_initial_scan_async(self) -> None:
        """초기 폴더 스캔을 백그라운드에서 수행"""
        logging.info('초기 폴더 스캔(비동기) 시작')
        try:
            self.folder_monitor.initialize()
            logging.info('초기 폴더 스캔(비동기) 완료')
        except Exception as e:
            logging.error(f'초기 폴더 스캔(비동기) 실패: {e}')
        finally:
            self.initial_scan_in_progress = False
            try:
                self.current_state = self.update_state(update_monitored_folders=True)
                if gshare_web_server:
                    gshare_web_server.emit_state_update()
            except Exception as e:
                logging.error(f'비동기 초기 스캔 후 상태 업데이트 실패: {e}')

    def _load_last_shutdown_time(self) -> float:
        """VM 마지막 종료 시간을 로드 (UTC 기준)"""
        try:
            shutdown_file_path = LAST_SHUTDOWN_PATH
            if os.path.exists(shutdown_file_path):
                with open(shutdown_file_path, 'r') as f:
                    return float(f.read().strip())
            else:
                # 파일이 없는 경우 현재 UTC 시간을 저장하고 반환
                current_time = datetime.now(pytz.UTC).timestamp()
                with open(shutdown_file_path, 'w') as f:
                    f.write(str(current_time))
                logging.debug(
                    f"VM 종료 시간 파일이 없어 현재 시간으로 생성: {datetime.fromtimestamp(current_time, self.local_tz).strftime('%Y-%m-%d %H:%M:%S')}")
                return current_time
        except Exception as e:
            # 오류 발생 시 현재 UTC 시간 사용
            current_time = datetime.now(pytz.UTC).timestamp()
            logging.error(f"VM 마지막 종료 시간 로드 실패: {e}, 현재 시간을 사용합니다.")
            return current_time

    def _mount_nfs(self):
        """NFS 마운트 시도"""
        try:
            if not self.config.NFS_PATH:
                logging.warning("NFS 경로가 설정되지 않았습니다.")
                return

            mount_path = self.config.MOUNT_PATH
            nfs_path = self.config.NFS_PATH

            # 마운트 디렉토리가 없으면 생성
            if not os.path.exists(mount_path):
                os.makedirs(mount_path, exist_ok=True)
                logging.debug(f"마운트 디렉토리 생성: {mount_path}")

            # 이미 마운트되어 있는지 확인
            if _is_nfs_mount_present(mount_path, nfs_path):
                try:
                    os.stat(mount_path)
                    os.listdir(mount_path)
                    logging.debug(
                        f"NFS가 이미 정상 마운트되어 있습니다: {nfs_path} -> {mount_path}")
                    return
                except OSError as e:
                    logging.warning(
                        f"기존 NFS 마운트가 비정상 상태(Stale/IO 오류)입니다: {e}. 언마운트 후 재시도합니다.")
                    subprocess.run(['umount', '-f', '-l', mount_path], capture_output=True)
                    time.sleep(1)

            # NFS 마운트 시도
            logging.debug(f"NFS 마운트 시도: {nfs_path} -> {mount_path}")
            mount_cmd = ['mount', '-t', 'nfs', '-o',
                         'nolock,vers=3,hard,timeo=600,retrans=5,actimeo=30', nfs_path, mount_path]
            result = subprocess.run(mount_cmd, capture_output=True, text=True)

            if result.returncode == 0:
                logging.info(f"NFS 마운트 성공: {nfs_path} -> {mount_path}")
            else:
                logging.error(f"NFS 마운트 실패: {result.stderr}")
        except Exception as e:
            logging.error(f"NFS 마운트 중 오류 발생: {e}")

    def _format_uptime(self, seconds: float) -> str:
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)

        if hours > 0:
            return f"{hours}시간 {minutes}분 {secs}초"
        elif minutes > 0:
            return f"{minutes}분 {secs}초"
        else:
            return f"{secs}초"

    def _send_shutdown_webhook(self) -> None:
        # 재부팅 중에는 유휴 종료가 끼어들어 VM을 끄거나 SMB를 내리지 않도록 막는다.
        if self._reboot_in_progress:
            logging.info("재부팅 중이므로 종료 웹훅 전송을 건너뜁니다.")
            return
        if self.proxmox_api.is_vm_running():
            try:
                response = requests.post(
                    self.config.SHUTDOWN_WEBHOOK_URL, timeout=5)
                response.raise_for_status()

                uptime = self.proxmox_api.get_vm_uptime()
                uptime_str = self._format_uptime(
                    uptime) if uptime is not None else "알 수 없음"

                self._run_vm_shutdown_workflow()

                logging.info(f"종료 웹훅 전송 성공, 업타임: {uptime_str}")
                self.pending_stop_at = time.time() + 10
                logging.info("10초 후 VM 종료 명령(qm stop) 전송을 예약했습니다.")

            except Exception as e:
                logging.error(f"종료 웹훅 전송 실패: {e}")
        else:
            logging.info("종료 웹훅을 전송하려했지만 vm이 이미 종료상태입니다.")

    def reboot_vm(self, reason: str = 'manual', force: bool = False) -> bool:
        """VM을 재부팅한다. SMB 공유는 유지한 채 VM만 껐다 켠다.
        호출 즉시 반환하고 실제 재부팅은 백그라운드 스레드에서 진행한다.
        이미 재부팅 중이거나 쿨다운 중이면 아무 일도 하지 않고 False를 반환한다.
        """
        with self._reboot_lock:
            # 재부팅 중복 방지
            if self._reboot_in_progress:
                logging.info("이미 재부팅 절차가 진행 중입니다. 새 요청을 무시합니다.")
                return False

            now = time.monotonic()
            if (not force and self._last_reboot_attempt > 0 and
                    now - self._last_reboot_attempt < self._reboot_cooldown_seconds):
                logging.info(
                    f"마지막 재부팅 명령을 {now - self._last_reboot_attempt:.0f}초 전에 전송했습니다. "
                    f"중복 재부팅을 생략합니다. (쿨다운 {self._reboot_cooldown_seconds:.0f}초)")
                return False

            self._reboot_in_progress = True
            self._last_reboot_attempt = now

        # 자동 재부팅 시 예약된 유휴 종료가 뒤늦게 VM을 꺼버리지 않도록 취소한다.
        self.pending_stop_at = None

        try:
            def _do_reboot():
                try:
                    logging.info(f"=== VM 재부팅 시작 (사유: {reason}) ===")

                    # 1) VM이 실행 중이면 종료 (SMB 공유는 내리지 않는다)
                    if self.proxmox_api.is_vm_running():
                        logging.info("VM 종료 요청 전송 중...")
                        if not self.proxmox_api.stop_vm():
                            logging.error("VM 종료 명령 전송에 실패했습니다.")
                            return

                        # 종료 확인 폴링 (최대 90초)
                        logging.info("VM 종료 대기 중...")
                        for _ in range(30):  # 30 × 3초 = 90초
                            time.sleep(3)
                            if not self.proxmox_api.is_vm_running():
                                logging.info("VM이 종료되었습니다.")
                                break
                        else:
                            logging.warning("VM 종료 타임아웃 (90초). 재부팅을 계속 시도합니다.")
                    else:
                        logging.info("VM이 이미 종료되어 있습니다. 시작 단계로 넘어갑니다.")

                    # 2) VM 시작
                    time.sleep(3)  # 짧은 안정화 대기
                    logging.info("VM 시작 요청 전송 중...")
                    if self.proxmox_api.start_vm():
                        logging.info("=== VM 재부팅 완료 ===")
                    else:
                        logging.error("VM 시작 명령 전송에 실패했습니다.")

                except Exception as e:
                    logging.error(f"재부팅 스레드 오류: {e}")
                finally:
                    self._reboot_in_progress = False
                    # 상태 업데이트
                    if hasattr(self, 'current_state') and self.current_state is not None:
                        self.current_state = self.update_state()

            thread = threading.Thread(target=_do_reboot, daemon=True)
            thread.start()
            return True
        except Exception as e:
            logging.error(f"재부팅 스레드 시작 실패: {e}")
            self._reboot_in_progress = False
            return False

    def check_auto_reboot(self) -> bool:
        """Android VM 가동 시간이 설정값(시간) 이상이면 SMB를 유지한 채 재부팅한다.

        설정값이 0 이하이면 비활성화다. 재부팅 중이거나 쿨다운 중이면 아무 일도 하지 않는다.
        재부팅을 시작했으면 True를 반환한다.
        """
        try:
            hours = float(getattr(self.config, 'VM_AUTO_REBOOT_HOURS', 0) or 0)
        except (TypeError, ValueError):
            hours = 0.0
        if not math.isfinite(hours) or hours <= 0:
            return False

        if not getattr(self.config, 'VM_MONITOR_ENABLED', True):
            return False
        if self._reboot_in_progress:
            return False
        if not self.proxmox_api.is_vm_running():
            return False

        uptime = self.proxmox_api.get_vm_uptime()
        if uptime is None or uptime < hours * 3600:
            return False

        logging.info(
            f"안드로이드 VM 가동 시간이 {uptime / 3600:.1f}시간입니다. "
            f"(자동 재부팅 임계값 {hours:g}시간 초과) SMB는 유지한 채 VM만 재부팅합니다.")
        started = self.reboot_vm(reason=f"가동 {hours:g}시간 초과")
        if started:
            self.last_action = f"자동 재부팅 ({hours:g}시간 초과)"
            # 유휴 종료 카운터가 남아 재부팅 직후 VM을 다시 끄지 않도록 초기화한다.
            self.low_cpu_count = 0
        return started

    def _should_deactivate_smb(self, last_vm_status: Optional[bool], current_vm_status: bool) -> bool:
        """VM 종료 감지 시 SMB 공유를 내려야 하는지 판단한다.

        재부팅 절차 중에는 VM이 잠시 stopped가 되므로 SMB를 유지한다.
        """
        if self._reboot_in_progress:
            return False
        return last_vm_status is not None and last_vm_status != current_vm_status and not current_vm_status

    def _run_vm_shutdown_workflow(self) -> None:
        """VM 종료 시 공통 후처리(종료시각 기록, SMB 비활성화)를 실행한다."""
        # 재부팅 중에는 SMB를 유지하고 종료 시각도 기록하지 않는다.
        if self._reboot_in_progress:
            logging.info("재부팅 중이므로 VM 종료 후처리(SMB 비활성화)를 건너뜁니다.")
            return

        # VM 종료 시간 저장
        self.save_last_shutdown_time()

        # VM 종료 시 모든 SMB 공유 비활성화
        if self.smb_manager.deactivate_smb_share():
            # SMB 비활성화 후 상태 즉시 업데이트
            if hasattr(self, 'current_state') and self.current_state is not None:
                self.current_state.smb_running = False
            logging.info("SMB 공유 비활성화 완료 및 상태 업데이트")
        else:
            logging.error("SMB 공유 비활성화 실패")

    def _process_pending_stop(self) -> None:
        """예약된 VM stop 명령이 있으면 단일 스레드에서 처리한다."""
        if self.pending_stop_at is None:
            return

        if time.time() < self.pending_stop_at:
            return

        try:
            if not self.proxmox_api.is_vm_running():
                logging.info("예약된 stop 시점에 VM이 이미 종료되어 stop 전송을 생략합니다.")
                self.pending_stop_at = None
                return

            if self.proxmox_api.stop_vm():
                logging.info("예약된 VM 종료 명령(qm stop) 전송 성공")
                self.pending_stop_at = None
            else:
                self.pending_stop_at = time.time() + 5
                logging.warning("VM 종료 명령(qm stop) 전송 실패, 5초 후 재시도합니다.")
        except Exception as e:
            self.pending_stop_at = time.time() + 5
            logging.error(f"예약된 VM 종료 명령 처리 중 오류: {e}")

    def update_folder_mount_state(self, folder_path: str, is_mounted: bool) -> None:
        """특정 폴더의 마운트 상태만 업데이트 (효율적인 상태 업데이트)"""
        try:
            logging.debug(f"폴더 '{folder_path}'의 마운트 상태를 '{is_mounted}'로 업데이트합니다.")
            
            # 기존 monitored_folders가 있는지 확인
            if hasattr(self, 'current_state') and self.current_state is not None:
                # folder_path가 monitored_folders에 있는지 확인
                if folder_path in self.current_state.monitored_folders:
                    # 해당 폴더의 마운트 상태만 업데이트
                    self.current_state.monitored_folders[folder_path]['is_mounted'] = is_mounted
                    logging.debug(f"폴더 '{folder_path}'의 마운트 상태가 '{is_mounted}'로 업데이트되었습니다.")
                else:
                    logging.debug(f"폴더 '{folder_path}'가 monitored_folders에 없어 전체 상태를 업데이트합니다.")
                    # 폴더가 monitored_folders에 없는 경우 (예: 파일 단위 마운트 시 파일 경로가 넘어온 경우),
                    # 전체 상태를 업데이트하면서 monitored_folders의 마운트 상태도 다시 계산합니다.
                    self.current_state = self.update_state(update_monitored_folders=True)
            else:
                logging.debug("current_state가 초기화되지 않아 전체 상태를 업데이트합니다.")
                # current_state가 초기화되지 않은 경우, 전체 상태 업데이트
                self.current_state = self.update_state()
                
            # SMB 상태 업데이트
            if hasattr(self, 'smb_manager'):
                try:
                    # SMB 실제 상태 확인
                    smb_status = self.smb_manager.check_smb_status()
                    # 현재 상태와 다른 경우에만 로그 출력 및 업데이트
                    if hasattr(self.current_state, 'smb_running') and self.current_state.smb_running != smb_status:
                        logging.debug(f"SMB 상태가 '{self.current_state.smb_running}'에서 '{smb_status}'로 변경되었습니다.")
                    # 상태 업데이트
                    self.current_state.smb_running = smb_status
                except Exception as e:
                    logging.error(f"SMB 상태 확인 실패: {e}")
                    
        except Exception as e:
            logging.error(f"폴더 마운트 상태 업데이트 실패: {e}")
            # 오류 발생 시 전체 상태 업데이트 (monitored_folders는 업데이트 안 함)
            self.current_state = self.update_state(update_monitored_folders=False)


    def add_file_event(self, file_path: str, event_date_str: Optional[str] = None) -> None:
        """최근 3일 메모리 파일 집합에 파일 추가"""
        self.folder_monitor.add_file_event(file_path, event_date_str)

    def get_recent_files(self, current_date_str: Optional[str] = None) -> set[str]:
        """최근 3일간 이벤트가 발생한 파일 집합 반환"""
        return self.folder_monitor.get_recent_files(current_date_str)

    def prune_old_dates(self, current_date_str: Optional[str] = None) -> None:
        """3일 이전 날짜의 파일 집합 정리"""
        self.folder_monitor.prune_old_dates(current_date_str)

    def handle_folder_event(self, folder_path: str, file_name: Optional[str] = None) -> tuple[bool, str]:
        """NAS 이벤트 기반으로 전달된 폴더/파일을 즉시 처리"""
        if not self.config.EVENT_ENABLED:
            return False, '이벤트 수신 기능이 비활성화되어 있습니다.'

        try:
            normalized = (folder_path or '').strip().strip('/')
            if normalized == '.':
                normalized = ''

            if not normalized and not file_name:
                return False, '폴더 경로가 비어 있습니다.'

            # 방어적 코드: 설정 제약 검증 및 강제 보정
            share_mode = self.config.SMB_SHARE_MODE
            if share_mode == 'file' and self.config.MONITOR_MODE != 'event':
                logging.warning("공유 모드가 'file'이지만 감시 방식이 'event'가 아닙니다. 강제로 'folder' 모드로 처리합니다.")
                share_mode = 'folder'

            event_mtime = time.time()
            if normalized:
                self.folder_monitor.previous_mtimes[normalized] = event_mtime
                self.folder_monitor._save_scan_cache()
            mount_targets = self.folder_monitor._filter_mount_targets([normalized]) if normalized else []
            if not mount_targets and normalized:
                mount_targets = [normalized]

            # 파일 이벤트 시간 갱신
            if file_name:
                self.last_file_event_time = time.time()

            recent_files = set()
            if file_name:
                # 1. 파일의 normalized full path 계산
                full_path = os.path.normpath(os.path.join(self.config.MOUNT_PATH, normalized, file_name)).replace('\\', '/')
                # 2. 최근 3일 메모리 set에 추가
                self.folder_monitor.add_file_event(full_path)
                # 3. 최근 3일간의 전체 파일 집합 가져오기
                recent_files = self.folder_monitor.get_recent_files()
                logging.info(f"최근 3일 이벤트 파일 집합 (총 {len(recent_files)}개): {recent_files}")

                if share_mode == 'file':
                    # 4. SMB 공유 대상을 최근 3일간의 전체 파일 집합으로 갱신
                    success_count, fail_count = self.smb_manager.sync_file_symlinks(recent_files)
                    logging.info(f"SMB 파일 심링크 갱신 완료 (성공: {success_count}개, 스킵/실패: {fail_count}개)")
                else:
                    for folder in mount_targets:
                        self.smb_manager.create_symlink(folder)
            else:
                for folder in mount_targets:
                    self.smb_manager.create_symlink(folder)

            if share_mode == 'file' and file_name:
                if self.smb_manager.check_smb_status():
                    self.last_action = f"SMB 파일 공유 갱신(최근 3일 {len(recent_files)}개): {file_name}"
                else:
                    self.last_action = f"SMB 공유 대상 없음 또는 비활성화: {file_name}"
            elif mount_targets:
                if self.smb_manager.check_smb_status():
                    logging.debug('SMB 공유가 이미 활성화되어 있어 재시작을 생략합니다.')
                elif self.smb_manager.activate_smb_share():
                    self.last_action = f"SMB 공유 활성화(이벤트): {', '.join(mount_targets)}"

            if not self.proxmox_api.is_vm_running():
                self.last_action = 'VM 시작(이벤트)'
                if self.proxmox_api.start_vm():
                    logging.info('VM 시작 성공 (이벤트 기반)')
                else:
                    logging.error('VM 시작 실패 (이벤트 기반)')

            ret_detail = ', '.join(mount_targets) if mount_targets else normalized
            if file_name:
                ret_detail = f"{ret_detail} ({file_name})" if ret_detail else file_name
            return True, ret_detail
        except Exception as e:
            logging.error(f'이벤트 처리 실패: {e}')
            return False, str(e)

    def bulk_mount_recent(self, days: int) -> tuple[bool, str]:
        """최근 N일 내 수정된 폴더를 SMB 공유 대상으로만 반영한다. (Android VM은 건드리지 않음)
        days가 0 이하이면 self.recent_mount_days 값을 사용한다."""
        if days is None or days <= 0:
            days = self.recent_mount_days
        if days <= 0:
            days = 3
        try:
            threshold_epoch = time.time() - (days * 86400)
            recent_folders = [
                path for path, mtime in self.folder_monitor.previous_mtimes.items()
                if mtime and mtime >= threshold_epoch
            ]
            mount_targets = self.folder_monitor._filter_mount_targets(recent_folders)

            mounted_folders: list[str] = []
            failed_folders: list[str] = []
            for folder in mount_targets:
                if self.smb_manager.create_symlink(folder):
                    mounted_folders.append(folder)
                else:
                    failed_folders.append(folder)

            if mounted_folders:
                self.smb_manager.activate_smb_share()

            self.last_action = (
                f"일괄 공유({days}일 이내, MQTT/API): {len(mounted_folders)}개 공유, "
                f"{len(failed_folders)}개 실패"
            )
            logging.info(self.last_action)
            detail = f"성공 {len(mounted_folders)}개" + (f", 실패 {len(failed_folders)}개" if failed_folders else "")
            return True, detail
        except Exception as e:
            logging.error(f"bulk_mount_recent 실행 실패: {e}")
            return False, str(e)

    def handle_mqtt_command(self, command: str, payload: Optional[dict] = None) -> None:
        """MQTT 명령 처리"""
        if command == "bulk_mount_recent":
            # payload에 days가 있으면 우선 사용, 없거나 무효하면 self.recent_mount_days 사용
            days = 0
            if payload and isinstance(payload.get("days"), int) and payload["days"] > 0:
                days = payload["days"]
            ok, detail = self.bulk_mount_recent(days=days)
            logging.info(f"MQTT 수신 bulk_mount_recent(days={days or self.recent_mount_days}): {ok}, {detail}")
        elif command == "android_vm_on":
            if not self.proxmox_api.is_vm_running():
                success = self.proxmox_api.start_vm()
                self.last_action = f"Android VM ON (MQTT): {'성공' if success else '실패'}"
            else:
                self.last_action = "Android VM ON (MQTT): 이미 실행 중"
            logging.info(self.last_action)
            # 상태 강제 업데이트 전송
            self.current_state = self.update_state(update_monitored_folders=False)
            if self.mqtt_manager:
                self.mqtt_manager.publish_state(self.current_state)
        else:
            logging.warning(f"지원하지 않는 MQTT 명령: {command}")

    def handle_number_set(self, entity_id: str, value: float) -> None:
        """MQTT number 엔티티 set 수신 시 처리"""
        if entity_id == "recent_mount_days":
            try:
                v = int(value)
                if v <= 0 or v > 3650:
                    logging.warning(f"recent_mount_days 범위 오류: {v} (1~3650)")
                    return
                self.recent_mount_days = v
                logging.info(f"recent_mount_days 갱신: {v}")
            except (TypeError, ValueError):
                logging.warning(f"recent_mount_days 변환 실패: {value}")
        elif entity_id == "auto_reboot_hours":
            try:
                v = float(value)
                if not math.isfinite(v) or v < 0 or v > 720:
                    logging.warning(f"auto_reboot_hours 범위 오류: {v} (0~720)")
                    return
                self.config.VM_AUTO_REBOOT_HOURS = v
                try:
                    GshareConfig.update_yaml_config({'VM_AUTO_REBOOT_HOURS': v})
                except Exception as ce:
                    logging.error(f"auto_reboot_hours 설정 저장 실패: {ce}")
                logging.info(f"auto_reboot_hours 갱신: {v:g}시간")
            except (TypeError, ValueError):
                logging.warning(f"auto_reboot_hours 변환 실패: {value}")
        else:
            logging.debug(f"처리되지 않은 number 엔티티: {entity_id}")

    def touch_event_relay(self) -> None:
        """이벤트 릴레이의 마지막 신호 수신 시각을 업데이트한다."""
        self.event_relay_last_seen_epoch = time.time()

    def _get_event_relay_status(self) -> tuple[str, str]:
        """event 모드에서 릴레이 상태(ON/OFF/UNKNOWN)와 마지막 수신 시각을 반환한다."""
        if self.config.MONITOR_MODE != 'event':
            return 'N/A', '-'

        if self.event_relay_last_seen_epoch is None:
            return 'UNKNOWN', '-'

        elapsed = time.time() - self.event_relay_last_seen_epoch
        relay_status = 'ON' if elapsed <= self.event_relay_timeout_seconds else 'OFF'
        relay_last_seen = datetime.fromtimestamp(
            self.event_relay_last_seen_epoch, self.local_tz).isoformat()
        return relay_status, relay_last_seen

    def update_state(self, update_monitored_folders=True) -> State:
        try:
            logging.debug(f"상태 업데이트, update_monitored_folders: {update_monitored_folders}")
            previous_state = getattr(self, 'current_state', None)
            current_time_str = (datetime.now(self.local_tz).isoformat() 
                                if update_monitored_folders or previous_state is None
                                else getattr(previous_state, 'last_check_time', '-'))

            vm_running = self.proxmox_api.is_vm_running()
            cpu_usage = self.proxmox_api.get_cpu_usage() or 0.0
            uptime = self.proxmox_api.get_vm_uptime()
            uptime_str = self._format_uptime(
                uptime) if uptime is not None else "알 수 없음"

            # 필요한 속성들이 초기화되었는지 확인
            last_shutdown_time = getattr(self, 'last_shutdown_time_str', '-')
            monitored_folders = {}
            smb_running = False
            nfs_mounted = False

            # monitored_folders 업데이트 여부 확인
            if not update_monitored_folders:
                # 초기 상태 계산 포함: 강제 스캔 없이 이전 값만 재사용(없으면 빈 값 유지)
                if previous_state is not None:
                    monitored_folders = getattr(previous_state, 'monitored_folders', {})
            elif hasattr(self, 'folder_monitor'):
                try:
                    monitored_folders = self.folder_monitor.get_monitored_folders()
                except Exception as e:
                    logging.error(f"폴더 모니터 정보 가져오기 실패: {e}")

            if hasattr(self, 'folder_monitor'):
                try:
                    nfs_mounted = self.folder_monitor.check_nfs_status()
                except Exception as e:
                    logging.error(f"NFS 상태 확인 실패: {e}")

            if hasattr(self, 'smb_manager'):
                try:
                    smb_running = self.smb_manager.check_smb_status()
                except Exception as e:
                    logging.error(f"SMB 상태 확인 실패: {e}")
                    # 오류 발생 시 상태 유지 (이전 상태가 있으면 사용)
                    if previous_state is not None:
                        smb_running = getattr(previous_state, 'smb_running', False)

            relay_status, relay_last_seen = self._get_event_relay_status()

            current_state = State(
                last_check_time=current_time_str,
                vm_running=vm_running,
                cpu_usage=round(cpu_usage, 2),
                last_action=self.last_action,
                cpu_threshold=self.config.CPU_THRESHOLD,
                low_cpu_count=self.low_cpu_count,
                threshold_count=self.config.THRESHOLD_COUNT,
                uptime=uptime_str,
                last_shutdown_time=last_shutdown_time,
                monitored_folders=monitored_folders,
                smb_running=smb_running,
                check_interval=self.config.CHECK_INTERVAL,
                nfs_mounted=nfs_mounted,
                monitor_mode=self.config.MONITOR_MODE,
                initial_scan_in_progress=getattr(self, 'initial_scan_in_progress', False),
                relay_status=relay_status,
                relay_last_seen=relay_last_seen,
                gshare_enabled=self.config.GSHARE_ENABLED,
                mqtt_enabled=self.config.MQTT_ENABLED,
                nfs_mount_enabled=self.config.NFS_MOUNT_ENABLED,
                polling_enabled=self.config.POLLING_ENABLED,
                event_enabled=self.config.EVENT_ENABLED,
                smb_enabled=self.config.SMB_ENABLED,
                vm_monitor_enabled=self.config.VM_MONITOR_ENABLED,
                recent_mount_days=self.recent_mount_days
            )
            return current_state
        except Exception as e:
            logging.error(f"상태 업데이트 실패: {e}")
            # 현재 시간을 다시 계산
            current_time_str = datetime.now(self.local_tz).isoformat()
            return State(
                last_check_time=current_time_str,
                vm_running=False,
                cpu_usage=0.0,
                cpu_threshold=0.0,
                last_action="상태 업데이트 실패",
                low_cpu_count=0,
                threshold_count=0,
                uptime="알 수 없음",
                last_shutdown_time="-",
                monitored_folders={},
                smb_running=False,
                check_interval=60,  # 기본값 60초
                monitor_mode='event',
                initial_scan_in_progress=False,
                relay_status='UNKNOWN',
                relay_last_seen='-',
                gshare_enabled=True,
                mqtt_enabled=True,
                nfs_mount_enabled=True,
                polling_enabled=True,
                event_enabled=True,
                smb_enabled=True,
                vm_monitor_enabled=True,
                recent_mount_days=3
            )

    def monitor(self) -> None:
        last_vm_status = None  # VM 상태 변화 감지를 위한 변수
        count = 0
        while True:
            try:
                # 다음 실행 시간 계산 (현재 시간 + 체크 간격)
                next_run_time = time.time() + self.config.CHECK_INTERVAL
                
                update_log_level()

                # 전체 기능 활성화 여부 확인
                if not self.config.GSHARE_ENABLED:
                    logging.debug('GShare 전체 기능이 비활성화되어 있습니다.')
                    self.current_state = self.update_state(update_monitored_folders=False)
                    if gshare_web_server:
                        gshare_web_server.emit_state_update()
                    time.sleep(self.config.CHECK_INTERVAL)
                    continue
                logging.debug(f"모니터링 루프 Count:{count}")
                count += 1

                # NFS attribute 캐시 keepalive (HDD IO stall 시 폴더 깜박임 방지)
                if self.config.NFS_MOUNT_ENABLED and hasattr(self, 'folder_monitor'):
                    try:
                        self.folder_monitor.keepalive_nfs()
                    except Exception as e:
                        logging.debug(f"NFS keepalive 오류 (무시): {e}")

                # NFS 마운트 상태 확인 및 비정상(Stale/미마운트) 시 자동 복구
                if self.config.NFS_MOUNT_ENABLED and hasattr(self, 'folder_monitor'):
                    try:
                        if not self.folder_monitor.check_nfs_status():
                            logging.warning("NFS 마운트가 비정상(Stale 또는 미마운트) 상태입니다. 자동 재마운트를 시도합니다.")
                            self._mount_nfs()
                    except Exception as e:
                        logging.error(f"NFS 자동 재마운트 검사 중 오류: {e}")
                # VM 상태 확인
                current_vm_status = False
                if self.config.VM_MONITOR_ENABLED:
                    try:
                        current_vm_status = self.proxmox_api.is_vm_running()
                    except Exception as e:
                        logging.error(f'VM 상태 확인 중 오류: {e}')

                # VM 상태가 변경되었고, 현재 종료 상태인 경우
                # (자동 재부팅으로 잠시 멈춘 경우에는 SMB를 내리지 않는다)
                if self._should_deactivate_smb(last_vm_status, current_vm_status):
                    logging.info("VM이 종료되어 SMB 공유를 비활성화합니다.")
                    if self.smb_manager.deactivate_smb_share():
                        # SMB 비활성화 후 상태 즉시 업데이트
                        if hasattr(self, 'current_state') and self.current_state is not None:
                            self.current_state.smb_running = False
                        logging.info("SMB 공유 비활성화 완료 및 상태 업데이트")
                    else:
                        logging.error("SMB 공유 비활성화 실패")

                last_vm_status = current_vm_status

                if self.config.POLLING_ENABLED:
                    try:
                        logging.debug("폴더 수정 시간 변화 확인 중")
                        changed_folders, should_start_vm, mount_targets = self.folder_monitor.check_modifications(current_vm_status)
                        if changed_folders:
                            # 변경된 폴더에 대해 트랜스코딩 실행 (SMB 활성화 전)
                            if self.transcoder.enabled:
                                # 성능 최적화: 변경된 폴더만 정확히 타겟팅하여 비재귀 스캔 (거대 서브트리 스캔 방지)
                                transcode_targets = changed_folders
                                for folder in transcode_targets:
                                    try:
                                        folder_full_path = os.path.join(self.config.MOUNT_PATH, folder)
                                        self.transcoder.process_folder_blocking(folder_full_path, recursive=False)
                                    except Exception as te:
                                        logging.error(f"트랜스코딩 오류 ({folder}): {te}")

                            # SMB가 비활성 상태일 때만 공유 활성화(활성 상태 재시작 방지)
                            if mount_targets and self.config.SMB_ENABLED:
                                if self.smb_manager.check_smb_status():
                                    logging.debug("SMB 공유가 이미 활성화되어 있어 재시작을 생략합니다.")
                                elif self.smb_manager.activate_smb_share():
                                    self.last_action = f"SMB 공유 활성화: {', '.join(changed_folders)}"

                            # VM이 정지 상태이고 최근 수정된 파일이 있는 경우에만 시작
                            # current_vm_status는 위에서 읽은 뒤 트랜스코딩 등으로 오래되었을 수 있지만,
                            # start_vm()이 시작 직전 실제 상태를 다시 조회해 중복 start를 걸러낸다.
                            if self.config.VM_MONITOR_ENABLED and not current_vm_status and should_start_vm:
                                self.last_action = "VM 시작"
                                if self.proxmox_api.start_vm():
                                    logging.info("VM 시작 성공")
                                else:
                                    logging.error("VM 시작 실패")
                    except Exception as e:
                        logging.error(f"파일시스템 모니터링 중 오류: {e}")
                else:
                    logging.debug("폴링 모드가 비활성화되어 있어 폴더 스캔을 건너뜁니다.")

                try:
                    self._process_pending_stop()

                    if self.config.VM_MONITOR_ENABLED:
                        # 설정된 시간 이상 가동 시 SMB는 유지한 채 VM만 자동 재부팅
                        try:
                            self.check_auto_reboot()
                        except Exception as ue:
                            logging.error(f"VM 업타임 체크 중 오류: {ue}")

                    if (self.config.VM_MONITOR_ENABLED and not self._reboot_in_progress
                            and self.proxmox_api.is_vm_running()):
                        cpu_usage = self.proxmox_api.get_cpu_usage()
                        if cpu_usage is not None:
                            logging.debug(f"현재 CPU 사용량: {cpu_usage}%")
                            if cpu_usage < self.config.CPU_THRESHOLD:
                                self.low_cpu_count += 1
                                logging.debug(
                                    f"낮은 CPU 사용량 카운트: {self.low_cpu_count}/{self.config.THRESHOLD_COUNT}")
                                if self.low_cpu_count >= self.config.THRESHOLD_COUNT:
                                    # 마지막 파일 이벤트 수신 후 30분(1800초) 유예 검사
                                    if self.last_file_event_time is not None and (time.time() - self.last_file_event_time) < 1800:
                                        remaining = 1800 - (time.time() - self.last_file_event_time)
                                        logging.info(f"마지막 파일 이벤트 수신 후 30분이 지나지 않아 VM 종료를 유예합니다. (남은 시간: {remaining:.1f}초)")
                                        self.low_cpu_count = self.config.THRESHOLD_COUNT
                                    else:
                                        self.last_action = "종료 웹훅 전송"
                                        self._send_shutdown_webhook()
                                        self.low_cpu_count = 0
                            else:
                                self.low_cpu_count = 0
                except Exception as e:
                    logging.error(f"VM 모니터링 중 오류: {e}")

                try:
                    # 상태 업데이트
                    self.current_state = self.update_state(update_monitored_folders=True)

                    # 웹 서버를 통해 소켓으로 상태 업데이트 전송
                    if gshare_web_server:
                        gshare_web_server.emit_state_update()
                        # 로그도 주기적으로 업데이트 (모든 루프마다 업데이트)
                        gshare_web_server.emit_log_update()

                    # MQTT 상태 업데이트 전송
                    if self.mqtt_manager:
                        self.mqtt_manager.publish_state(self.current_state)

                except Exception as e:
                    logging.error(f"상태 업데이트 중 오류: {e}")
                
                # 다음 실행 시간까지 남은 시간 계산
                sleep_time = next_run_time - time.time()
                
                # 작업이 체크 간격보다 오래 걸린 경우 로그 기록
                if sleep_time <= 0:
                    logging.warning(f"체크 간격이 너무 짧습니다. 모니터링 작업이 체크 간격({self.config.CHECK_INTERVAL}초)보다 {abs(sleep_time):.2f}초 더 걸렸습니다.")
                    continue  # 즉시 다음 루프 실행
                
                # 남은 시간 대기(예약된 VM stop 시점이 더 이르면 그 시점까지만 대기)
                sleep_until = next_run_time
                if self.pending_stop_at is not None:
                    sleep_until = min(sleep_until, self.pending_stop_at)

                dynamic_sleep = max(0, sleep_until - time.time())
                if dynamic_sleep > 0:
                    time.sleep(dynamic_sleep)

            except Exception as e:
                logging.error(f"모니터링 루프에서 예상치 못한 오류 발생: {e}")
                
                # 오류 발생 시에도 다음 스케줄 유지를 위해 남은 시간 계산
                remaining_time = max(0, next_run_time - time.time())
                if remaining_time > 0:
                    time.sleep(remaining_time)
                else:
                    # 이미 다음 실행 시간이 지났다면 짧은 시간만 대기 후 재시도
                    time.sleep(1)  # 1초 대기 후 재시도


    def _update_nfs_mount_state(self) -> None:
        "설정에 따라 NFS 마운트 상태를 업데이트합니다."
        if self.config.NFS_MOUNT_ENABLED:
            logging.info("NFS 마운트 활성화: 마운트 시도 중...")
            self._mount_nfs()
        else:
            logging.info("NFS 마운트 비활성화: 마운트 해제 시도 중...")
            try:
                if self.config.MOUNT_PATH:
                    subprocess.run(['umount', '-f', self.config.MOUNT_PATH], check=False)
                    logging.info(f"NFS 마운트 해제 완료: {self.config.MOUNT_PATH}")
            except Exception as e:
                logging.error(f"NFS 마운트 해제 중 오류: {e}")

    def _update_smb_state(self) -> None:
        "설정에 따라 SMB 상태를 업데이트합니다."
        if self.config.SMB_ENABLED:
            logging.info("SMB 활성화: 필요한 경우 시작됩니다.")
            # 강제로 시작하진 않고 활성화 플래그만 켬 (실제 시작은 trigger가 있을 때)
            # 하지만 이미 실행 중이라면 유지
            pass
        else:
            logging.info("SMB 비활성화: 서비스 중지 중...")
            self.smb_manager.deactivate_smb_share()

    def save_last_shutdown_time(self) -> None:
        """현재 시간을 VM 마지막 종료 시간으로 저장 (UTC 기준)"""
        try:
            # UTC 기준 현재 시간
            current_time = datetime.now(pytz.UTC).timestamp()
            shutdown_file_path = LAST_SHUTDOWN_PATH
            with open(shutdown_file_path, 'w') as f:
                f.write(str(current_time))
            self.last_shutdown_time = current_time
            # 폴더 모니터의 last_shutdown_time도 업데이트
            if hasattr(self, 'folder_monitor') and self.folder_monitor is not None:
                self.folder_monitor.last_shutdown_time = current_time
            self.last_shutdown_time_str = datetime.fromtimestamp(
                current_time, self.local_tz).isoformat()
            logging.info(f"VM 종료 시간 저장됨: {self.last_shutdown_time_str}")
        except Exception as e:
            logging.error(f"VM 종료 시간 저장 실패: {e}")


def setup_logging():
    """기본 로깅 설정을 초기화"""
    # config.yaml에서 로그 레벨 확인
    yaml_path = CONFIG_PATH
    log_level = 'INFO'  # 기본값

    try:
        if os.path.exists(yaml_path):
            with open(yaml_path, 'r', encoding='utf-8') as f:
                yaml_config = yaml.safe_load(f)
            if yaml_config and 'log_level' in yaml_config:
                log_level = yaml_config['log_level']
        else:
            # 없으면 환경 변수에서 가져옴
            log_level = os.getenv('LOG_LEVEL', 'INFO')
    except Exception as e:
        print(f"로그 레벨 로드 실패: {e}")
        log_level = os.getenv('LOG_LEVEL', 'INFO')

    # 환경 변수 설정 (다른 모듈에서 참조할 수 있도록)
    os.environ['LOG_LEVEL'] = log_level

    # 로그 디렉토리 확인 및 생성
    log_dir = LOG_DIR
    os.makedirs(log_dir, exist_ok=True)
    log_file = LOG_FILE_PATH

    # 로거 및 포맷터 설정
    formatter = logging.Formatter(
        fmt='%(asctime)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    # 기본 시간대를 'Asia/Seoul'로 설정
    formatter.converter = lambda *args: datetime.now(
        tz=pytz.timezone('Asia/Seoul')).timetuple()

    # 루트 로거 설정
    logger = logging.getLogger()
    logger.setLevel(getattr(logging, log_level))

    # 기존 핸들러 제거
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)

    # 콘솔 출력용 핸들러
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    # 파일 로깅 핸들러
    try:
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=5*1024*1024,  # 5MB
            backupCount=3,
            encoding='utf-8'
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except Exception as e:
        logger.error(f"로그 파일 설정 중 오류 발생: {e}")

    return logger


def update_log_level():
    """로그 레벨을 동적으로 업데이트"""

    log_level = os.getenv('LOG_LEVEL', 'INFO')

    # 로거 레벨 설정
    logging.getLogger().setLevel(getattr(logging, log_level))

    # 모든 로거에 동일한 레벨 적용 (추가)
    for logger_name in logging.root.manager.loggerDict:
        logging.getLogger(logger_name).setLevel(getattr(logging, log_level))

    # urllib3와 requests 라이브러리의 로깅 레벨은 항상 WARNING으로 유지
    logging.getLogger('urllib3').setLevel(logging.WARNING)
    logging.getLogger('urllib3.connectionpool').setLevel(logging.WARNING)
    logging.getLogger('urllib3.connection').setLevel(logging.WARNING)
    logging.getLogger('urllib3.poolmanager').setLevel(logging.WARNING)
    logging.getLogger('urllib3.util.retry').setLevel(logging.WARNING)
    logging.getLogger('requests').setLevel(logging.WARNING)
    logging.getLogger('requests.packages.urllib3').setLevel(logging.WARNING)

    # socketIO와 engineIO의 로깅 레벨도 WARNING으로 설정
    logging.getLogger('socketio').setLevel(logging.WARNING)
    logging.getLogger('socketio.server').setLevel(logging.WARNING)
    logging.getLogger('engineio').setLevel(logging.WARNING)
    logging.getLogger('engineio.server').setLevel(logging.WARNING)


def update_timezone(timezone='Asia/Seoul'):
    """로깅 시간대 설정 업데이트"""
    try:
        # 모든 핸들러의 포맷터 업데이트
        for handler in logging.getLogger().handlers:
            if handler.formatter:
                handler.formatter.converter = lambda *args: datetime.now(
                    tz=pytz.timezone(timezone)).timetuple()
        logging.debug(f"로깅 시간대가 '{timezone}'으로 업데이트되었습니다.")
    except Exception as e:
        logging.error(f"로깅 시간대 업데이트 중 오류 발생: {e}")


def check_config_complete():
    """설정이 완료되었는지 확인"""
    logging.debug("설정 완료 여부 확인 시작")
    try:
        # 모든 실행이 Docker 환경에서 이루어진다고 가정
        config_path = CONFIG_PATH
        init_flag_path = INIT_FLAG_PATH

        # 초기화 완료 플래그 확인
        init_flag_exists = os.path.exists(init_flag_path)

        # 설정 파일 존재 확인
        config_exists = os.path.exists(config_path)

        # 두 파일 중 하나라도 없으면 설정이 완료되지 않은 것으로 판단
        if not config_exists or not init_flag_exists:
            logging.info("설정 파일 또는 초기화 플래그가 없습니다. 설정이 완료되지 않았습니다.")
            return False

        # 파일 수정 시간 비교
        try:
            # config.yaml 파일의 수정 시간
            config_mtime = os.path.getmtime(config_path)

            # init_flag 파일의 내용에서 시간 읽기
            with open(init_flag_path, 'r') as f:
                init_flag_time_str = f.read().strip()

            # init_flag 파일이 비어있거나 형식이 잘못된 경우
            if not init_flag_time_str:
                logging.warning("초기화 플래그 파일이 비어있습니다.")
                return False

            try:
                # 문자열을 datetime 객체로 변환
                init_flag_time = datetime.strptime(
                    init_flag_time_str, '%Y-%m-%d %H:%M:%S')
                config_time = datetime.fromtimestamp(config_mtime)

                # 초기화 플래그 시간이 config 파일 수정 시간보다 이후인지 확인
                is_valid = init_flag_time >= config_time

                if not is_valid:
                    logging.debug("설정 파일이 초기화 완료 이후에 수정되었습니다. 재설정이 필요합니다.")
                    return False

            except ValueError as e:
                logging.error(f"초기화 플래그 시간 형식 오류: {e}")
                # 시간 형식 오류의 경우, 플래그 파일을 업데이트
                with open(init_flag_path, 'w') as f:
                    current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    f.write(current_time)
                logging.debug(f"초기화 플래그 시간을 현재 시간({current_time})으로 업데이트했습니다.")
                return True

        except Exception as e:
            logging.error(f"파일 시간 비교 중 오류 발생: {e}")
            return False

        # 모든 조건을 통과하면 설정 완료로 판단
        logging.debug("설정 완료 여부 확인 완료")
        return True

    except Exception as e:
        logging.error(f"설정 완료 여부 확인 중 오류 발생: {e}")
        return False


if __name__ == "__main__":
    # 초기 로깅 설정
    setup_logging()
    logging.info("──────────────────────────────────────────────────")
    logging.info("GShare 애플리케이션 시작")
    logging.info("──────────────────────────────────────────────────")

    gshare_web_server = GshareWebServer()
    try:
        # 초기화 완료 플래그 경로
        init_flag_path = INIT_FLAG_PATH

        # 설정 완료 여부 확인
        setup_completed = check_config_complete()

        # 설정이 완료되지 않았으면 랜딩 페이지로
        if not setup_completed:
            logging.info("랜딩 페이지 진입")
            # 랜딩 페이지 실행
            gshare_web_server.run_landing_page()
            sys.exit(0)

        try:
            # 설정 로드
            logging.debug("설정 파일 로드 중...")
            config = GshareConfig.load_config()
            logging.debug("설정 파일 로드 완료")

            # 시간대 설정
            logging.debug(f"시간대 설정: {config.TIMEZONE}")
            os.environ['TZ'] = config.TIMEZONE
            try:
                time.tzset()  # type: ignore
            except AttributeError:
                # Windows에서는 tzset()을 지원하지 않음
                logging.info("Windows 환경에서는 tzset()이 지원되지 않습니다.")
                pass

            # 로깅 시간대 업데이트
            update_timezone(config.TIMEZONE)

            # 객체 초기화
            logging.debug("Proxmox API 객체 초기화 중...")
            try:
                proxmox_api = ProxmoxAPI(config)
                logging.debug("Proxmox API 객체 초기화 완료")
            except Exception as api_error:
                logging.error(f"Proxmox API 객체 초기화 중 오류 발생: {api_error}")
                logging.error(f"상세 오류: {traceback.format_exc()}")
                raise

            logging.debug("MQTT Manager 초기화 중...")
            mqtt_manager = None
            try:
                mqtt_manager = MQTTManager(config)
                logging.debug("MQTT Manager 초기화 완료")
            except Exception as mqtt_error:
                logging.error(f"MQTT Manager 초기화 중 오류 발생: {mqtt_error}")
                # MQTT 오류는 치명적이지 않음

            logging.debug("GShareManager 객체 초기화 중...")
            try:
                gshare_manager = GShareManager(config, proxmox_api, mqtt_manager)
                logging.debug("GShareManager 객체 초기화 완료")
                if mqtt_manager:
                    mqtt_manager.set_command_handler(gshare_manager.handle_mqtt_command)
                    mqtt_manager.set_number_set_handler(gshare_manager.handle_number_set)
            except Exception as manager_error:
                logging.error(f"GShareManager 객체 초기화 중 오류 발생: {manager_error}")
                logging.error(f"상세 오류: {traceback.format_exc()}")
                raise

            # VM 상태 확인
            try:
                vm_running = gshare_manager.proxmox_api.is_vm_running()
                logging.info(f"현재 VM 실행 상태: {vm_running}")
            except Exception as vm_error:
                logging.error(f"VM 상태 확인 중 오류 발생: {vm_error}")
                logging.error(f"상세 오류: {traceback.format_exc()}")
                # VM 상태 확인 오류는 치명적이지 않을 수 있으므로 계속 진행

            # 명확한 시작 로그 메시지 추가
            logging.info("──────────────────────────────────────────────────")
            logging.info("GShare 관리 시작")
            logging.info("──────────────────────────────────────────────────")

            # Flask 앱 초기화 및 상태 전달
            logging.debug("웹 서버 초기화 중...")
            try:
                # 초기 상태 업데이트
                gshare_web_server.set_config(config)
                gshare_web_server.set_manager(gshare_manager)
                gshare_web_server.init_server()
                logging.debug("웹 서버 초기화 완료")
            except Exception as server_error:
                logging.error(f"웹 서버 초기화 중 오류 발생: {server_error}")
                logging.error(f"상세 오류: {traceback.format_exc()}")
                raise

            # Flask 스레드 시작
            logging.debug("Flask 웹 서버 시작 중...")
            try:
                flask_thread = threading.Thread(
                    target=gshare_web_server.run_flask_app)
                flask_thread.daemon = True
                flask_thread.start()
                logging.debug("Flask 웹 서버 시작 완료")
            except Exception as flask_error:
                logging.error(f"Flask 웹 서버 시작 중 오류 발생: {flask_error}")
                logging.error(f"상세 오류: {traceback.format_exc()}")
                raise

            # GShareManager 초기화 (무거운 스캔 작업 수행)
            gshare_manager.initialize()

            # 모니터링 시작
            logging.info(f"모니터링 시작... 간격: {config.CHECK_INTERVAL}초")
            gshare_manager.monitor()

        except Exception as e:
            logging.error(f"애플리케이션 초기화 중 심각한 오류 발생: {e}")
            logging.error(f"상세 오류: {traceback.format_exc()}")
            logging.error("──────────────────────────────────────────────────")
            logging.error("앱이 오류로 인해 정상적으로 시작되지 못했습니다. 로그를 확인하세요.")
            logging.error("──────────────────────────────────────────────────")
            # 오류가 발생해도 Flask 서버는 계속 실행
            while True:
                time.sleep(60)  # 1분마다 체크

    except KeyboardInterrupt:
        logging.info("프로그램 종료")
        logging.info("───────────────────────────────────────────────")
    except Exception as e:
        logging.error(f"예상치 못한 오류 발생: {e}")
        logging.error(f"상세 오류: {traceback.format_exc()}")
        logging.info("───────────────────────────────────────────────")
        # 오류가 발생해도 Flask 서버는 계속 실행
        while True:
            time.sleep(60)  # 1분마다 체크

# 프로그램 종료 시 호출
def on_exit():
    if gshare_manager:
        gshare_manager.folder_monitor.cleanup_resources()
        if gshare_manager.mqtt_manager:
            gshare_manager.mqtt_manager.disconnect()

atexit.register(on_exit)
