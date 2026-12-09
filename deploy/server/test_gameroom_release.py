"""deploy/server/gameroom_release.py 的測試（docs/server-release-v1.md 第 12 節）。

不會呼叫真的 docker、不會連網、不會碰真的 /srv、/etc：
docker、網路、時間、輸入（yes）、有效使用者 ID 都換成假的，檔案放在暫存資料夾。

執行（Windows 用 Docker Desktop，測最低支援的 Python 3.10）：
    docker run --rm -v "${PWD}:/src" -w /src python:3.10-slim python -m unittest discover -s deploy/server -v
"""

import datetime
import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from dataclasses import dataclass
from typing import Optional
from unittest import mock

import gameroom_release as gr

# ───────── 測試用的版本 ─────────

OLD_COMMIT = 'a1' * 20
NEW_COMMIT = 'b2' * 20
THIRD_COMMIT = 'c3' * 20
OLD_SHORT = OLD_COMMIT[:12]
NEW_SHORT = NEW_COMMIT[:12]
OLD_ID = 'sha256:' + 'a' * 64
NEW_ID = 'sha256:' + 'b' * 64
THIRD_ID = 'sha256:' + 'd' * 64
NEW_CONFIG_ID = 'sha256:' + 'e' * 64
CLOUDFLARED_ID = 'sha256:' + 'c' * 64

START_LOG = '\n  方塊格奪旗 伺服器已啟動（正式模式）\n\n  本機：     http://localhost:3000\n'
ENV_MISSING_LOG = START_LOG + '\n  Discord 活動未設定（.env 缺少 DISCORD_CLIENT_ID）。奪旗照常可以玩；設定方法見 README。\n'
FAKE_SECRET = 'DISCORD_CLIENT_SECRET=do-not-print-me'

# docker inspect 只能取第 5～9 節列出的欄位
ALLOWED_TEMPLATE_FIELDS = {
    '.Image',
    '.State.Status',
    '.RestartCount',
    '.State.StartedAt',
    '.Id',
    'index .Config.Labels "org.opencontainers.image.revision"',
}
FORBIDDEN_WORDS = {'down', 'stop', 'restart', 'rm', 'prune'}

INITIAL_STARTED_AT = '2026-12-10T11:00:00.123456789Z'
CTRL_C = object()  # 放在 answers 裡：問 yes 時按 Ctrl+C


def compose_text(game_room_id: str, cloudflared_id: str = CLOUDFLARED_ID) -> str:
    """跟伺服器上的 compose 檔差不多的樣子：cloudflared 和 game-room 都用 image ID 固定版本。"""
    return (
        'services:\n'
        '  cloudflared:\n'
        f'    image: {cloudflared_id}\n'
        '    restart: unless-stopped\n'
        '    env_file: /etc/game-room/cloudflared.env\n'
        '  game-room:\n'
        f'    image: {game_room_id}\n'
        '    init: true\n'
        '    read_only: true\n'
        '    env_file: /etc/game-room/game-room.env\n'
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeClock:
    """假的時間：sleep 不會真的等，只把時間往前推。"""

    START = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)

    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds

    def utcnow(self) -> datetime.datetime:
        return self.START + datetime.timedelta(seconds=self.t)

    def text(self) -> str:
        return self.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')


class FakeInterrupts:
    """假的 InterruptFlag：換版期間（armed）按 Ctrl+C 只記下來；其他時候直接丟 KeyboardInterrupt。"""

    def __init__(self):
        self.armed = False
        self.flag = False

    def arm(self) -> None:
        self.armed = True

    def is_set(self) -> bool:
        return self.flag

    def clear(self) -> None:
        self.flag = False

    def press(self) -> None:
        """模擬按一次 Ctrl+C。"""
        if not self.armed:
            raise KeyboardInterrupt()
        self.flag = True


@dataclass
class Behavior:
    """某個 image 被 up 起來之後的樣子。時間從 up 那一刻算（假時間的秒數）。"""

    status: str = 'running'
    restart_at: Optional[float] = None  # 啟動後第幾秒 RestartCount 變成 1
    log: str = START_LOG
    reported_image: Optional[str] = None  # docker inspect 看到的 image（模擬「image 不對」）
    public_status: Optional[int] = 200  # 公開檢查的狀態碼；None 是連不上
    up_code: int = 0  # docker compose up 的結束代碼


class FakeDocker:
    """假的 docker：記下每次呼叫的參數，依照參數回假的結果。不認得的呼叫直接讓測試失敗。"""

    def __init__(self, clock: FakeClock, settings: gr.Settings, interrupts: FakeInterrupts):
        self.clock = clock
        self.settings = settings
        self.interrupts = interrupts
        self.calls = []  # (argv, kwargs)
        # 不該出現的呼叫：除了丟出例外，也記在這裡。腳本的 except 可能吞掉例外，所以測試最後一定檢查這個清單
        self.violations = []
        self.images = {}  # image ID → commit（label）
        self.tags = {}  # tag → image ID
        self.loadable = {}  # tar 檔名 → (tag, 載入後的 ID, label 的 commit)
        self.loaded_paths = []
        self.behaviors = {}  # image ID → Behavior
        self.container = None  # {'image', 'started', 'started_at'}
        self.config_code = 0  # 正式 compose 檔 config --quiet 的結束代碼
        self.temp_config_code = 0  # 暫存檔 config --quiet 的結束代碼
        self.compose_error = ''  # compose 失敗時 docker 印的錯誤訊息
        self.up_log = []  # (image ID, 假時間)
        self.http_calls = []
        self.interrupt = None  # callable(argv) → True 時在這個指令執行中按一次 Ctrl+C

    # ── 測試準備 ──

    def add_image(self, image_id: str, commit: str, tag: Optional[str] = None) -> None:
        self.images[image_id] = commit
        if tag:
            self.tags[tag] = image_id

    def run_container(self, image_id: str, started_at: str = INITIAL_STARTED_AT) -> None:
        self.container = {'image': image_id, 'started': self.clock.t, 'started_at': started_at}

    def behavior(self, image_id: str) -> Behavior:
        return self.behaviors.setdefault(image_id, Behavior())

    def violation(self, message: str):
        self.violations.append(message)
        return AssertionError(message)

    # ── 被腳本呼叫 ──

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        if self.interrupt is not None and self.interrupt(argv):
            # 真的按 Ctrl+C 時，docker 子程序會被停掉（結束代碼 130）；腳本換版期間只記下來
            self.interrupts.press()
            return self._done(argv, 130, err='context canceled\n')
        if argv[:3] != ['docker', '--context', 'default']:
            raise self.violation(f'docker 指令沒有帶 --context default：{argv}')
        args = argv[3:]
        if args[0] == 'compose':
            return self._compose(argv, args, kwargs)
        if args[0] == 'inspect':
            return self._inspect(argv, args)
        if args[:2] == ['image', 'inspect']:
            return self._image_inspect(argv, args)
        if args[:2] == ['image', 'load']:
            return self._image_load(argv, args)
        if args[0] == 'logs':
            return self._logs(argv, args, kwargs)
        raise self.violation(f'沒預料到的 docker 呼叫：{argv}')

    def http_status(self, url: str, timeout: float) -> Optional[int]:
        self.http_calls.append((url, timeout))
        if self.container is None:
            return 502
        return self.behavior(self.container['image']).public_status

    # ── 各個指令 ──

    @staticmethod
    def _done(argv, code=0, out='', err=''):
        return subprocess.CompletedProcess(argv, code, out.encode('utf-8'), err.encode('utf-8'))

    def _compose(self, argv, args, kwargs):
        if args[1:4] != ['-p', self.settings.compose_project, '-f']:
            raise self.violation(f'compose 指令的格式不對：{argv}')
        compose_file = args[4]
        rest = args[5:]
        if rest == ['config', '--quiet']:
            code = self.config_code if compose_file == self.settings.compose_file else self.temp_config_code
            return self._done(argv, code, err=self.compose_error if code else '')
        if rest == ['up', '-d', '--no-deps', self.settings.service]:
            with open(compose_file, encoding='utf-8') as file:
                text = file.read()
            match = re.search(r'  game-room:\n    image: (sha256:[0-9a-f]{64})', text)
            if match is None:
                raise self.violation('假的 docker 在 compose 檔裡找不到 game-room 的 image')
            image_id = match.group(1)
            self.up_log.append((image_id, self.clock.t))
            behavior = self.behavior(image_id)
            # up 回傳非 0 時容器也照樣換成新的（模擬「啟動了但 up 還是報錯」）：腳本要看結束代碼，不能只看容器
            nanos = f'{self.clock.utcnow().strftime("%Y-%m-%dT%H:%M:%S")}.000000001Z'
            self.container = {'image': image_id, 'started': self.clock.t, 'started_at': nanos}
            if behavior.up_code != 0:
                return self._done(argv, behavior.up_code, err=self.compose_error)
            return self._done(argv, 0, err='Container gameroom-prod-game-room-1  Started\n')
        raise self.violation(f'沒預料到的 compose 呼叫：{argv}')

    def _render(self, template: str, values: dict) -> str:
        fields = re.findall(r'\{\{(.*?)\}\}', template)
        for field in fields:
            if field not in ALLOWED_TEMPLATE_FIELDS:
                raise self.violation(f'--format 取了不該取的欄位：{field}')
        rendered = template
        for field in fields:
            rendered = rendered.replace('{{' + field + '}}', values[field])
        return rendered + '\n'

    def _inspect(self, argv, args):
        if '--format' not in args:
            raise self.violation(f'docker inspect 沒有帶 --format：{argv}')
        template = args[args.index('--format') + 1]
        if args[-1] != self.settings.container:
            raise self.violation(f'inspect 了別的東西：{argv}')
        if self.container is None:
            return self._done(argv, 1, err=f'Error: No such container: {self.settings.container}\n')
        behavior = self.behavior(self.container['image'])
        elapsed = self.clock.t - self.container['started']
        restarts = 1 if behavior.restart_at is not None and elapsed >= behavior.restart_at else 0
        values = {
            '.Image': behavior.reported_image or self.container['image'],
            '.State.Status': behavior.status,
            '.RestartCount': str(restarts),
            '.State.StartedAt': self.container['started_at'],
        }
        return self._done(argv, 0, self._render(template, values))

    def _image_inspect(self, argv, args):
        if args[2] != '--format':
            raise self.violation(f'docker image inspect 沒有帶 --format：{argv}')
        template, ref = args[3], args[4]
        image_id = self.tags.get(ref, ref)
        if image_id not in self.images:
            return self._done(argv, 1, err=f'Error: No such image: {ref}\n')
        values = {
            '.Id': image_id,
            'index .Config.Labels "org.opencontainers.image.revision"': self.images[image_id],
        }
        return self._done(argv, 0, self._render(template, values))

    def _image_load(self, argv, args):
        if args[2] != '-i' or len(args) != 4:
            raise self.violation(f'docker image load 的格式不對：{argv}')
        path = args[3]
        self.loaded_paths.append(path)
        entry = self.loadable.get(os.path.basename(path))
        if entry is None or not os.path.isfile(path):
            return self._done(argv, 1, err='open: no such file or directory\n')
        tag, image_id, commit = entry
        self.add_image(image_id, commit, tag)
        return self._done(argv, 0, f'Loaded image: {tag}\n')

    def _logs(self, argv, args, kwargs):
        if args[1] != '--since' or args[3] != self.settings.container:
            raise self.violation(f'docker logs 的格式不對：{argv}')
        if kwargs.get('stderr') is not subprocess.STDOUT:
            raise self.violation('docker logs 要把 stdout 和 stderr 一起收')
        if self.container is None:
            return self._done(argv, 1, err='Error: No such container\n')
        if args[2] != self.container['started_at']:
            raise self.violation(f'docker logs 的 --since 不是這次啟動的時間：{argv}')
        completed = self._done(argv, 0, self.behavior(self.container['image']).log)
        completed.stderr = None
        return completed


