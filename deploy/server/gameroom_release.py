#!/usr/bin/env python3
"""game-room 伺服器上的換版與退版腳本（server release v1）。

規格與使用說明：docs/server-release-v1.md（使用方式在第 11 節）。

    gameroom-release status                         看現在的狀態（不改任何東西）
    gameroom-release deploy <release.json 的路徑>    換成打包好的新版本
    gameroom-release rollback                       退回上一版

- 只用 Python 標準函式庫，Python 3.10 以上可以執行。
- 跑在伺服器上，一定要用 root（先 sudo -i）。
- 換版或退版之後自己確認遊戲室正常；不正常就自動換回原本的版本。
"""

import datetime
import errno
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from typing import Callable, List, Optional, Tuple

# ───────── 第 3 節：固定的值（寫在這裡，不做成指令參數，避免打錯） ─────────

COMPOSE_FILE = '/srv/gameroom/compose.prod.yaml'
COMPOSE_PROJECT = 'gameroom-prod'
SERVICE_NAME = 'game-room'
CONTAINER_NAME = 'gameroom-prod-game-room-1'
RELEASES_DIR = '/srv/gameroom/releases'
STATE_FILE = '/srv/gameroom/deploy-state.json'
HISTORY_FILE = '/srv/gameroom/deploy-history.log'
LOCK_FILE = '/srv/gameroom/.deploy.lock'
PUBLIC_CHECK_URL = 'https://gameroom.ravenchlab.com/api/activity/config'

CONTAINER_WAIT_SECONDS = 60  # 等容器啟動最多幾秒
CONTAINER_POLL_SECONDS = 2  # 每幾秒看一次
OBSERVE_SECONDS = 10  # 啟動後再觀察幾秒
PUBLIC_WAIT_SECONDS = 60  # 等公開檢查最多幾秒
PUBLIC_RETRY_SECONDS = 3  # 每幾秒試一次
PUBLIC_TIMEOUT_SECONDS = 10  # 每次最多等幾秒

# 第 2 節的安裝位置：成功時印「怎麼退版」用
INSTALLED_COMMAND = '/srv/gameroom/bin/gameroom-release'
USER_AGENT = 'gameroom-release/1'
# server/main.ts 啟動時印的字
START_MESSAGE = '伺服器已啟動（正式模式）'
ENV_MISSING_MESSAGE = 'Discord 活動未設定'
REVISION_LABEL = 'org.opencontainers.image.revision'
LOG_TAIL_LINES = 30

# docker inspect 只能取這幾個欄位（第 4 節：不能取整份資料，裡面有環境變數）
FORMAT_IMAGE = '{{.Image}}'
FORMAT_CONTAINER = '{{.Image}} {{.State.Status}} {{.RestartCount}} {{.State.StartedAt}}'
FORMAT_IMAGE_ID = '{{.Id}}'
FORMAT_REVISION = '{{index .Config.Labels "' + REVISION_LABEL + '"}}'

IMAGE_ID_RE = re.compile(r'sha256:[0-9a-f]{64}')
COMMIT_RE = re.compile(r'[0-9a-f]{40}')
SHA256_RE = re.compile(r'[0-9a-f]{64}')
# docker 的 StartedAt，例如 2026-12-10T12:00:00.123456789Z（取到秒）
STARTED_AT_RE = re.compile(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?Z')

USAGE = """用法：
  gameroom-release status                         看現在的狀態（不改任何東西）
  gameroom-release deploy <release.json 的路徑>    換成打包好的新版本
  gameroom-release rollback                       退回上一版
說明：docs/server-release-v1.md 第 11 節"""


@dataclass(frozen=True)
class Settings:
    """第 3 節的固定值。正式執行用預設值；測試換成暫存資料夾裡的路徑。"""

    compose_file: str = COMPOSE_FILE
    compose_project: str = COMPOSE_PROJECT
    service: str = SERVICE_NAME
    container: str = CONTAINER_NAME
    releases_dir: str = RELEASES_DIR
    state_file: str = STATE_FILE
    history_file: str = HISTORY_FILE
    lock_file: str = LOCK_FILE
    public_check_url: str = PUBLIC_CHECK_URL
    container_wait_seconds: float = CONTAINER_WAIT_SECONDS
    container_poll_seconds: float = CONTAINER_POLL_SECONDS
    observe_seconds: float = OBSERVE_SECONDS
    public_wait_seconds: float = PUBLIC_WAIT_SECONDS
    public_retry_seconds: float = PUBLIC_RETRY_SECONDS
    public_timeout_seconds: float = PUBLIC_TIMEOUT_SECONDS


class LockBusy(Exception):
    """鎖定檔已經被別的 deploy 或 rollback 拿走。"""


@dataclass
class Runtime:
    """腳本碰到「外面」的地方都集中在這裡，測試換成假的（docker、網路、時間、輸入、使用者 ID、鎖）。"""

    run: Callable[..., 'subprocess.CompletedProcess']  # 跟 subprocess.run 一樣的用法
    http_status: Callable[[str, float], Optional[int]]  # 回 HTTP 狀態碼；連不上回 None
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]
    utcnow: Callable[[], datetime.datetime]
    ask: Callable[[str], str]  # 跟 input 一樣：輸入結束時丟 EOFError
    geteuid: Callable[[], int]
    out: Callable[[str], None]  # 印一行到畫面
    acquire_lock: Callable[[str], Callable[[], None]]  # 拿鎖，回傳「放開鎖」的函式；拿不到丟 LockBusy
    prepare_signals: Callable[[], None]  # 開始之前：SSH 斷線不中斷、被 kill 當成 Ctrl+C
    interrupts: 'InterruptFlag'  # 換版期間的 Ctrl+C、kill：只記下來，在固定的檢查點才處理


