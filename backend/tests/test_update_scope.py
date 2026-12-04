"""同事用源码启动器更新时，只有 program_file() 认可的文件会被下载和覆盖。

更新是由同事电脑上「旧版本」的更新器执行的，所以新增的运行文件必须同时被
当前的 program_file() 和 0.2.0 发布时的 program_file() 接受。0.3 曾把字典放在
名为 data 的目录里，被旧更新器整个丢掉，导致网页校验失败、所有人停在旧版。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from tools.source_update import program_file

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
import package_source  # noqa: E402  (tools/ 里的脚本按同目录导入)

# 只用于截图的开发工具，不是运行所需，允许不随更新下发。
NOT_SHIPPED = {'tools/ui-snapshot.mjs', 'tools/ui-snapshot-backfill.mjs', 'tools/ui-snapshot-polish.mjs'}

# 0.2.0（587d008）tools/source_update.py 里的规则原样冻结：同事机器上跑的就是它。
_ROOT_FILES_020 = {'package.json', 'package-lock.json', 'README.md', '.gitignore', '.gitattributes', '启动.bat',
                   'build/backend.spec', 'frontend/index.html'}


def program_file_020(name: str) -> bool:
    if name in _ROOT_FILES_020:
        return True
    parts = PurePosixPath(name).parts
    if len(parts) < 2 or any(p in {'.git', '__pycache__', 'node_modules', 'data', 'runtime', 'release'} for p in parts):
        return False
    extension = PurePosixPath(name).suffix.lower()
    return (parts[0] == 'backend' and extension in {'.py', '.txt', '.json'}
            or parts[0] == 'tools' and extension in {'.py', '.ps1', '.cjs', '.js', '.json'}
            or parts[0] == 'desktop' and extension in {'.js', '.json'}
            or name in {'frontend/tsconfig.json', 'frontend/vite.config.ts'}
            or name.startswith('frontend/src/') and extension in {'.ts', '.tsx', '.css', '.js', '.json', '.svg', '.png'}
            or name.startswith('frontend/dist/') and extension in {'.js', '.css', '.json', '.html', '.svg', '.ttf', '.png', '.ico', '.map'}
            or name in {'distribution/web.zip', 'distribution/web.json'})


def _tracked_runtime_files() -> list[str]:
    try:
        result = subprocess.run(['git', 'ls-files', '-z', '--', 'backend', 'frontend/src', 'desktop', 'tools'], cwd=ROOT,
                                capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip('不是 Git 工作区，无法列出已跟踪文件')
    names = [name for name in result.stdout.decode('utf-8').split('\0') if name]
    if not names:
        pytest.skip('不是 Git 工作区，无法列出已跟踪文件')
    return [name for name in names if name not in NOT_SHIPPED]


@pytest.mark.parametrize('rule', [program_file, program_file_020], ids=['current', '0.2.0'])
def test_every_runtime_file_reaches_colleagues_through_the_updater(rule) -> None:
    dropped = [name for name in _tracked_runtime_files() if not rule(name)]
    assert dropped == [], f'这些文件不会随源码更新下发（目录别叫 data/runtime/release，扩展名要在白名单里）：{dropped}'


def test_overlay_package_ships_every_runtime_file_and_no_user_folders() -> None:
    shipped = {path.relative_to(ROOT).as_posix() for path in package_source.source_files(ROOT)}
    missing = [name for name in _tracked_runtime_files() if name not in shipped]
    assert missing == [], f'源码覆盖包漏掉了：{missing}'
    forbidden = {'data', 'release', 'runtime', 'logs', 'node_modules'}
    leaked = [name for name in shipped
              if forbidden & set(PurePosixPath(name).parts) or name.startswith('build/') and name != 'build/backend.spec']
    assert leaked == [], f'源码覆盖包不能带用户数据或构建目录：{leaked}'