# ───────── 共用的測試準備 ─────────


class ReleaseTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = temp.name
        self.srv = os.path.join(self.root, 'srv', 'gameroom')
        self.home = os.path.join(self.root, 'home', 'ch')
        os.makedirs(os.path.join(self.srv, 'releases'))
        os.makedirs(self.home)
        self.settings = gr.Settings(
            compose_file=os.path.join(self.srv, 'compose.prod.yaml'),
            releases_dir=os.path.join(self.srv, 'releases'),
            state_file=os.path.join(self.srv, 'deploy-state.json'),
            history_file=os.path.join(self.srv, 'deploy-history.log'),
            lock_file=os.path.join(self.srv, '.deploy.lock'),
            public_check_url='https://gameroom.example.invalid/api/activity/config',
        )
        self.clock = FakeClock()
        self.interrupts = FakeInterrupts()
        self.docker = FakeDocker(self.clock, self.settings, self.interrupts)
        self.output = []
        self.prompts = []
        self.answers = ['yes']
        self.euid = 0
        self.lock_busy = False
        self.locks = []
        self.signals_prepared = 0
        self.use_real_lock = False
        self.out_broken_after = None  # 印到第幾行之後畫面就寫不出去（模擬 SSH 斷線）
        self.on_output = None  # 每印一行就呼叫（用來在某一行印出來的時候按 Ctrl+C）

        # 正式環境現在跑的是 OLD
        self.write_compose(compose_text(OLD_ID))
        if os.name == 'posix':
            os.chmod(self.settings.compose_file, 0o640)
        self.docker.add_image(OLD_ID, OLD_COMMIT, f'game-room:{OLD_SHORT}')
        self.docker.add_image(CLOUDFLARED_ID, '')
        self.docker.run_container(OLD_ID)

    # ── 假的 Runtime ──

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        # 問 yes 的時候還不能進入「Ctrl+C 只記下來」的狀態，不然按 Ctrl+C 取消不了
        self.assertFalse(self.interrupts.armed, '問 yes 之前就進入換版期間了')
        if not self.answers:
            raise EOFError()
        answer = self.answers.pop(0)
        if answer is CTRL_C:
            self.interrupts.press()
            return ''
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def out(self, text: str) -> None:
        if self.out_broken_after is not None and len(self.output) >= self.out_broken_after:
            raise OSError(5, 'Input/output error')
        self.output.append(text)
        if self.on_output is not None:
            self.on_output(text)

    def press_once(self, condition):
        """回傳一個條件：第一次符合時回 True（在那個 docker 指令執行中按一次 Ctrl+C），之後都回 False。"""
        pressed = []

        def check(argv):
            if pressed or not condition(argv):
                return False
            pressed.append(argv)
            return True

        return check

    def acquire_lock(self, path: str):
        if self.use_real_lock:
            return gr._real_acquire_lock(path)
        if self.lock_busy:
            raise gr.LockBusy()
        self.locks.append(path)
        return lambda: None

    def prepare_signals(self) -> None:
        self.signals_prepared += 1

    def runtime(self) -> gr.Runtime:
        return gr.Runtime(
            run=self.docker,
            http_status=self.docker.http_status,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            utcnow=self.clock.utcnow,
            ask=self.ask,
            geteuid=lambda: self.euid,
            out=self.out,
            acquire_lock=self.acquire_lock,
            prepare_signals=self.prepare_signals,
            interrupts=self.interrupts,
        )

    def run_main(self, *args: str) -> int:
        # 每次執行都是新的程序：上一次換版期間的狀態不會留下來
        self.interrupts.armed = False
        self.interrupts.flag = False
        code = gr.main(list(args), settings=self.settings, runtime=self.runtime())
        self.assert_docker_calls_safe()
        self.assert_short_ids_only()
        return code

    # ── 檔案 ──

    def write_compose(self, text: str) -> None:
        with open(self.settings.compose_file, 'w', encoding='utf-8', newline='\n') as file:
            file.write(text)

    def compose_now(self) -> str:
        with open(self.settings.compose_file, encoding='utf-8') as file:
            return file.read()

    def backups(self):
        return sorted(name for name in os.listdir(self.srv) if name.startswith('compose.prod.yaml.bak-'))

    def leftover_temp_files(self):
        return sorted(name for name in os.listdir(self.srv) if '.tmp-' in name)

    def state(self):
        if not os.path.exists(self.settings.state_file):
            return None
        with open(self.settings.state_file, encoding='utf-8') as file:
            return json.load(file)

    def history_lines(self):
        if not os.path.exists(self.settings.history_file):
            return []
        with open(self.settings.history_file, encoding='utf-8') as file:
            return file.read().splitlines()

    def record(self, image_id, commit, release=None, since='2026-12-01T00:00:00Z'):
        return {'image_id': image_id, 'commit': commit, 'commit_short': commit[:12], 'release': release, 'since': since}

    def given_state(self, current=None, previous=None):
        state = {
            'version': 1,
            'current': current or self.record(OLD_ID, OLD_COMMIT, f'game-room-{OLD_SHORT}-release.json'),
            'previous': previous,
        }
        with open(self.settings.state_file, 'w', encoding='utf-8') as file:
            json.dump(state, file)
        return state

    def make_release(
        self,
        commit=NEW_COMMIT,
        image_id=NEW_ID,
        *,
        folder=None,
        overrides=None,
        name=None,
        loaded_id=None,
        label_commit=None,
        tar_content=None,
        bom=False,
    ) -> str:
        """做一組假的 release.json 和 tar（內容跟 build_release.ps1 產生的欄位一樣）。"""
        folder = folder or self.home
        short = commit[:12]
        tar_name = f'game-room-{short}-linux-amd64.tar'
        content = tar_content if tar_content is not None else f'fake image tar {commit}'.encode('utf-8')
        with open(os.path.join(folder, tar_name), 'wb') as file:
            file.write(content)
        data = {
            'commit': commit,
            'commit_short': short,
            'image_tag': f'game-room:{short}',
            'image_id': image_id,
            'image_config_id': NEW_CONFIG_ID,
            'node_image': 'node@sha256:' + '0' * 64,
            'image_tar': tar_name,
            'image_tar_bytes': len(content),
            'image_tar_sha256': sha256_bytes(content),
            'built_at_utc': '2026-12-09T10:00:00Z',
            'build_seconds': 100,
            'self_check': 'OK',
        }
        for key, value in (overrides or {}).items():
            if value is DELETE:
                data.pop(key, None)
            else:
                data[key] = value
        path = os.path.join(folder, name or f'game-room-{short}-release.json')
        text = json.dumps(data, indent=2) + '\n'
        with open(path, 'wb') as file:
            file.write((b'\xef\xbb\xbf' if bom else b'') + text.encode('utf-8'))
        self.docker.loadable[tar_name] = (
            f'game-room:{short}',
            loaded_id or image_id,
            commit if label_commit is None else label_commit,
        )
        return path

    # ── 檢查 ──

    def assert_docker_calls_safe(self) -> None:
        """第 12 節：config 帶 --quiet、inspect 帶 --format、up 是 up -d --no-deps game-room、
        沒有 down/stop/restart/rm/prune、每次都帶 --context default 和 COMPOSE_DISABLE_ENV_FILE=1。

        跑完之後才檢查記下來的每一次呼叫：腳本的 except 吞不掉這裡的失敗。"""
        self.assertEqual(self.docker.violations, [], '假的 docker 拒絕過的呼叫')
        container = self.settings.container
        for argv, kwargs in self.docker.calls:
            self.assertIsInstance(argv, list, '子程序要用參數清單執行')
            self.assertFalse(kwargs.get('shell', False), '不能用 shell=True')
            self.assertEqual(argv[:3], ['docker', '--context', 'default'])
            env = kwargs.get('env') or {}
            self.assertEqual(env.get('COMPOSE_DISABLE_ENV_FILE'), '1', f'沒有 COMPOSE_DISABLE_ENV_FILE=1：{argv}')
            for key, value in os.environ.items():
                if key != 'COMPOSE_DISABLE_ENV_FILE':
                    self.assertEqual(env.get(key), value, f'其他環境變數要照原樣傳下去：{key}')
            for word in FORBIDDEN_WORDS:
                self.assertNotIn(word, argv, f'不能執行 {word}：{argv}')
            if any('inspect' in word for word in argv):
                self.assertIn('--format', argv, f'inspect 一定要帶 --format：{argv}')
                template = argv[argv.index('--format') + 1]
                fields = re.findall(r'\{\{(.*?)\}\}', template)
                self.assertTrue(fields, f'--format 沒有指定欄位：{argv}')
                for field in fields:
                    self.assertIn(field, ALLOWED_TEMPLATE_FIELDS, f'--format 取了不該取的欄位：{argv}')
            # 只允許這幾種形狀的 docker 指令
            args = argv[3:]
            if args[0] == 'compose':
                self.assertEqual(args[1:4], ['-p', 'gameroom-prod', '-f'])
                self.assertIn(args[5:], (['config', '--quiet'], ['up', '-d', '--no-deps', 'game-room']))
            elif args[0] == 'inspect':
                self.assertEqual(len(args), 6)
                self.assertEqual(args[:3] + [args[3]] + [args[5]], ['inspect', '--type', 'container', '--format', container])
            elif args[:2] == ['image', 'inspect']:
                self.assertEqual(len(args), 5)
                self.assertEqual(args[2], '--format')
            elif args[:2] == ['image', 'load']:
                self.assertEqual(len(args), 4)
                self.assertEqual(args[2], '-i')
                self.assertEqual(os.path.dirname(args[3]), self.settings.releases_dir, '載入的 tar 要在打包檔資料夾')
            elif args[0] == 'logs':
                self.assertEqual(len(args), 4)
                self.assertEqual([args[1], args[3]], ['--since', container])
                self.assertIs(kwargs.get('stderr'), subprocess.STDOUT)
            else:
                self.fail(f'不允許的 docker 指令：{argv}')

    def assert_short_ids_only(self) -> None:
        """第 10 節：畫面上的 image ID 只印前 19 個字。"""
        for image_id in (OLD_ID, NEW_ID, THIRD_ID, NEW_CONFIG_ID, CLOUDFLARED_ID):
            for line in self.output:
                self.assertNotIn(image_id, line, '畫面上不能印完整的 image ID')

    def compose_calls(self, command: str):
        return [argv for argv, _ in self.docker.calls if argv[3] == 'compose' and command in argv[8:]]

    def assert_result(self, code: int, expected_code: int, result_line: str) -> None:
        self.assertEqual(self.output[-1], result_line, '\n'.join(self.output))
        self.assertEqual(code, expected_code, '\n'.join(self.output))

    def assert_failed_unchanged(self, code: int, reason: str) -> None:
        """換 compose 之前就停下來：結束代碼 1、compose 沒變、沒有備份、沒有 up。"""
        self.assert_result(code, 1, f'結果：失敗，沒有變更（{reason}）')
        self.assertEqual(self.compose_now(), compose_text(OLD_ID))
        self.assertEqual(self.backups(), [])
        self.assertEqual(self.compose_calls('up'), [])
        self.assertEqual(self.leftover_temp_files(), [])

    def assert_reverted(
        self, code: int, state_before, action='deploy', original=OLD_ID, attempted=NEW_ID, unexpected_error_ok=False
    ) -> None:
        """第 9 節：自動換回成功：compose 回到原本內容、紀錄檔沒變、結束代碼 1。"""
        if not unexpected_error_ok:
            _no_unexpected_errors(self)
        original_short = OLD_SHORT if original == OLD_ID else NEW_SHORT
        attempted_short = NEW_SHORT if attempted == NEW_ID else OLD_SHORT
        self.assert_result(code, 1, f'結果：失敗，已經自動換回 {original_short}，這次的變更沒有生效')
        self.assertIn(f'新版本沒有通過檢查，自動換回 {original_short}', self.output)
        self.assertEqual(self.compose_now(), compose_text(original))
        self.assertEqual(self.state(), state_before)
        self.assertEqual(self.docker.container['image'], original)
        self.assertEqual(len(self.history_lines()), 1)
        self.assertRegex(
            self.history_lines()[-1],
            rf'^\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}Z {action} reverted {original_short} -> {attempted_short}$',
        )
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.leftover_temp_files(), [])

    def assert_broken(self, code: int, state_before, action='deploy', original=OLD_ID) -> None:
        """第 9 節：自動換回也失敗：AMaS 那句、備份檔路徑、結果行、結束代碼 2、歷史紀錄 broken、紀錄檔沒變。"""
        _no_unexpected_errors(self)
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.assertIn('自動換回也失敗，遊戲室現在可能打不開。請把這個畫面的內容帶到 AMaS Project', self.output)
        self.assertIn(f'compose 備份檔：{os.path.join(self.srv, backups[0])}', self.output)
        self.assert_result(code, 2, '結果：失敗，自動換回也失敗，遊戲室現在可能打不開')
        self.assertEqual(self.state(), state_before)
        self.assertEqual(self.compose_now(), compose_text(original))
        self.assertEqual(len(self.history_lines()), 1)
        self.assertRegex(self.history_lines()[0], rf' {action} broken ')
        self.assertEqual(self.leftover_temp_files(), [])