class InterruptFlag:
    """換版期間（從備份 compose 到結束）的 Ctrl+C、kill：只記下來，在固定的檢查點才處理。

    這樣不會在換 compose、寫紀錄檔寫到一半時跳出去，最後印的結果和結束代碼一定跟伺服器的實際狀態一致。
    docker 子程序收到 Ctrl+C 還是會停下來，所以卡住的 docker 指令照樣按得掉。
    """

    def __init__(self):
        self._set = False
        self._saved = []
        self.child = None  # 正在跑的 docker 子程序（真正執行時由 real_runtime 的 run 設定）

    def arm(self) -> None:
        import signal  # 第 4 節：在函式裡面才 import

        def remember(signum, frame):
            self._set = True
            # Ctrl+C 時終端機會連 docker 子程序一起送；kill（SIGTERM）只送給這個腳本，所以轉一個 Ctrl+C 給 docker，
            # 讓卡住的 docker 指令一樣停得下來
            if signum == signal.SIGTERM and self.child is not None:
                try:
                    self.child.send_signal(signal.SIGINT)
                except OSError:
                    pass

        for signum in (signal.SIGINT, signal.SIGTERM):
            self._saved.append((signum, signal.getsignal(signum)))
            signal.signal(signum, remember)

    def disarm(self) -> None:
        import signal

        while self._saved:
            signum, handler = self._saved.pop()
            signal.signal(signum, handler)

    def is_set(self) -> bool:
        return self._set

    def clear(self) -> None:
        self._set = False


# ───────── 真正執行時用的 Runtime ─────────


def _real_geteuid() -> int:
    return os.geteuid()  # 只有 Unix 有，所以在函式裡面才用


def _real_acquire_lock(path: str) -> Callable[[], None]:
    import fcntl  # 第 4 節：Unix 才有的模組在函式裡面才 import，讓測試檔在別的環境也能載入

    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        os.close(fd)
        if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            raise LockBusy() from None
        raise

    def release() -> None:
        os.close(fd)  # 關掉就放開鎖。鎖定檔本身留著（不刪東西）

    return release


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟著轉址：公開檢查只認「直接回 200」。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802（標準函式庫的名字）
        return None


def _real_http_status(url: str, timeout: float) -> Optional[int]:
    """送一次 GET，只回狀態碼。不讀、不印回應內容（第 4 節）。"""
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT}, method='GET')
    try:
        with opener.open(request, timeout=timeout) as response:
            return int(response.status)
    except urllib.error.HTTPError as error:  # 200 以外的狀態碼（包括轉址）
        status = int(error.code)
        try:
            error.close()  # 不讀內容，直接關掉
        except Exception:
            pass
        return status
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return None


def _real_out(text: str) -> None:
    print(text, flush=True)


def _raise_keyboard_interrupt(signum, frame) -> None:
    raise KeyboardInterrupt()


def _real_prepare_signals() -> None:
    """SSH 斷線（SIGHUP）時不中斷，讓換版或自動換回跑完；被 kill（SIGTERM）跟 Ctrl+C 一樣處理。

    SIGHUP 設成「不理會」之後，docker 子程序也會跟著不理會，不會跑到一半被斷線打斷。
    """
    import signal  # SIGHUP 只有 Unix 有

    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)


def real_runtime() -> Runtime:
    interrupts = InterruptFlag()

    def run(argv: List[str], *, check: bool = False, **kwargs) -> subprocess.CompletedProcess:
        # 跟 subprocess.run 一樣（參數清單、不經過 shell），另外記下正在跑的子程序，讓 kill 能轉給它
        process = subprocess.Popen(argv, **kwargs)
        interrupts.child = process
        try:
            stdout, stderr = process.communicate()
        except BaseException:
            process.kill()
            process.wait()
            raise
        finally:
            interrupts.child = None
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)

    def sleep(seconds: float) -> None:
        # 分小段睡：換版期間按 Ctrl+C 時馬上醒來，不用等滿 10 秒
        deadline = time.monotonic() + seconds
        while not interrupts.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.2))

    return Runtime(
        run=run,
        http_status=_real_http_status,
        monotonic=time.monotonic,
        sleep=sleep,
        utcnow=lambda: datetime.datetime.now(datetime.timezone.utc),
        ask=input,
        geteuid=_real_geteuid,
        out=_real_out,
        acquire_lock=_real_acquire_lock,
        prepare_signals=_real_prepare_signals,
        interrupts=interrupts,
    )


# ───────── 停下來的幾種情況 ─────────


class Stop(Exception):
    """換 compose 之前就停下來：伺服器上的東西都沒變（結束代碼 1）。"""

    def __init__(self, message: str, reason: Optional[str] = None, details: Optional[List[str]] = None):
        super().__init__(message)
        self.message = message
        self.reason = reason or message
        self.details = details or []