DELETE = object()


def _no_unexpected_errors(test: ReleaseTestCase) -> None:
    test.assertFalse(
        any('沒預料到的錯誤' in line for line in test.output),
        '原因不能是沒預料到的錯誤：\n' + '\n'.join(test.output),
    )


# ───────── 第 3、4 節：固定的值與安全規則 ─────────


class FixedValuesAndSafetyTest(ReleaseTestCase):
    def test_第3節_固定的值跟規格表格一樣(self):
        settings = gr.Settings()
        self.assertEqual(settings.compose_file, '/srv/gameroom/compose.prod.yaml')
        self.assertEqual(settings.compose_project, 'gameroom-prod')
        self.assertEqual(settings.service, 'game-room')
        self.assertEqual(settings.container, 'gameroom-prod-game-room-1')
        self.assertEqual(settings.releases_dir, '/srv/gameroom/releases')
        self.assertEqual(settings.state_file, '/srv/gameroom/deploy-state.json')
        self.assertEqual(settings.history_file, '/srv/gameroom/deploy-history.log')
        self.assertEqual(settings.lock_file, '/srv/gameroom/.deploy.lock')
        self.assertEqual(settings.public_check_url, 'https://gameroom.ravenchlab.com/api/activity/config')
        self.assertEqual(settings.container_wait_seconds, 60)
        self.assertEqual(settings.container_poll_seconds, 2)
        self.assertEqual(settings.observe_seconds, 10)
        self.assertEqual(settings.public_wait_seconds, 60)
        self.assertEqual(settings.public_retry_seconds, 3)
        self.assertEqual(settings.public_timeout_seconds, 10)

    def test_第2節_檔案第一行是python3而且用LF換行(self):
        with open(gr.__file__, 'rb') as file:
            content = file.read()
        self.assertTrue(content.startswith(b'#!/usr/bin/env python3\n'))
        self.assertNotIn(b'\r\n', content)

    def test_第4節_Unix才有的模組只在函式裡面import(self):
        with open(gr.__file__, encoding='utf-8') as file:
            lines = file.read().splitlines()
        top_level_imports = [line for line in lines if re.match(r'(import|from) ', line)]
        for module in ('fcntl', 'signal', 'pwd', 'grp', 'termios'):
            self.assertFalse(any(module in line for line in top_level_imports), f'{module} 不能在最上面 import')

    def test_第4節_不是root就停下來(self):
        self.euid = 1000
        for args in (['deploy', self.make_release()], ['rollback'], ['status']):
            with self.subTest(args=args[0]):
                self.output.clear()
                code = self.run_main(*args)
                self.assertIn('請先 sudo -i 再執行', self.output)
                self.assert_result(code, 1, '結果：失敗，沒有變更（不是 root）')
        self.assertEqual(self.docker.calls, [])
        self.assertIsNone(self.state())

    def test_第4節_拿不到鎖就停下來(self):
        self.lock_busy = True
        code = self.run_main('deploy', self.make_release())
        self.assertIn('另一個部署或退版正在進行', self.output)
        self.assert_failed_unchanged(code, '另一個部署或退版正在進行')
        self.assertEqual(self.docker.calls, [])

    @unittest.skipUnless(os.name == 'posix', '鎖定檔用 fcntl.flock，只有 Unix 能測')
    def test_第4節_真的鎖定檔被別人拿著時deploy和rollback馬上停下來(self):
        self.use_real_lock = True
        release_other = gr._real_acquire_lock(self.settings.lock_file)  # 模擬另一個正在跑的部署
        try:
            for args in (['deploy', self.make_release()], ['rollback']):
                with self.subTest(args=args[0]):
                    self.output.clear()
                    code = self.run_main(*args)
                    self.assert_failed_unchanged(code, '另一個部署或退版正在進行')
            self.assertEqual(self.docker.calls, [])
        finally:
            release_other()
        # 放開之後就拿得到（鎖定檔留著，不刪）
        self.given_state()
        self.output.clear()
        self.assertEqual(self.run_main('rollback'), 1)
        self.assertEqual(self.output[-1], '結果：失敗，沒有變更（沒有上一版可以退）')
        self.assertTrue(os.path.exists(self.settings.lock_file))

    def test_第4節_status不用鎖(self):
        self.lock_busy = True
        code = self.run_main('status')
        self.assert_result(code, 0, '結果：正常')
        self.assertEqual(self.locks, [])

    def test_第4節_compose的錯誤訊息不印出來_避免帶出秘密(self):
        self.given_state()
        self.docker.config_code = 1
        self.docker.compose_error = f'failed to read /etc/game-room/game-room.env: line 2: {FAKE_SECRET}'
        code = self.run_main('deploy', self.make_release())
        self.assert_failed_unchanged(code, 'compose 檔沒有通過檢查')
        self.assertFalse(any('do-not-print-me' in line for line in self.output))

    def test_第4節_up失敗時compose的錯誤訊息也不印(self):
        self.given_state()
        self.docker.compose_error = f'invalid env: {FAKE_SECRET}'
        self.docker.behavior(NEW_ID).up_code = 1
        self.run_main('deploy', self.make_release())
        self.assertFalse(any('do-not-print-me' in line for line in self.output))

    def test_指令打錯時印用法_結束代碼1(self):
        for args in ([], ['deploy'], ['rollback', 'x'], ['status', 'x'], ['oops'], ['deploy', 'a', 'b']):
            with self.subTest(args=args):
                self.output.clear()
                code = self.run_main(*args)
                self.assertTrue(self.output[0].startswith('用法：'))
                self.assert_result(code, 1, '結果：失敗，沒有變更（指令不對）')
        self.assertEqual(self.docker.calls, [])


# ───────── 第 5 節：找出現在跑的版本 ─────────


class CurrentVersionTest(ReleaseTestCase):
    def test_第5節_第一次使用建立紀錄檔_previous是null_歷史紀錄有init(self):
        self.answers = ['no']  # 建好紀錄檔之後取消，不換版
        code = self.run_main('deploy', self.make_release())
        self.assert_result(code, 0, '結果：沒有變更（已取消）')
        self.assertIn('第一次使用，已建立紀錄檔', self.output)
        self.assertEqual(
            self.state(),
            {
                'version': 1,
                'current': {
                    'image_id': OLD_ID,
                    'commit': OLD_COMMIT,
                    'commit_short': OLD_SHORT,
                    'release': None,
                    'since': '2026-12-10T11:00:00Z',  # 容器的 StartedAt 取到秒
                },
                'previous': None,
            },
        )
        self.assertEqual(self.history_lines(), [f'2026-12-10T12:00:00Z init ok - -> {OLD_SHORT}'])
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(os.stat(self.settings.state_file).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(self.settings.history_file).st_mode), 0o600)

    def test_第5節_第一次使用時歷史紀錄寫不進去_只提醒_紀錄檔照樣建立(self):
        os.makedirs(self.settings.history_file)
        self.answers = ['no']
        code = self.run_main('deploy', self.make_release())
        self.assert_result(code, 0, '結果：沒有變更（已取消）')
        self.assertTrue(any(line.startswith('注意：歷史紀錄寫不進去') for line in self.output))
        self.assertEqual(self.state()['current']['image_id'], OLD_ID)

    def test_第5節_第一次使用時image的label讀不到就記空字串(self):
        self.docker.images[OLD_ID] = ''
        self.run_main('rollback')
        self.assertEqual(self.state()['current']['commit'], '')
        self.assertEqual(self.state()['current']['commit_short'], '')
        self.assertEqual(self.history_lines(), ['2026-12-10T12:00:00Z init ok - -> ?'])
        self.assertEqual(self.output[-1], '結果：失敗，沒有變更（沒有上一版可以退）')

    def test_第5節_容器不存在就停下來(self):
        self.docker.container = None
        code = self.run_main('deploy', self.make_release())
        self.assert_failed_unchanged(code, '容器不存在')
        self.assertIsNone(self.state())

    def test_第5節_現在的ID在compose裡出現0次就停下來(self):
        self.write_compose(compose_text(THIRD_ID))
        code = self.run_main('deploy', self.make_release())
        self.assertIn('compose 檔跟正在跑的容器對不起來，請帶回 AMaS Project', self.output)
        self.assertEqual(code, 1)
        self.assertEqual(self.output[-1], '結果：失敗，沒有變更（compose 檔跟正在跑的容器對不起來）')
        self.assertEqual(self.compose_now(), compose_text(THIRD_ID))
        self.assertEqual(self.backups(), [])
        self.assertIsNone(self.state())
        self.assertEqual(self.history_lines(), [])

    def test_第5節_現在的ID在compose裡出現2次就停下來(self):
        self.write_compose(compose_text(OLD_ID, cloudflared_id=OLD_ID))
        code = self.run_main('deploy', self.make_release())
        self.assertIn('compose 檔跟正在跑的容器對不起來，請帶回 AMaS Project', self.output)
        self.assertEqual(code, 1)
        self.assertEqual(self.output[-1], '結果：失敗，沒有變更（compose 檔跟正在跑的容器對不起來）')
        self.assertEqual(self.compose_now(), compose_text(OLD_ID, cloudflared_id=OLD_ID))
        self.assertEqual(self.backups(), [])
        self.assertIsNone(self.state())
        self.assertEqual(self.history_lines(), [])

    def test_第5節_紀錄檔跟容器對不起來就停下來(self):
        state = self.given_state(current=self.record(THIRD_ID, THIRD_COMMIT))
        code = self.run_main('deploy', self.make_release())
        self.assertIn('紀錄檔跟正在跑的容器對不起來，請帶回 AMaS Project', self.output)
        self.assert_failed_unchanged(code, '紀錄檔跟正在跑的容器對不起來')
        self.assertEqual(self.state(), state)

    def test_第5節_紀錄檔讀不懂就停下來_不覆寫(self):
        with open(self.settings.state_file, 'w', encoding='utf-8') as file:
            file.write('{ 壞掉的 json')
        code = self.run_main('deploy', self.make_release())
        self.assert_failed_unchanged(code, '紀錄檔讀不懂')
        with open(self.settings.state_file, encoding='utf-8') as file:
            self.assertEqual(file.read(), '{ 壞掉的 json')


# ───────── 第 6 節第 3～9 步：release.json、搬檔、載入、核對 ─────────