class NoChange(Exception):
    """沒有變更（結束代碼 0）：已經是這一版、使用者取消。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class CheckFailed(Exception):
    """換 compose 之後的啟動或檢查沒通過：要自動換回（第 9 節）。訊息在丟出之前已經印了。"""


class Interrupted(Exception):
    """換版期間在檢查點發現按過 Ctrl+C（或被 kill）。"""


# ───────── 小工具 ─────────


@dataclass(frozen=True)
class CommandResult:
    code: int
    out: str
    err: str


@dataclass(frozen=True)
class ContainerInfo:
    exists: bool
    image: str = ''
    status: str = ''
    restart_count: str = ''
    started_at: str = ''
    error: str = ''


@dataclass(frozen=True)
class Release:
    path: str  # release.json 的完整路徑
    commit: str
    commit_short: str
    image_tag: str
    image_id: str
    image_config_id: Optional[str]
    image_tar: str
    image_tar_sha256: str

    @property
    def folder(self) -> str:
        return os.path.dirname(self.path)

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @property
    def tar_path(self) -> str:
        return os.path.join(self.folder, self.image_tar)


def _decode(data) -> str:
    if data is None:
        return ''
    if isinstance(data, bytes):
        return data.decode('utf-8', errors='replace')
    return str(data)


def short_id(image_id: str) -> str:
    """image ID 只印前 19 個字（sha256: 加 12 碼）。"""
    return image_id[:19]


def short_commit(record: dict) -> str:
    return record.get('commit_short') or '（不明）'


def history_commit(record: Optional[dict]) -> str:
    """歷史紀錄裡的 commit_short：一個欄位不能是空的，讀不到 commit 時寫「?」。"""
    if record is None:
        return '-'
    return record.get('commit_short') or '?'


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def write_temp_beside(path: str, data: bytes) -> str:
    """寫到同一個資料夾的暫存檔、權限 600，回傳暫存檔路徑（還沒換上去）。"""
    folder = os.path.dirname(path) or '.'
    fd, temp_path = tempfile.mkstemp(dir=folder, prefix='.' + os.path.basename(path) + '.tmp-')
    try:
        with os.fdopen(fd, 'wb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temp_path, 0o600)
    except BaseException:
        _remove_quietly(temp_path)
        raise
    return temp_path


def atomic_write(path: str, data: bytes) -> None:
    """第 4 節：先寫暫存檔（權限 600）再用 os.replace 換上去，不會留下寫到一半的檔案。"""
    temp_path = write_temp_beside(path, data)
    try:
        os.replace(temp_path, path)
    except BaseException:
        _remove_quietly(temp_path)
        raise


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def move_file(source: str, target: str) -> None:
    """搬檔，搬完權限改成 600。不同檔案系統時先複製到暫存檔再換上去，最後才移除原本的檔。"""
    try:
        os.rename(source, target)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        folder = os.path.dirname(target)
        fd, temp_path = tempfile.mkstemp(dir=folder, prefix='.' + os.path.basename(target) + '.tmp-')
        try:
            with os.fdopen(fd, 'wb') as out_file, open(source, 'rb') as in_file:
                shutil.copyfileobj(in_file, out_file, 1024 * 1024)
                out_file.flush()
                os.fsync(out_file.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, target)
        except BaseException:
            _remove_quietly(temp_path)
            raise
        os.unlink(source)
    os.chmod(target, 0o600)


def same_folder(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


def valid_record(record) -> bool:
    if not isinstance(record, dict):
        return False
    image_id = record.get('image_id')
    release = record.get('release')
    return (
        isinstance(image_id, str)
        and IMAGE_ID_RE.fullmatch(image_id) is not None
        and isinstance(record.get('commit'), str)
        and isinstance(record.get('commit_short'), str)
        and (release is None or isinstance(release, str))
        and isinstance(record.get('since'), str)
    )


def valid_state(state) -> bool:
    return (
        isinstance(state, dict)
        and state.get('version') == 1
        and valid_record(state.get('current'))
        and (state.get('previous') is None or valid_record(state.get('previous')))
    )


# ───────── 主程式 ─────────


class App:
    def __init__(self, settings: Settings, runtime: Runtime):
        self.s = settings
        self.rt = runtime

    # ── 畫面 ──

    def say(self, text: str = '') -> None:
        try:
            self.rt.out(text)
        except (OSError, ValueError):
            pass  # SSH 斷線後畫面寫不出去：不中斷，讓流程跑完（結果仍會寫進歷史紀錄）

    def now(self) -> datetime.datetime:
        moment = self.rt.utcnow()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)
        return moment.astimezone(datetime.timezone.utc)

    def now_text(self) -> str:
        return self.now().strftime('%Y-%m-%dT%H:%M:%SZ')

    # ── 子程序（第 3 節：一律 docker --context default、加 COMPOSE_DISABLE_ENV_FILE=1、不經過 shell） ──

    def _env(self) -> dict:
        env = dict(os.environ)
        env['COMPOSE_DISABLE_ENV_FILE'] = '1'
        return env

    def docker(self, *args: str, merge_stderr: bool = False) -> CommandResult:
        argv = ['docker', '--context', 'default', *args]
        completed = self.rt.run(
            argv,
            env=self._env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
            check=False,
        )
        self.checkpoint()
        return CommandResult(int(completed.returncode), _decode(completed.stdout), _decode(completed.stderr))

    # ── 換版期間的檢查點：發現按過 Ctrl+C 就丟 Interrupted ──

    def checkpoint(self) -> None:
        if self.rt.interrupts.is_set():
            raise Interrupted()

    def pause(self, seconds: float) -> None:
        self.rt.sleep(seconds)
        self.checkpoint()

    def public_status(self) -> Optional[int]:
        status = self.rt.http_status(self.s.public_check_url, self.s.public_timeout_seconds)
        self.checkpoint()
        return status

    def compose(self, *args: str, compose_file: Optional[str] = None) -> CommandResult:
        # compose 的輸出（包括錯誤訊息）一律不印：env 檔格式壞掉時，錯誤訊息可能帶到秘密
        return self.docker('compose', '-p', self.s.compose_project, '-f', compose_file or self.s.compose_file, *args)

    # ── 讀 docker 的狀態 ──

    def inspect_container(self) -> ContainerInfo:
        result = self.docker('inspect', '--type', 'container', '--format', FORMAT_CONTAINER, self.s.container)
        if result.code != 0:
            return ContainerInfo(exists=False, error=_first_line(result.err))
        parts = result.out.split()
        if len(parts) != 4:
            return ContainerInfo(exists=True, image='?', status='（看不懂 docker inspect 的結果）', restart_count='?')
        return ContainerInfo(True, parts[0], parts[1], parts[2], parts[3])

    def container_log(self, info: ContainerInfo) -> Optional[str]:
        """這次啟動之後的 log（stdout 和 stderr 都收）。讀不到回 None。"""
        if not info.exists or not info.started_at:
            return None
        result = self.docker('logs', '--since', info.started_at, self.s.container, merge_stderr=True)
        if result.code != 0:
            return None
        return result.out

    def image_revision(self, image_ref: str) -> Optional[str]:
        result = self.docker('image', 'inspect', '--format', FORMAT_REVISION, image_ref)
        if result.code != 0:
            return None
        return result.out.strip()

    def compose_bytes(self) -> bytes:
        with open(self.s.compose_file, 'rb') as file:
            return file.read()

    def count_in_compose(self, image_id: str) -> int:
        return self.compose_bytes().count(image_id.encode('ascii'))

    # ── 紀錄檔與歷史紀錄（第 10 節） ──

    def read_state(self) -> Optional[dict]:
        if not os.path.lexists(self.s.state_file):
            return None
        try:
            with open(self.s.state_file, encoding='utf-8') as file:
                state = json.load(file)
        except (OSError, ValueError) as error:
            raise Stop(f'紀錄檔讀不懂（{error}），請帶回 AMaS Project', reason='紀錄檔讀不懂') from None
        if not valid_state(state):
            raise Stop('紀錄檔的格式不對，請帶回 AMaS Project', reason='紀錄檔的格式不對')
        return state

    def write_state(self, state: dict) -> None:
        text = json.dumps(state, ensure_ascii=False, indent=2) + '\n'
        atomic_write(self.s.state_file, text.encode('utf-8'))

    def append_history(self, action: str, result: str, old: Optional[dict], new: dict) -> None:
        line = f'{self.now_text()} {action} {result} {history_commit(old)} -> {history_commit(new)}\n'
        fd = os.open(self.s.history_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode('utf-8'))
        finally:
            os.close(fd)
        os.chmod(self.s.history_file, 0o600)

    def append_history_safely(self, action: str, result: str, old: Optional[dict], new: dict) -> None:
        """換版之後寫歷史紀錄。寫不進去只提醒，不影響結果（換版本身已經發生了）。"""
        try:
            self.append_history(action, result, old, new)
        except OSError as error:
            self.say(f'注意：歷史紀錄寫不進去（{error}）')

    def make_record(self, image_id: str, commit: str, release: Optional[str], since: Optional[str] = None) -> dict:
        return {
            'image_id': image_id,
            'commit': commit,
            'commit_short': commit[:12],
            'release': release,
            'since': since or self.now_text(),
        }

    def container_since(self) -> str:
        """第一次使用時的 since：容器這次啟動的時間（StartedAt 取到秒）。讀不到就用現在。"""
        match = STARTED_AT_RE.fullmatch(self.inspect_container().started_at)
        if match is None:
            return self.now_text()
        return match.group(1) + 'Z'

    # ── 指令進入點 ──

    def dispatch(self, args: List[str]) -> int:
        command = args[0] if args else ''
        if command == 'status' and len(args) == 1:
            return self.run_status()
        if command == 'deploy' and len(args) == 2:
            return self.run_changing(lambda: self.deploy(args[1]))
        if command == 'rollback' and len(args) == 1:
            return self.run_changing(self.rollback)
        self.say(USAGE)
        self.say('結果：失敗，沒有變更（指令不對）')
        return 1

    def run_changing(self, body: Callable[[], int]) -> int:
        """deploy、rollback 共用：檢查 root、拿鎖，把「換 compose 之前就停下來」的情況變成結果和結束代碼。"""
        try:
            self.require_root()
            release_lock = self.take_lock()
            try:
                self.rt.prepare_signals()
                return body()
            finally:
                release_lock()
        except NoChange as stop:
            self.say(f'結果：沒有變更（{stop.reason}）')
            return 0
        except Stop as stop:
            self.say(stop.message)
            for line in stop.details:
                self.say(f'  {line}')
            self.say(f'結果：失敗，沒有變更（{stop.reason}）')
            return 1
        except KeyboardInterrupt:
            self.say('')
            self.say('被 Ctrl+C 中斷了')
            self.say('結果：失敗，沒有變更（被 Ctrl+C 中斷）')
            return 1
        except Exception as error:  # 沒預料到的錯誤：這時候還沒換 compose，伺服器沒變
            self.say(f'發生沒預料到的錯誤：{type(error).__name__}: {error}')
            self.say('結果：失敗，沒有變更（沒預料到的錯誤）')
            return 1

    def require_root(self) -> None:
        if self.rt.geteuid() != 0:
            raise Stop('請先 sudo -i 再執行', reason='不是 root')

    def take_lock(self) -> Callable[[], None]:
        try:
            return self.rt.acquire_lock(self.s.lock_file)
        except LockBusy:
            raise Stop('另一個部署或退版正在進行') from None

    # ── 第 6、7 節共用的第一步 ──

    def check_compose(self) -> None:
        self.say('檢查 compose 檔…')
        if not os.path.isfile(self.s.compose_file):
            raise Stop(f'找不到 compose 檔：{self.s.compose_file}', reason='找不到 compose 檔')
        result = self.compose('config', '--quiet')
        if result.code != 0:
            raise Stop(
                f'compose 檔沒有通過 docker compose config --quiet（結束代碼 {result.code}），請帶回 AMaS Project',
                reason='compose 檔沒有通過檢查',
                details=['為了不把秘密印到畫面上，這裡不顯示 docker 的錯誤訊息'],
            )
        self.say('  compose 檔正常')

    def find_current(self) -> dict:
        """第 5 節：找出現在跑的版本，回傳紀錄檔的內容（第一次使用時建立）。"""
        self.say('找出現在跑的版本…')
        result = self.docker('inspect', '--type', 'container', '--format', FORMAT_IMAGE, self.s.container)
        if result.code != 0:
            raise Stop(
                f'找不到容器 {self.s.container}',
                reason='容器不存在',
                details=[f'docker：{_first_line(result.err)}'] if result.err.strip() else [],
            )
        image_id = result.out.strip()
        if not IMAGE_ID_RE.fullmatch(image_id):
            raise Stop(f'看不懂容器的 image ID：{image_id[:80]!r}', reason='看不懂容器的 image ID')

        count = self.count_in_compose(image_id)
        if count != 1:
            raise Stop(
                'compose 檔跟正在跑的容器對不起來，請帶回 AMaS Project',
                reason='compose 檔跟正在跑的容器對不起來',
                details=[f'容器的 image {short_id(image_id)} 在 compose 檔裡出現 {count} 次（應該剛好 1 次）'],
            )

        state = self.read_state()
        if state is None:
            revision = self.image_revision(image_id) or ''
            commit = revision if COMMIT_RE.fullmatch(revision) else ''
            current = self.make_record(image_id, commit, None, since=self.container_since())
            state = {'version': 1, 'current': current, 'previous': None}
            # 先寫歷史紀錄再建紀錄檔：中途出事頂多多一行 init，不會有「紀錄檔在、init 那行永遠補不上」
            self.append_history_safely('init', 'ok', None, current)
            self.write_state(state)
            self.say('第一次使用，已建立紀錄檔')
        elif state['current']['image_id'] != image_id:
            raise Stop(
                '紀錄檔跟正在跑的容器對不起來，請帶回 AMaS Project',
                reason='紀錄檔跟正在跑的容器對不起來',
                details=[
                    f'容器的 image：{short_id(image_id)}',
                    f'紀錄檔的 current：{short_id(state["current"]["image_id"])}',
                ],
            )
        self.say(f'  現在跑的是 {short_commit(state["current"])}（{short_id(image_id)}）')
        return state

    # ── deploy（第 6 節） ──

    def deploy(self, release_path: str) -> int:
        self.check_compose()
        state = self.find_current()
        current = state['current']

        release = self.check_release(release_path)
        self.check_tar_sha256(release)
        release = self.place_release(release)
        self.load_image(release)
        self.verify_image(release)

        if release.image_id == current['image_id']:
            self.say('正式環境已經是這一版，不用換')
            raise NoChange('正式環境已經是這一版')
        if self.count_in_compose(release.image_id) > 0:
            raise Stop(
                '新的 image ID 已經出現在 compose 檔裡（可能跟其他服務的 image 一樣），不能換，請帶回 AMaS Project',
                reason='新的 image ID 已經出現在 compose 檔裡',
            )

        target = self.make_record(release.image_id, release.commit, release.name)
        self.confirm(current, target, '確定要換嗎？輸入 yes 繼續：')

        def state_after() -> dict:
            return {'version': 1, 'current': {**target, 'since': self.now_text()}, 'previous': current}

        return self.switch('deploy', current, target, state_after)

    def check_release(self, release_path: str) -> Release:
        self.say('檢查 release.json…')
        path = os.path.abspath(release_path)
        if not os.path.isfile(path):
            raise Stop(f'找不到 release.json：{path}', reason='找不到 release.json')
        try:
            with open(path, encoding='utf-8-sig') as file:  # 容許 BOM
                data = json.load(file)
        except (OSError, ValueError) as error:
            raise Stop(f'release.json 讀不懂（{error}）', reason='release.json 讀不懂') from None
        if not isinstance(data, dict):
            raise Stop('release.json 的內容不是 JSON 物件', reason='release.json 讀不懂')

        def text(name: str) -> Optional[str]:
            value = data.get(name)
            return value if isinstance(value, str) else None

        def bad(name: str, rule: str) -> Stop:
            shown = repr(data.get(name, '（沒有這個欄位）'))
            if len(shown) > 100:
                shown = shown[:100] + '…'
            return Stop(f'release.json 的 {name} 不對：{rule}。現在是 {shown}', reason=f'release.json 的 {name} 不對')

        commit = text('commit')
        if commit is None or not COMMIT_RE.fullmatch(commit):
            raise bad('commit', '要是 40 個小寫十六進位字')
        commit_short = text('commit_short')
        if commit_short != commit[:12]:
            raise bad('commit_short', f'要等於 commit 的前 12 個字（{commit[:12]}）')
        image_tag = text('image_tag')
        if image_tag != f'game-room:{commit_short}':
            raise bad('image_tag', f'要等於 game-room:{commit_short}')
        image_id = text('image_id')
        if image_id is None or not IMAGE_ID_RE.fullmatch(image_id):
            raise bad('image_id', '要是 sha256: 加 64 個小寫十六進位字')
        image_tar = text('image_tar')
        if image_tar is not None and ('/' in image_tar or '\\' in image_tar):
            raise bad('image_tar', '不能有資料夾路徑')
        if image_tar != f'game-room-{commit_short}-linux-amd64.tar':
            raise bad('image_tar', f'要等於 game-room-{commit_short}-linux-amd64.tar')
        image_tar_sha256 = text('image_tar_sha256')
        if image_tar_sha256 is None or not SHA256_RE.fullmatch(image_tar_sha256):
            raise bad('image_tar_sha256', '要是 64 個小寫十六進位字')
        if text('self_check') != 'OK':
            raise bad('self_check', '要等於 OK')
        expected_name = f'game-room-{commit_short}-release.json'
        if os.path.basename(path) != expected_name:
            raise Stop(
                f'release.json 的檔名不對：要是 {expected_name}。現在是 {os.path.basename(path)}',
                reason='release.json 的檔名不對',
            )

        release = Release(
            path=path,
            commit=commit,
            commit_short=commit_short,
            image_tag=image_tag,
            image_id=image_id,
            image_config_id=text('image_config_id'),
            image_tar=image_tar,
            image_tar_sha256=image_tar_sha256,
        )
        if not os.path.isfile(release.tar_path):
            raise Stop(
                f'tar 檔要在 release.json 同一個資料夾，找不到 {release.tar_path}',
                reason='找不到 tar 檔',
            )
        self.say(f'  release.json 正常：{commit_short}（{short_id(image_id)}）')
        return release

    def check_tar_sha256(self, release: Release) -> None:
        self.say('計算 tar 檔的 SHA256（檔案大，要等一下）…')
        actual = sha256_file(release.tar_path)
        if actual != release.image_tar_sha256:
            raise Stop(
                'tar 檔的 SHA256 跟 release.json 不一樣：傳檔可能壞了，請重新傳一次',
                reason='tar 檔的 SHA256 不符',
                details=[f'release.json：{release.image_tar_sha256}', f'實際：{actual}'],
            )
        self.say('  SHA256 相符')

    def place_release(self, release: Release) -> Release:
        """第 6 節第 5 步：把 release.json 和 tar 放進打包檔資料夾。回傳放好之後的位置。"""
        self.say('把檔案放進打包檔資料夾…')
        releases_dir = self.s.releases_dir
        if same_folder(release.folder, releases_dir):
            self.say('  release.json 已經在打包檔資料夾，不用搬')
            return release
        if not os.path.isdir(releases_dir):
            raise Stop(f'打包檔資料夾不存在：{releases_dir}，請帶回 AMaS Project', reason='打包檔資料夾不存在')

        # 先全部檢查完再搬：有一個不行就兩個都不動
        moves: List[Tuple[str, str]] = []
        for name, source, source_sha256 in (
            (release.image_tar, release.tar_path, release.image_tar_sha256),
            (release.name, release.path, None),
        ):
            target = os.path.join(releases_dir, name)
            if os.path.lexists(target):
                if source_sha256 is None:
                    source_sha256 = sha256_file(source)
                if not os.path.isfile(target) or sha256_file(target) != source_sha256:
                    raise Stop(
                        f'打包檔資料夾裡已經有同名但內容不一樣的檔案：{target}，請帶回 AMaS Project',
                        reason='打包檔資料夾裡有同名但內容不一樣的檔案',
                    )
                self.say(f'  打包檔資料夾裡已經有一樣的 {name}，直接用那邊的（{source} 沒有動）')
            else:
                moves.append((source, target))
        for source, target in moves:
            move_file(source, target)
            self.say(f'  已搬到 {target}（權限 600）')
        return replace(release, path=os.path.join(releases_dir, release.name))

    def load_image(self, release: Release) -> None:
        self.say('載入 image（docker image load）…')
        result = self.docker('image', 'load', '-i', release.tar_path)
        if result.code != 0:
            raise Stop(
                f'docker image load 失敗（結束代碼 {result.code}）',
                reason='載入 image 失敗',
                details=_last_lines(result.err, 10),
            )
        for line in result.out.splitlines():
            if line.strip():
                self.say(f'  {line.strip()}')

    def verify_image(self, release: Release) -> None:
        self.say('核對 image ID…')
        result = self.docker('image', 'inspect', '--format', FORMAT_IMAGE_ID, release.image_tag)
        if result.code != 0:
            raise Stop(f'載入之後找不到 {release.image_tag}', reason='載入之後找不到 image')
        loaded_id = result.out.strip()
        if loaded_id != release.image_id:
            details = [f'release.json 的 image_id：{short_id(release.image_id)}', f'載入之後：{short_id(loaded_id)}']
            if release.image_config_id is not None and loaded_id == release.image_config_id:
                raise Stop(
                    '伺服器的 Docker 存 image 的方式跟以前不一樣，請帶回 AMaS Project',
                    reason='載入後的 ID 是 image_config_id',
                    details=details,
                )
            raise Stop('載入的 image ID 跟 release.json 不一樣', reason='image ID 不符', details=details)
        self.say(f'  image ID 相符（{short_id(loaded_id)}）')

        self.say('核對 image 的 commit…')
        revision = self.image_revision(release.image_id)
        if revision != release.commit:
            raise Stop(
                f'image 的 commit（label {REVISION_LABEL}）跟 release.json 不一樣',
                reason='image 的 commit 不符',
                details=[f'release.json：{release.commit}', f'image：{revision if revision is not None else "（讀不到）"}'],
            )
        self.say('  commit 相符')

    # ── rollback（第 7 節） ──

    def rollback(self) -> int:
        self.check_compose()
        state = self.find_current()
        current = state['current']
        previous = state['previous']
        if previous is None:
            raise Stop('沒有上一版可以退')

        self.say('確認上一版的 image 還在伺服器上…')
        result = self.docker('image', 'inspect', '--format', FORMAT_IMAGE_ID, previous['image_id'])
        if result.code != 0 or result.out.strip() != previous['image_id']:
            details = []
            if previous.get('release'):
                details.append(f'上一版的 release.json：{os.path.join(self.s.releases_dir, previous["release"])}')
            raise Stop(
                '上一版的 image 不在伺服器上，可以用它的 release.json 重新 deploy',
                reason='上一版的 image 不在伺服器上',
                details=details,
            )
        self.say(f'  還在（{short_id(previous["image_id"])}）')

        if self.count_in_compose(previous['image_id']) > 0:
            raise Stop(
                '上一版的 image ID 已經出現在 compose 檔裡（可能跟其他服務的 image 一樣），不能換，請帶回 AMaS Project',
                reason='上一版的 image ID 已經出現在 compose 檔裡',
            )

        self.confirm(current, previous, '確定要退回上一版嗎？輸入 yes 繼續：')

        def state_after() -> dict:
            # 整筆對調；since 是「這一版開始在正式環境跑的時間」，所以換成現在
            return {'version': 1, 'current': {**previous, 'since': self.now_text()}, 'previous': current}

        return self.switch('rollback', current, previous, state_after)

    # ── deploy、rollback 共用的後半段（第 6 節第 10～16 步） ──

    def confirm(self, current: dict, target: dict, question: str) -> None:
        self.say(
            f'現在：{short_commit(current)}（{short_id(current["image_id"])}）'
            f'→ 新：{short_commit(target)}（{short_id(target["image_id"])}）'
        )
        try:
            answer = self.rt.ask(question)
        except (EOFError, KeyboardInterrupt, OSError):  # 輸入結束、按 Ctrl+C、斷線都當成取消
            self.say('')
            answer = ''
        if answer != 'yes':
            self.say('已取消，沒有變更')
            raise NoChange('已取消')

    def switch(self, action: str, old: dict, new: dict, state_after: Callable[[], dict]) -> int:
        # 從這裡開始到結束，Ctrl+C、kill 只記下來，在 docker 指令、等待、公開檢查之後才處理（不再解除）
        self.rt.interrupts.arm()
        try:
            backup_path = self.backup_compose()
            temp_path = self.prepare_compose(old['image_id'], new['image_id'])
        except Interrupted:
            raise Stop('被 Ctrl+C 中斷了', reason='被 Ctrl+C 中斷') from None
        try:
            os.replace(temp_path, self.s.compose_file)
        except BaseException:
            _remove_quietly(temp_path)
            raise
        self.say(f'  compose 檔已更新：{short_id(old["image_id"])} → {short_id(new["image_id"])}')

        # ── 從這裡開始 compose 已經換了：失敗就自動換回（第 9 節） ──
        try:
            self.checkpoint()  # 剛換好 compose 就按了 Ctrl+C：不啟動新版，直接換回
            self.start_service()
            self.check_healthy(new['image_id'])
            self.checkpoint()
            self.write_state(state_after())  # 寫好就算成功：之後再按 Ctrl+C 也不會換回
        except Interrupted:
            self.say('')
            self.say('被 Ctrl+C 中斷了')
            return self.revert(action, old, new, backup_path)
        except CheckFailed:
            return self.revert(action, old, new, backup_path)
        except KeyboardInterrupt:  # 正常不會發生（換版期間 Ctrl+C 只記下來），保險起見
            self.say('')
            self.say('被 Ctrl+C 中斷了')
            return self.revert(action, old, new, backup_path)
        except Exception as error:
            self.say(f'發生沒預料到的錯誤：{type(error).__name__}: {error}')
            return self.revert(action, old, new, backup_path)

        self.append_history_safely(action, 'ok', old, new)
        self.say(f'要退回上一版：{INSTALLED_COMMAND} rollback')
        self.say(f'結果：成功，現在是 {short_commit(new)}（上一版 {short_commit(old)}）')
        return 0

    def backup_compose(self) -> str:
        self.say('備份 compose 檔…')
        backup_path = f'{self.s.compose_file}.bak-{self.now().strftime("%Y%m%dT%H%M%SZ")}'
        if os.path.lexists(backup_path):
            raise Stop(f'備份檔已經存在：{backup_path}（過幾秒再執行一次）', reason='備份檔已經存在')
        shutil.copy2(self.s.compose_file, backup_path)  # 保留權限
        self.say(f'  已備份到 {backup_path}')
        return backup_path

    def prepare_compose(self, old_id: str, new_id: str) -> str:
        """第 6 節第 12 步的前半：換掉 image ID → 寫暫存檔 → 用暫存檔跑 config --quiet。

        回傳通過檢查的暫存檔，由 switch 用 os.replace 換上去。沒通過就刪掉暫存檔、停下來（compose 沒變）。
        """
        self.say('更新 compose 檔…')
        content = self.compose_bytes()
        count = content.count(old_id.encode('ascii'))
        if count != 1:
            raise Stop(
                'compose 檔跟正在跑的容器對不起來，請帶回 AMaS Project',
                reason='compose 檔跟正在跑的容器對不起來',
                details=[f'{short_id(old_id)} 在 compose 檔裡出現 {count} 次（應該剛好 1 次）'],
            )
        temp_path = write_temp_beside(self.s.compose_file, content.replace(old_id.encode('ascii'), new_id.encode('ascii')))
        try:
            result = self.compose('config', '--quiet', compose_file=temp_path)
            if result.code != 0:
                raise Stop(
                    f'換過 image ID 的 compose 檔沒有通過 docker compose config --quiet（結束代碼 {result.code}），compose 檔沒有變',
                    reason='新的 compose 檔沒有通過檢查',
                    details=['為了不把秘密印到畫面上，這裡不顯示 docker 的錯誤訊息'],
                )
        except BaseException:
            _remove_quietly(temp_path)
            raise
        return temp_path

    def start_service(self) -> None:
        self.say(f'啟動（docker compose up -d --no-deps {self.s.service}）…')
        result = self.compose('up', '-d', '--no-deps', self.s.service)
        if result.code != 0:
            self.say(f'docker compose up 失敗（結束代碼 {result.code}）')
            self.say('  為了不把秘密印到畫面上，這裡不顯示 docker 的錯誤訊息')
            raise CheckFailed()
        self.say('  已啟動')

    def revert(self, action: str, old: dict, new: dict, backup_path: str) -> int:
        """第 9 節：把 compose 換回備份的內容、啟動、檢查原本的版本。換回途中按 Ctrl+C 算換回失敗。"""
        self.rt.interrupts.clear()  # 觸發換回的那次 Ctrl+C 已經處理了
        self.say('')
        self.say(f'新版本沒有通過檢查，自動換回 {short_commit(old)}')
        try:
            self.say('把 compose 檔換回備份的內容…')
            with open(backup_path, 'rb') as file:
                atomic_write(self.s.compose_file, file.read())
            self.say('  compose 檔已換回')
            self.start_service()
            self.check_healthy(old['image_id'])
            reverted = True
        except CheckFailed:
            reverted = False
        except (Interrupted, KeyboardInterrupt):
            self.say('')
            self.say('自動換回被 Ctrl+C 中斷了')
            reverted = False
        except Exception as error:
            self.say(f'自動換回時發生沒預料到的錯誤：{type(error).__name__}: {error}')
            reverted = False

        if reverted:
            self.append_history_safely(action, 'reverted', old, new)
            self.say(f'結果：失敗，已經自動換回 {short_commit(old)}，這次的變更沒有生效')
            return 1
        self.append_history_safely(action, 'broken', old, new)
        self.say('自動換回也失敗，遊戲室現在可能打不開。請把這個畫面的內容帶到 AMaS Project')
        self.say(f'compose 備份檔：{backup_path}')
        self.say('結果：失敗，自動換回也失敗，遊戲室現在可能打不開')
        return 2

    # ── 確認正常（第 8 節） ──

    def container_problems(self, info: ContainerInfo, target_id: str, log: Optional[str], need_log: bool) -> List[str]:
        if not info.exists:
            return [f'容器：不存在（{info.error}）' if info.error else '容器：不存在']
        problems = []
        if info.image != target_id:
            problems.append(f'image：{short_id(info.image)}（應該是 {short_id(target_id)}）')
        if info.status != 'running':
            problems.append(f'狀態：{info.status}（應該是 running）')
        if info.restart_count != '0':
            problems.append(f'RestartCount：{info.restart_count}（應該是 0）')
        if need_log and (log is None or START_MESSAGE not in log):
            problems.append(f'啟動訊息：log 裡沒有「{START_MESSAGE}」' if log is not None else '啟動訊息：讀不到 log')
        return problems

    def fail_check(self, problems: List[str], info: Optional[ContainerInfo] = None) -> None:
        """第 8 節第 4 步：印出哪一項沒通過、最後一次看到的值、log 最後 30 行，然後丟出 CheckFailed。"""
        self.say('檢查沒通過（最後一次看到的值）：')
        for problem in problems:
            self.say(f'  - {problem}')
        if info is None:
            info = self.inspect_container()
        log = self.container_log(info)
        if log is None:
            self.say('game-room 這次啟動之後的 log：讀不到')
        else:
            self.say(f'game-room 這次啟動之後的 log（最後 {LOG_TAIL_LINES} 行）：')
            for line in _last_lines(log, LOG_TAIL_LINES):
                self.say(f'  | {line}')
        raise CheckFailed()

    def check_healthy(self, target_id: str) -> None:
        s = self.s

        # 1. 容器
        self.say(f'確認容器正常（最多等 {s.container_wait_seconds:g} 秒）…')
        deadline = self.rt.monotonic() + s.container_wait_seconds
        while True:
            info = self.inspect_container()
            log = self.container_log(info)
            if log is not None and ENV_MISSING_MESSAGE in log:
                self.fail_check([f'log 裡出現「{ENV_MISSING_MESSAGE}」（環境變數沒進去）'], info)
            problems = self.container_problems(info, target_id, log, need_log=True)
            if not problems:
                break
            if self.rt.monotonic() + s.container_poll_seconds > deadline:
                self.fail_check(problems, info)
            self.pause(s.container_poll_seconds)
        self.say(f'  容器正常：image 對、running、RestartCount 0、看到「{START_MESSAGE}」')

        # 2. 再觀察
        self.say(f'再觀察 {s.observe_seconds:g} 秒…')
        self.pause(s.observe_seconds)
        info = self.inspect_container()
        problems = self.container_problems(info, target_id, None, need_log=False)
        if problems:
            self.fail_check([f'觀察 {s.observe_seconds:g} 秒後 {problem}' for problem in problems], info)
        self.say('  仍然正常')

        # 3. 公開檢查
        self.say(f'公開檢查 {s.public_check_url}（最多等 {s.public_wait_seconds:g} 秒）…')
        deadline = self.rt.monotonic() + s.public_wait_seconds
        while True:
            status = self.public_status()
            if status == 200:
                self.say('  HTTP 200')
                break
            if self.rt.monotonic() + s.public_retry_seconds > deadline:
                self.fail_check([f'公開檢查：{describe_status(status)}（應該是 HTTP 200）'])
            self.say(f'  {describe_status(status)}，{s.public_retry_seconds:g} 秒後再試')
            self.pause(s.public_retry_seconds)

    # ── status（第 10 節） ──

    def run_status(self) -> int:
        try:
            self.rt.prepare_signals()  # 被 kill 時也跟 Ctrl+C 一樣印出結果行
            self.require_root()
            return self.status()
        except Stop as stop:
            self.say(stop.message)
            self.say(f'結果：失敗，沒有變更（{stop.reason}）')
            return 1
        except KeyboardInterrupt:
            self.say('')
            self.say('結果：有地方不對（被 Ctrl+C 中斷）')
            return 1
        except Exception as error:
            self.say(f'發生沒預料到的錯誤：{type(error).__name__}: {error}')
            self.say('結果：有地方不對（沒預料到的錯誤）')
            return 1

    def status(self) -> int:
        """只讀，不改任何東西（紀錄檔不存在也不建立、不拿鎖）。"""
        problems: List[str] = []

        self.say('紀錄檔：')
        state: Optional[dict] = None
        try:
            state = self.read_state()
        except Stop as stop:
            self.say(f'  {stop.message}')
            problems.append('紀錄檔')
        else:
            if state is None:
                self.say('  還沒有紀錄檔（第一次 deploy 時會建立）')
            else:
                self.say(f'  現在：{_describe_record(state["current"])}')
                previous = state['previous']
                self.say(f'  上一版：{_describe_record(previous) if previous else "沒有"}')

        self.say(f'容器 {self.s.container}：')
        info = self.inspect_container()
        if not info.exists:
            self.say(f'  不存在（{info.error}）' if info.error else '  不存在')
            problems.append('容器不存在')
        else:
            same = ''
            if state is not None:
                if info.image == state['current']['image_id']:
                    same = '（跟紀錄檔的「現在」一樣）'
                else:
                    same = '（跟紀錄檔的「現在」不一樣）'
                    problems.append('容器的 image 跟紀錄檔不一樣')
            self.say(f'  image：{short_id(info.image)}{same}')
            self.say(f'  狀態：{info.status}')
            self.say(f'  RestartCount：{info.restart_count}')
            self.say(f'  StartedAt：{info.started_at}')
            if info.status != 'running':
                problems.append('容器沒有在跑')
            if info.restart_count != '0':
                problems.append('RestartCount 不是 0')

        current_id = info.image if info.exists and IMAGE_ID_RE.fullmatch(info.image) else None
        if current_id is None:
            self.say('compose 檔：沒有容器的 image ID 可以比對')
        else:
            try:
                count = self.count_in_compose(current_id)
            except OSError as error:
                self.say(f'compose 檔：讀不到（{error}）')
                problems.append('compose 檔讀不到')
            else:
                self.say(f'compose 檔：現在的 ID 出現 {count} 次（應該是 1）')
                if count != 1:
                    problems.append('compose 檔裡現在的 ID 不是剛好 1 次')

        status = self.rt.http_status(self.s.public_check_url, self.s.public_timeout_seconds)
        self.say(f'公開檢查：{describe_status(status)}')
        if status != 200:
            problems.append('公開檢查')

        if problems:
            self.say(f'結果：有地方不對（{"、".join(problems)}）')
            return 1
        self.say('結果：正常')
        return 0


def describe_status(status: Optional[int]) -> str:
    return '連不上' if status is None else f'HTTP {status}'


def _describe_record(record: dict) -> str:
    return f'{short_commit(record)}（{short_id(record["image_id"])}），從 {record["since"]} 開始'


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ''


def _last_lines(text: str, count: int) -> List[str]:
    return text.splitlines()[-count:]


def main(argv: Optional[List[str]] = None, settings: Optional[Settings] = None, runtime: Optional[Runtime] = None) -> int:
    app = App(settings or Settings(), runtime or real_runtime())
    return app.dispatch(list(sys.argv[1:] if argv is None else argv))


if __name__ == '__main__':
    # 畫面輸出一律用 UTF-8、印不出來的字換掉：不要因為終端機的語系設定在換版途中當掉
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    exit_code = main()
    try:
        sys.stdout.flush()
    except (OSError, ValueError):
        # SSH 斷線後畫面寫不出去：把沒寫出去的字丟掉，結束代碼才會是 0、1、2，而不是 Python 的 120
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
    sys.exit(exit_code)