class ReleaseCheckTest(ReleaseTestCase):
    def setUp(self):
        super().setUp()
        self.state_before = self.given_state()

    def assert_rejected(self, path: str, reason: str) -> None:
        code = self.run_main('deploy', path)
        self.assert_failed_unchanged(code, reason)
        self.assertEqual(self.docker.loaded_paths, [], '檢查沒過就不能載入 image')
        self.assertEqual(self.state(), self.state_before)
        self.assertEqual(self.history_lines(), [])

    def test_第6節_release_json的commit不是40個小寫十六進位字(self):
        self.assert_rejected(self.make_release(overrides={'commit': NEW_COMMIT.upper()}), 'release.json 的 commit 不對')

    def test_第6節_release_json沒有commit欄位(self):
        self.assert_rejected(self.make_release(overrides={'commit': DELETE}), 'release.json 的 commit 不對')

    def test_第6節_release_json的commit_short不等於commit前12個字(self):
        path = self.make_release(overrides={'commit_short': NEW_COMMIT[1:13]})
        self.assert_rejected(path, 'release.json 的 commit_short 不對')

    def test_第6節_release_json的image_tag不對(self):
        self.assert_rejected(self.make_release(overrides={'image_tag': 'game-room:latest'}), 'release.json 的 image_tag 不對')

    def test_第6節_release_json的image_id格式不對(self):
        self.assert_rejected(self.make_release(overrides={'image_id': 'sha256:' + 'B' * 64}), 'release.json 的 image_id 不對')

    def test_第6節_release_json的image_tar名稱不對(self):
        self.assert_rejected(self.make_release(overrides={'image_tar': 'game-room.tar'}), 'release.json 的 image_tar 不對')

    def test_第6節_release_json的image_tar帶資料夾路徑(self):
        for tar in (f'sub/game-room-{NEW_SHORT}-linux-amd64.tar', f'..\\game-room-{NEW_SHORT}-linux-amd64.tar'):
            with self.subTest(image_tar=tar):
                self.output.clear()
                path = self.make_release(overrides={'image_tar': tar})
                self.assert_rejected(path, 'release.json 的 image_tar 不對')
                self.assertTrue(any('不能有資料夾路徑' in line for line in self.output))

    def test_第6節_release_json的image_tar_sha256格式不對(self):
        path = self.make_release(overrides={'image_tar_sha256': 'A' * 64})
        self.assert_rejected(path, 'release.json 的 image_tar_sha256 不對')

    def test_第6節_release_json的self_check不是OK(self):
        self.assert_rejected(self.make_release(overrides={'self_check': 'FAILED'}), 'release.json 的 self_check 不對')

    def test_第6節_release_json自己的檔名不對(self):
        self.assert_rejected(self.make_release(name='release.json'), 'release.json 的檔名不對')

    def test_第6節_tar檔不在release_json同一個資料夾(self):
        path = self.make_release()
        os.remove(os.path.join(self.home, f'game-room-{NEW_SHORT}-linux-amd64.tar'))
        self.assert_rejected(path, '找不到 tar 檔')

    def test_第6節_tar的SHA256不符(self):
        path = self.make_release()
        with open(os.path.join(self.home, f'game-room-{NEW_SHORT}-linux-amd64.tar'), 'ab') as file:
            file.write(b'broken')
        self.assert_rejected(path, 'tar 檔的 SHA256 不符')
        self.assertTrue(os.path.exists(path), '原本的檔不能動')

    def test_第6節_release_json不是JSON(self):
        path = os.path.join(self.home, f'game-room-{NEW_SHORT}-release.json')
        with open(path, 'w', encoding='utf-8') as file:
            file.write('not json')
        self.assert_rejected(path, 'release.json 讀不懂')

    def test_第6節_release_json有BOM也能讀(self):
        code = self.run_main('deploy', self.make_release(bom=True))
        self.assertEqual(code, 0, '\n'.join(self.output))

    # ── 第 5 步：搬檔 ──

    def test_第6節_搬檔_release_json已經在打包檔資料夾就不用搬(self):
        path = self.make_release(folder=self.settings.releases_dir)
        code = self.run_main('deploy', path)
        self.assertEqual(code, 0, '\n'.join(self.output))
        self.assertIn('  release.json 已經在打包檔資料夾，不用搬', self.output)
        self.assertEqual(
            self.docker.loaded_paths,
            [os.path.join(self.settings.releases_dir, f'game-room-{NEW_SHORT}-linux-amd64.tar')],
        )
        self.assertEqual(self.state()['current']['release'], f'game-room-{NEW_SHORT}-release.json')

    def test_第6節_搬檔_打包檔資料夾有同名同內容的檔就直接用那邊的_原本的檔不動(self):
        self.make_release(folder=self.settings.releases_dir)
        path = self.make_release()
        code = self.run_main('deploy', path)
        self.assertEqual(code, 0, '\n'.join(self.output))
        self.assertTrue(os.path.exists(path))
        self.assertTrue(os.path.exists(os.path.join(self.home, f'game-room-{NEW_SHORT}-linux-amd64.tar')))
        self.assertEqual(sum('直接用那邊的' in line for line in self.output), 2)
        self.assertEqual(
            self.docker.loaded_paths,
            [os.path.join(self.settings.releases_dir, f'game-room-{NEW_SHORT}-linux-amd64.tar')],
        )

    def test_第6節_搬檔_打包檔資料夾有同名不同內容的檔就停下來_兩個檔都不動(self):
        self.make_release(folder=self.settings.releases_dir, tar_content=b'another build')
        path = self.make_release()
        self.assert_rejected(path, '打包檔資料夾裡有同名但內容不一樣的檔案')
        self.assertTrue(os.path.exists(path))
        self.assertTrue(os.path.exists(os.path.join(self.home, f'game-room-{NEW_SHORT}-linux-amd64.tar')))
        with open(os.path.join(self.settings.releases_dir, f'game-room-{NEW_SHORT}-linux-amd64.tar'), 'rb') as file:
            self.assertEqual(file.read(), b'another build')

    def test_第6節_搬檔_release_json同名不同內容也停下來_tar也不先搬(self):
        self.make_release(folder=self.settings.releases_dir, overrides={'build_seconds': 999})
        os.remove(os.path.join(self.settings.releases_dir, f'game-room-{NEW_SHORT}-linux-amd64.tar'))
        path = self.make_release()
        self.assert_rejected(path, '打包檔資料夾裡有同名但內容不一樣的檔案')
        self.assertTrue(os.path.exists(os.path.join(self.home, f'game-room-{NEW_SHORT}-linux-amd64.tar')))
        self.assertFalse(os.path.exists(os.path.join(self.settings.releases_dir, f'game-room-{NEW_SHORT}-linux-amd64.tar')))

    def test_第6節_搬檔_沒有同名的檔就搬過去_權限600(self):
        path = self.make_release()
        self.assertEqual(self.run_main('deploy', path), 0, '\n'.join(self.output))
        for name in (f'game-room-{NEW_SHORT}-release.json', f'game-room-{NEW_SHORT}-linux-amd64.tar'):
            moved = os.path.join(self.settings.releases_dir, name)
            self.assertTrue(os.path.exists(moved))
            self.assertFalse(os.path.exists(os.path.join(self.home, name)))
            if os.name == 'posix':
                self.assertEqual(stat.S_IMODE(os.stat(moved).st_mode), 0o600)

    def test_第6節_搬檔_打包檔資料夾不存在就停下來(self):
        shutil.rmtree(self.settings.releases_dir)
        self.assert_rejected(self.make_release(), '打包檔資料夾不存在')

    # ── 第 6、7 步：載入與核對 ──

    def test_第6節_載入後ID不符就停下來(self):
        code = self.run_main('deploy', self.make_release(loaded_id=THIRD_ID))
        self.assert_failed_unchanged(code, 'image ID 不符')
        self.assertIn(f'  release.json 的 image_id：{NEW_ID[:19]}', self.output)
        self.assertIn(f'  載入之後：{THIRD_ID[:19]}', self.output)

    def test_第6節_載入後ID等於image_config_id就請帶回AMaS(self):
        code = self.run_main('deploy', self.make_release(loaded_id=NEW_CONFIG_ID))
        self.assertIn('伺服器的 Docker 存 image 的方式跟以前不一樣，請帶回 AMaS Project', self.output)
        self.assert_failed_unchanged(code, '載入後的 ID 是 image_config_id')

    def test_第6節_image的label_commit不符就停下來(self):
        code = self.run_main('deploy', self.make_release(label_commit=THIRD_COMMIT))
        self.assert_failed_unchanged(code, 'image 的 commit 不符')

    def test_第6節_載入失敗就停下來(self):
        path = self.make_release()
        del self.docker.loadable[f'game-room-{NEW_SHORT}-linux-amd64.tar']
        self.assert_failed_unchanged(self.run_main('deploy', path), '載入 image 失敗')

    # ── 第 8～10 步 ──

    def test_第6節_新版本等於現在的版本_沒有變更_沒有備份_compose沒變(self):
        path = self.make_release(commit=OLD_COMMIT, image_id=OLD_ID)
        code = self.run_main('deploy', path)
        self.assertIn('正式環境已經是這一版，不用換', self.output)
        self.assert_result(code, 0, '結果：沒有變更（正式環境已經是這一版）')
        self.assertEqual(self.compose_now(), compose_text(OLD_ID))
        self.assertEqual(self.backups(), [])
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.compose_calls('up'), [])
        self.assertEqual(self.state(), self.state_before)
        self.assertEqual(self.history_lines(), [])

    def test_第6節_新ID已經出現在compose裡_例如跟cloudflared一樣_就停下來(self):
        path = self.make_release(image_id=CLOUDFLARED_ID)
        self.assert_failed_unchanged(self.run_main('deploy', path), '新的 image ID 已經出現在 compose 檔裡')
        self.assertEqual(self.prompts, [])

    def test_第6節_確認時印出現在和新的版本(self):
        self.answers = ['no']
        self.run_main('deploy', self.make_release())
        self.assertIn(f'現在：{OLD_SHORT}（{OLD_ID[:19]}）→ 新：{NEW_SHORT}（{NEW_ID[:19]}）', self.output)
        self.assertEqual(self.prompts, ['確定要換嗎？輸入 yes 繼續：'])

    def assert_cancelled(self, code: int) -> None:
        self.assertIn('已取消，沒有變更', self.output)
        self.assert_result(code, 0, '結果：沒有變更（已取消）')
        self.assertEqual(self.compose_now(), compose_text(OLD_ID))
        self.assertEqual(self.backups(), [])
        self.assertEqual(self.compose_calls('up'), [])
        self.assertEqual(self.state(), self.state_before)
        self.assertEqual(self.history_lines(), [])

    def test_第6節_輸入不是yes_直接按Enter_沒有變更沒有備份(self):
        self.answers = ['']
        self.assert_cancelled(self.run_main('deploy', self.make_release()))

    def test_第6節_輸入不是yes_輸入no或大寫YES_沒有變更沒有備份(self):
        for answer in ('no', 'YES', 'yes please'):
            with self.subTest(answer=answer):
                self.output.clear()
                self.answers = [answer]
                self.assert_cancelled(self.run_main('deploy', self.make_release()))

    def test_第6節_輸入結束_沒有變更沒有備份(self):
        self.answers = []
        self.assert_cancelled(self.run_main('deploy', self.make_release()))

    def test_第6節_問yes時按CtrlC當成取消(self):
        self.answers = [CTRL_C]
        self.assert_cancelled(self.run_main('deploy', self.make_release()))

    def test_第6節_換compose之前按CtrlC_失敗沒有變更(self):
        self.docker.interrupt = lambda argv: argv[3:5] == ['image', 'load']
        code = self.run_main('deploy', self.make_release())
        self.assert_failed_unchanged(code, '被 Ctrl+C 中斷')


# ───────── 第 6 節第 11～15 步、第 8 節：換版成功 ─────────


class DeploySuccessTest(ReleaseTestCase):
    def test_第6節_成功_compose裡新ID剛好一處_cloudflared的ID沒變_有備份_紀錄檔正確_歷史紀錄一行(self):
        old_state = self.given_state()
        path = self.make_release()
        real_copy2 = shutil.copy2
        armed_at_backup = []

        def copy2(source, target):
            armed_at_backup.append(self.interrupts.armed)
            return real_copy2(source, target)

        with mock.patch.object(gr.shutil, 'copy2', copy2):
            code = self.run_main('deploy', path)
        self.assertEqual(armed_at_backup, [True], '備份 compose 之前就要進入「Ctrl+C 只記下來」')

        self.assertEqual(self.output[-2], '要退回上一版：/srv/gameroom/bin/gameroom-release rollback')
        self.assert_result(code, 0, f'結果：成功，現在是 {NEW_SHORT}（上一版 {OLD_SHORT}）')

        compose = self.compose_now()
        self.assertEqual(compose.count(NEW_ID), 1)
        self.assertNotIn(OLD_ID, compose)
        self.assertEqual(compose.count(CLOUDFLARED_ID), 1)
        self.assertEqual(compose, compose_text(NEW_ID))

        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.assertRegex(backups[0], r'^compose\.prod\.yaml\.bak-\d{8}T\d{6}Z$')
        with open(os.path.join(self.srv, backups[0]), encoding='utf-8') as file:
            self.assertEqual(file.read(), compose_text(OLD_ID))

        state = self.state()
        self.assertEqual(state['version'], 1)
        self.assertEqual(state['previous'], old_state['current'])
        self.assertEqual(
            state['current'],
            {
                'image_id': NEW_ID,
                'commit': NEW_COMMIT,
                'commit_short': NEW_SHORT,
                'release': f'game-room-{NEW_SHORT}-release.json',
                'since': self.clock.text(),
            },
        )
        history = self.history_lines()
        self.assertEqual(len(history), 1)
        self.assertRegex(history[0], rf'^\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}Z deploy ok {OLD_SHORT} -> {NEW_SHORT}$')

        self.assertEqual(self.docker.container['image'], NEW_ID)
        self.assertEqual(len(self.compose_calls('up')), 1)
        self.assertEqual(self.leftover_temp_files(), [])
        self.assertEqual(self.signals_prepared, 1)
        self.assertEqual(self.locks, [self.settings.lock_file])

        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(os.stat(self.settings.compose_file).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(self.settings.state_file).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(self.settings.history_file).st_mode), 0o600)
            # 備份檔保留原本的權限
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.srv, backups[0])).st_mode), 0o640)

    def test_第6節_換compose時先用暫存檔跑config_quiet(self):
        self.given_state()
        self.run_main('deploy', self.make_release())
        config_files = [argv[7] for argv in self.compose_calls('config')]
        self.assertEqual(config_files[0], self.settings.compose_file)  # 第 1 步
        self.assertEqual(os.path.dirname(config_files[1]), self.srv)  # 第 12 步：同一個資料夾的暫存檔
        self.assertNotEqual(config_files[1], self.settings.compose_file)

    def test_第6節_換compose時暫存檔的config_quiet失敗_compose沒變(self):
        state = self.given_state()
        self.docker.temp_config_code = 1
        code = self.run_main('deploy', self.make_release())
        self.assert_result(code, 1, '結果：失敗，沒有變更（新的 compose 檔沒有通過檢查）')
        self.assertEqual(self.compose_now(), compose_text(OLD_ID))
        self.assertEqual(self.leftover_temp_files(), [])
        self.assertEqual(self.compose_calls('up'), [])
        self.assertEqual(self.state(), state)
        self.assertEqual(self.history_lines(), [])

    def test_第6節_用暫存檔檢查compose時按CtrlC_失敗沒有變更(self):
        state = self.given_state()
        self.docker.interrupt = lambda argv: 'config' in argv and argv[7] != self.settings.compose_file
        code = self.run_main('deploy', self.make_release())
        self.assert_result(code, 1, '結果：失敗，沒有變更（被 Ctrl+C 中斷）')
        self.assertEqual(self.compose_now(), compose_text(OLD_ID))
        self.assertEqual(self.leftover_temp_files(), [])
        self.assertEqual(self.compose_calls('up'), [])
        self.assertEqual(self.state(), state)
        self.assertEqual(self.history_lines(), [])

    def test_第6節_compose備份檔同名已經存在就停下來_不覆蓋(self):
        self.given_state()
        existing = os.path.join(self.srv, 'compose.prod.yaml.bak-20261210T120000Z')
        with open(existing, 'w', encoding='utf-8') as file:
            file.write('older backup')
        code = self.run_main('deploy', self.make_release())
        self.assert_result(code, 1, '結果：失敗，沒有變更（備份檔已經存在）')
        with open(existing, encoding='utf-8') as file:
            self.assertEqual(file.read(), 'older backup')
        self.assertEqual(self.compose_now(), compose_text(OLD_ID))

    def test_第8節_檢查的時間_容器最多等60秒每2秒_再觀察10秒(self):
        self.given_state()
        self.docker.behavior(NEW_ID).log = 'still starting'
        self.run_main('deploy', self.make_release())
        # 新版：等 60 秒（看 31 次，中間睡 30 次 2 秒）就判定失敗；換回的舊版馬上通過、觀察 10 秒
        self.assertEqual(self.clock.sleeps, [2] * 30 + [10])

    def test_第8節_失敗時印出最後30行log(self):
        self.given_state()
        self.docker.behavior(NEW_ID).log = '\n'.join(f'log line {n:02d}' for n in range(1, 51)) + '\n'
        self.run_main('deploy', self.make_release())
        self.assertIn('  | log line 50', self.output)
        self.assertIn('  | log line 21', self.output)
        self.assertNotIn('  | log line 20', self.output)
        self.assertTrue(any('啟動訊息' in line for line in self.output))

    def test_第8節_公開檢查不是200時等3秒再試_只印狀態碼(self):
        self.given_state()
        statuses = iter([502, None, 200])

        def flaky(url, timeout):
            self.docker.http_calls.append((url, timeout))
            return next(statuses)

        self.docker.http_status = flaky
        code = self.run_main('deploy', self.make_release())
        self.assertEqual(code, 0, '\n'.join(self.output))
        self.assertIn('  HTTP 502，3 秒後再試', self.output)
        self.assertIn('  連不上，3 秒後再試', self.output)
        self.assertEqual(self.clock.sleeps, [10, 3, 3])
        self.assertEqual(self.docker.http_calls, [(self.settings.public_check_url, 10)] * 3)

    def test_SSH斷線後畫面寫不出去也會把換版做完(self):
        self.given_state()
        self.out_broken_after = 25  # 問完 yes 之後畫面就寫不出去了
        code = self.run_main('deploy', self.make_release())
        self.assertEqual(code, 0)
        self.assertEqual(self.state()['current']['image_id'], NEW_ID)
        self.assertRegex(self.history_lines()[-1], rf'deploy ok {OLD_SHORT} -> {NEW_SHORT}$')

    def test_歷史紀錄寫不進去只提醒_仍算成功(self):
        self.given_state()
        os.makedirs(self.settings.history_file)  # 讓它寫不進去
        code = self.run_main('deploy', self.make_release())
        self.assert_result(code, 0, f'結果：成功，現在是 {NEW_SHORT}（上一版 {OLD_SHORT}）')
        self.assertTrue(any(line.startswith('注意：歷史紀錄寫不進去') for line in self.output))
        self.assertEqual(self.state()['current']['image_id'], NEW_ID)


# ───────── 第 8、9 節：檢查失敗 → 自動換回 ─────────


class DeployRevertTest(ReleaseTestCase):
    def setUp(self):
        super().setUp()
        self.state_before = self.given_state()

    def deploy_and_expect_revert(self, unexpected_error_ok=False) -> None:
        code = self.run_main('deploy', self.make_release())
        self.assert_reverted(code, self.state_before, unexpected_error_ok=unexpected_error_ok)
        self.assertEqual([image for image, _ in self.docker.up_log], [NEW_ID, OLD_ID])

    def test_第8節_image不對_自動換回(self):
        self.docker.behavior(NEW_ID).reported_image = THIRD_ID
        self.deploy_and_expect_revert()
        self.assertIn(f'  - image：{THIRD_ID[:19]}（應該是 {NEW_ID[:19]}）', self.output)

    def test_第8節_狀態不是running_自動換回(self):
        self.docker.behavior(NEW_ID).status = 'restarting'
        self.deploy_and_expect_revert()
        self.assertIn('  - 狀態：restarting（應該是 running）', self.output)

    def test_第8節_RestartCount不是0_自動換回(self):
        self.docker.behavior(NEW_ID).restart_at = 0
        self.deploy_and_expect_revert()
        self.assertIn('  - RestartCount：1（應該是 0）', self.output)

    def test_第8節_等不到啟動訊息_自動換回(self):
        self.docker.behavior(NEW_ID).log = 'npm error something\n'
        self.deploy_and_expect_revert()
        self.assertIn('  | npm error something', self.output)

    def test_第8節_log出現Discord活動未設定就馬上判定失敗_自動換回(self):
        self.docker.behavior(NEW_ID).log = ENV_MISSING_LOG
        self.deploy_and_expect_revert()
        # 馬上失敗：新版 up 之後沒有等任何一次 2 秒就開始換回
        self.assertEqual(self.docker.up_log, [(NEW_ID, 0), (OLD_ID, 0)])
        self.assertTrue(any('Discord 活動未設定' in line and '環境變數沒進去' in line for line in self.output))

    def test_第8節_觀察10秒內重啟_自動換回(self):
        self.docker.behavior(NEW_ID).restart_at = 5
        self.deploy_and_expect_revert()
        self.assertIn('  - 觀察 10 秒後 RestartCount：1（應該是 0）', self.output)

    def test_第8節_公開檢查不是200_自動換回(self):
        self.docker.behavior(NEW_ID).public_status = 503
        self.deploy_and_expect_revert()
        self.assertIn('  - 公開檢查：HTTP 503（應該是 HTTP 200）', self.output)

    def test_第8節_公開檢查連不上_自動換回(self):
        self.docker.behavior(NEW_ID).public_status = None
        self.deploy_and_expect_revert()
        self.assertIn('  - 公開檢查：連不上（應該是 HTTP 200）', self.output)

    def test_第6節_up回傳非0_自動換回(self):
        self.docker.behavior(NEW_ID).up_code = 1  # 假的 docker 這時容器還是換成了新版、而且看起來正常
        self.deploy_and_expect_revert()
        self.assertIn('docker compose up 失敗（結束代碼 1）', self.output)
        self.assertEqual(self.docker.up_log, [(NEW_ID, 0), (OLD_ID, 0)], 'up 失敗就馬上換回，不等檢查')

    def test_第6節_啟動檢查時按CtrlC_自動換回(self):
        self.docker.interrupt = self.press_once(lambda argv: argv[3] == 'logs' and self.docker.container['image'] == NEW_ID)
        self.deploy_and_expect_revert()
        self.assertIn('被 Ctrl+C 中斷了', self.output)
        self.assertEqual(self.clock.sleeps, [10], '按了 Ctrl+C 就馬上換回，不再等新版（10 秒是換回之後的觀察）')

    def test_第9節_寫紀錄檔失敗_自動換回(self):
        real_atomic_write = gr.atomic_write

        def failing(path, data):
            if path == self.settings.state_file:
                raise OSError(28, 'No space left on device')
            real_atomic_write(path, data)

        with mock.patch.object(gr, 'atomic_write', failing):
            self.deploy_and_expect_revert(unexpected_error_ok=True)

    def test_第6節_啟動時按CtrlC_自動換回(self):
        ups = []

        def first_up(argv):
            if 'up' not in argv:
                return False
            ups.append(argv)
            return len(ups) == 1  # 只在新版的 up 執行中按一次

        self.docker.interrupt = first_up
        code = self.run_main('deploy', self.make_release())
        self.assert_reverted(code, self.state_before)
        self.assertIn('被 Ctrl+C 中斷了', self.output)
        self.assertEqual(len(self.compose_calls('up')), 2)  # 新版的 up（被中斷）、換回的 up
        self.assertEqual(self.docker.up_log, [(OLD_ID, 0)])

    def test_第6節_compose剛換上去時按CtrlC_也會自動換回(self):
        real_replace = os.replace
        pressed = []

        def replace_then_press(source, target):
            real_replace(source, target)
            if target == self.settings.compose_file and not pressed:
                pressed.append(True)
                self.interrupts.press()  # 剛換好 compose 的那一刻按 Ctrl+C

        with mock.patch.object(gr.os, 'replace', replace_then_press):
            code = self.run_main('deploy', self.make_release())
        self.assert_reverted(code, self.state_before)
        self.assertEqual(self.docker.up_log, [(OLD_ID, 0)], '新版不能被啟動')

    def test_第6節_最後一次公開檢查時按CtrlC_還沒寫紀錄檔所以自動換回(self):
        real_status = self.docker.http_status

        def status_then_press(url, timeout):
            if self.docker.container['image'] == NEW_ID:
                self.interrupts.press()
            return real_status(url, timeout)

        self.docker.http_status = status_then_press
        self.deploy_and_expect_revert()

    def test_第6節_公開檢查通過之後_寫紀錄檔之前按CtrlC_自動換回(self):
        def press_on_new_ok(line):
            if line == '  HTTP 200' and self.docker.container['image'] == NEW_ID and not self.interrupts.flag:
                self.interrupts.press()

        self.on_output = press_on_new_ok
        self.deploy_and_expect_revert()
        self.assertIn('被 Ctrl+C 中斷了', self.output)

    def test_第6節_紀錄檔寫好之後才按CtrlC_仍算成功(self):
        real_atomic_write = gr.atomic_write

        def write_then_press(path, data):
            real_atomic_write(path, data)
            if path == self.settings.state_file:
                self.interrupts.press()

        with mock.patch.object(gr, 'atomic_write', write_then_press):
            code = self.run_main('deploy', self.make_release())
        self.assert_result(code, 0, f'結果：成功，現在是 {NEW_SHORT}（上一版 {OLD_SHORT}）')
        self.assertEqual(self.state()['current']['image_id'], NEW_ID)
        self.assertRegex(self.history_lines()[-1], rf'deploy ok {OLD_SHORT} -> {NEW_SHORT}$')
        self.assertEqual(self.compose_now(), compose_text(NEW_ID))

    def test_第9節_自動換回也失敗_結束代碼2(self):
        self.docker.behavior(NEW_ID).status = 'restarting'
        self.docker.behavior(OLD_ID).public_status = None
        code = self.run_main('deploy', self.make_release())
        self.assert_broken(code, self.state_before)
        self.assertRegex(self.history_lines()[-1], rf'deploy broken {OLD_SHORT} -> {NEW_SHORT}$')

    def test_第9節_自動換回途中按CtrlC_算換回失敗_結束代碼2(self):
        self.docker.behavior(NEW_ID).status = 'exited'
        self.docker.interrupt = self.press_once(lambda argv: argv[3] == 'logs' and self.docker.container['image'] == OLD_ID)
        code = self.run_main('deploy', self.make_release())
        self.assert_broken(code, self.state_before)
        self.assertIn('自動換回被 Ctrl+C 中斷了', self.output)


# ───────── 第 7 節：rollback ─────────


class RollbackTest(ReleaseTestCase):
    def setUp(self):
        super().setUp()
        # 已經換到 NEW，上一版是 OLD
        self.write_compose(compose_text(NEW_ID))
        self.docker.add_image(NEW_ID, NEW_COMMIT, f'game-room:{NEW_SHORT}')
        self.docker.run_container(NEW_ID, '2026-12-10T11:30:00.5Z')
        self.new_record = self.record(NEW_ID, NEW_COMMIT, f'game-room-{NEW_SHORT}-release.json', '2026-12-10T11:30:00Z')
        self.old_record = self.record(OLD_ID, OLD_COMMIT, f'game-room-{OLD_SHORT}-release.json', '2026-12-01T00:00:00Z')

    def test_第7節_沒有上一版就停下來_結束代碼1(self):
        state = self.given_state(current=self.new_record, previous=None)
        code = self.run_main('rollback')
        self.assertIn('沒有上一版可以退', self.output)
        self.assert_result(code, 1, '結果：失敗，沒有變更（沒有上一版可以退）')
        self.assertEqual(self.state(), state)
        self.assertEqual(self.backups(), [])

    def test_第7節_上一版的image不在伺服器上就停下來(self):
        del self.docker.images[OLD_ID]
        state = self.given_state(current=self.new_record, previous=self.old_record)
        code = self.run_main('rollback')
        self.assertIn('上一版的 image 不在伺服器上，可以用它的 release.json 重新 deploy', self.output)
        self.assert_result(code, 1, '結果：失敗，沒有變更（上一版的 image 不在伺服器上）')
        self.assertEqual(self.state(), state)
        self.assertEqual(self.compose_now(), compose_text(NEW_ID))
        self.assertEqual(self.prompts, [])

    def test_第7節_上一版的ID已經出現在compose裡就停下來(self):
        self.given_state(current=self.new_record, previous=self.record(CLOUDFLARED_ID, THIRD_COMMIT))
        code = self.run_main('rollback')
        self.assert_result(code, 1, '結果：失敗，沒有變更（上一版的 image ID 已經出現在 compose 檔裡）')
        self.assertEqual(self.compose_now(), compose_text(NEW_ID))

    def test_第7節_成功後current和previous對調_退回來那一版的since改成現在(self):
        self.given_state(current=self.new_record, previous=self.old_record)
        code = self.run_main('rollback')
        self.assertEqual(self.prompts, ['確定要退回上一版嗎？輸入 yes 繼續：'])
        self.assertEqual(self.output[-2], '要退回上一版：/srv/gameroom/bin/gameroom-release rollback')
        self.assert_result(code, 0, f'結果：成功，現在是 {OLD_SHORT}（上一版 {NEW_SHORT}）')
        self.assertEqual(self.compose_now(), compose_text(OLD_ID))
        state = self.state()
        self.assertEqual(state['current'], {**self.old_record, 'since': self.clock.text()})
        self.assertEqual(state['previous'], self.new_record)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(len(self.history_lines()), 1)
        self.assertRegex(self.history_lines()[0], rf'^\S+ rollback ok {NEW_SHORT} -> {OLD_SHORT}$')

    def test_第7節_連續退兩次回到原本的版本(self):
        self.given_state(current=self.new_record, previous=self.old_record)
        self.answers = ['yes', 'yes']
        self.assertEqual(self.run_main('rollback'), 0, '\n'.join(self.output))
        self.assertEqual(self.run_main('rollback'), 0, '\n'.join(self.output))
        self.assertEqual(self.compose_now(), compose_text(NEW_ID))
        state = self.state()
        self.assertEqual(state['current']['image_id'], NEW_ID)
        self.assertEqual(state['previous']['image_id'], OLD_ID)
        self.assertEqual(state['current']['release'], self.new_record['release'])
        self.assertEqual(len(self.backups()), 2)
        self.assertEqual(
            [line.split(' ', 1)[1] for line in self.history_lines()],
            [f'rollback ok {NEW_SHORT} -> {OLD_SHORT}', f'rollback ok {OLD_SHORT} -> {NEW_SHORT}'],
        )

    def test_第7節_失敗時自動換回(self):
        state = self.given_state(current=self.new_record, previous=self.old_record)
        self.docker.behavior(OLD_ID).public_status = 503
        code = self.run_main('rollback')
        self.assert_reverted(code, state, action='rollback', original=NEW_ID, attempted=OLD_ID)

    def test_第7節_輸入不是yes就取消(self):
        state = self.given_state(current=self.new_record, previous=self.old_record)
        self.answers = ['n']
        code = self.run_main('rollback')
        self.assert_result(code, 0, '結果：沒有變更（已取消）')
        self.assertEqual(self.state(), state)
        self.assertEqual(self.backups(), [])


# ───────── 第 10 節：status ─────────


class StatusTest(ReleaseTestCase):
    def snapshot(self):
        files = {}
        for folder, _, names in os.walk(self.root):
            for name in names:
                path = os.path.join(folder, name)
                with open(path, 'rb') as file:
                    files[path] = (file.read(), os.stat(path).st_mtime_ns)
        return files

    def test_第10節_status不改任何檔案_紀錄檔不存在時也不建立(self):
        self.make_release()
        before = self.snapshot()
        code = self.run_main('status')
        self.assertEqual(self.snapshot(), before)
        self.assertIsNone(self.state())
        self.assertIn('  還沒有紀錄檔（第一次 deploy 時會建立）', self.output)
        self.assert_result(code, 0, '結果：正常')
        self.assertEqual(self.locks, [])
        self.assertEqual(self.signals_prepared, 1)  # 被 kill 時也要印結果行
        self.assertEqual(self.compose_calls('config') + self.compose_calls('up'), [])

    def test_第10節_status印出紀錄檔容器compose和公開檢查(self):
        self.given_state(
            current=self.record(OLD_ID, OLD_COMMIT, since='2026-12-01T00:00:00Z'),
            previous=self.record(THIRD_ID, THIRD_COMMIT, since='2026-11-01T00:00:00Z'),
        )
        before = self.snapshot()
        code = self.run_main('status')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(
            self.output,
            [
                '紀錄檔：',
                f'  現在：{OLD_SHORT}（{OLD_ID[:19]}），從 2026-12-01T00:00:00Z 開始',
                f'  上一版：{THIRD_COMMIT[:12]}（{THIRD_ID[:19]}），從 2026-11-01T00:00:00Z 開始',
                '容器 gameroom-prod-game-room-1：',
                f'  image：{OLD_ID[:19]}（跟紀錄檔的「現在」一樣）',
                '  狀態：running',
                '  RestartCount：0',
                f'  StartedAt：{INITIAL_STARTED_AT}',
                'compose 檔：現在的 ID 出現 1 次（應該是 1）',
                '公開檢查：HTTP 200',
                '結果：正常',
            ],
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.docker.http_calls, [(self.settings.public_check_url, 10)])

    def test_第10節_status有地方不對時全部列出_結束代碼1(self):
        self.given_state(current=self.record(THIRD_ID, THIRD_COMMIT))
        self.docker.behavior(OLD_ID).status = 'restarting'
        self.docker.behavior(OLD_ID).restart_at = 0
        self.docker.behavior(OLD_ID).public_status = None
        self.write_compose(compose_text(OLD_ID, cloudflared_id=OLD_ID))
        code = self.run_main('status')
        self.assertIn(f'  image：{OLD_ID[:19]}（跟紀錄檔的「現在」不一樣）', self.output)
        self.assertIn('compose 檔：現在的 ID 出現 2 次（應該是 1）', self.output)
        self.assertIn('公開檢查：連不上', self.output)
        self.assert_result(
            code,
            1,
            '結果：有地方不對（容器的 image 跟紀錄檔不一樣、容器沒有在跑、RestartCount 不是 0、'
            'compose 檔裡現在的 ID 不是剛好 1 次、公開檢查）',
        )

    def test_第10節_status容器不存在也照樣印完(self):
        self.docker.container = None
        code = self.run_main('status')
        self.assertIn('  不存在（Error: No such container: gameroom-prod-game-room-1）', self.output)
        self.assertIn('公開檢查：HTTP 502', self.output)
        self.assert_result(code, 1, '結果：有地方不對（容器不存在、公開檢查）')


# ───────── 真正執行時用的部分（不連網、不碰真的 docker） ─────────


class FakeResponse:
    status = 200

    def read(self, *args):
        raise AssertionError('公開檢查不能讀回應內容')

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    def __init__(self, result):
        self.result = result
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class RealRuntimeTest(unittest.TestCase):
    def check_http(self, result):
        opener = FakeOpener(result)
        with mock.patch.object(gr.urllib.request, 'build_opener', return_value=opener) as build:
            status = gr._real_http_status('https://gameroom.example.invalid/api/activity/config', 10)
        build.assert_called_once_with(gr._NoRedirect)
        request, timeout = opener.requests[0]
        self.assertEqual(request.get_method(), 'GET')
        self.assertEqual(request.get_header('User-agent'), 'gameroom-release/1')
        self.assertEqual(timeout, 10)
        return status

    def test_第8節_公開檢查回200(self):
        self.assertEqual(self.check_http(FakeResponse()), 200)

    def test_第8節_公開檢查不是200時只拿狀態碼_不讀內容(self):
        class NoReadBody(io.BytesIO):
            def read(self, *args):
                raise AssertionError('公開檢查不能讀回應內容')

            readline = read

        error = urllib.error.HTTPError('https://x.invalid/', 503, 'Service Unavailable', {}, NoReadBody(b'body'))
        self.assertEqual(self.check_http(error), 503)

    def test_第8節_公開檢查連不上回None(self):
        self.assertIsNone(self.check_http(urllib.error.URLError('connection refused')))
        self.assertIsNone(self.check_http(TimeoutError('timed out')))

    def test_第8節_公開檢查不跟著轉址(self):
        handler = gr._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, 'Found', {}, 'https://login.invalid/'))

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'SIGHUP 只有 Unix 有')
    def test_SSH斷線不中斷_被kill當成CtrlC(self):
        original_hup = signal.getsignal(signal.SIGHUP)
        original_term = signal.getsignal(signal.SIGTERM)
        try:
            gr._real_prepare_signals()
            self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            with self.assertRaises(KeyboardInterrupt):
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        finally:
            signal.signal(signal.SIGHUP, original_hup)
            signal.signal(signal.SIGTERM, original_term)

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'signal.raise_signal 送 SIGTERM 只在 Unix 測')
    def test_換版期間CtrlC和kill只記下來_不會在半路跳出去(self):
        flag = gr.InterruptFlag()
        original_int = signal.getsignal(signal.SIGINT)
        original_term = signal.getsignal(signal.SIGTERM)
        flag.arm()
        try:
            signal.raise_signal(signal.SIGINT)  # 不會丟 KeyboardInterrupt
            self.assertTrue(flag.is_set())
            flag.clear()
            signal.raise_signal(signal.SIGTERM)
            self.assertTrue(flag.is_set())
        finally:
            flag.disarm()
        self.assertIs(signal.getsignal(signal.SIGINT), original_int)
        self.assertIs(signal.getsignal(signal.SIGTERM), original_term)

    def test_換版期間按CtrlC時等待會馬上醒來(self):
        runtime = gr.real_runtime()
        runtime.interrupts._set = True
        started = datetime.datetime.now()
        runtime.sleep(5)
        self.assertLess((datetime.datetime.now() - started).total_seconds(), 1)

    def test_真正的Runtime用參數清單執行子程序_不經過shell(self):
        runtime = gr.real_runtime()
        result = runtime.run(
            [sys.executable, '-u', '-c', 'import sys; print(sys.argv[1]); print("err", file=sys.stderr)', '$HOME; echo hi'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.decode().split(), ['$HOME;', 'echo', 'hi', 'err'])

    def test_真正的等待會等滿秒數(self):
        runtime = gr.real_runtime()
        started = time.monotonic()
        runtime.sleep(0.3)
        self.assertGreaterEqual(time.monotonic() - started, 0.29)

    def test_換版期間等待中按CtrlC會馬上醒來(self):
        runtime = gr.real_runtime()
        timer = threading.Timer(0.2, runtime.interrupts.__setattr__, ('_set', True))
        timer.start()
        started = time.monotonic()
        runtime.sleep(5)
        timer.join()
        self.assertLess(time.monotonic() - started, 2)

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), '訊號只在 Unix 測')
    def test_換版期間被kill時會把CtrlC轉給正在跑的docker(self):
        runtime = gr.real_runtime()
        original_int = signal.getsignal(signal.SIGINT)
        original_term = signal.getsignal(signal.SIGTERM)
        runtime.interrupts.arm()
        timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM))
        try:
            timer.start()
            started = time.monotonic()
            result = runtime.run(
                [sys.executable, '-c', 'import time; time.sleep(8)'],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            elapsed = time.monotonic() - started
        finally:
            timer.join()
            runtime.interrupts.disarm()
        self.assertTrue(runtime.interrupts.is_set())
        self.assertNotEqual(result.returncode, 0)
        self.assertLess(elapsed, 5, '卡住的子程序要跟著停下來')
        self.assertIs(signal.getsignal(signal.SIGINT), original_int)
        self.assertIs(signal.getsignal(signal.SIGTERM), original_term)


if __name__ == '__main__':
    unittest.main()
