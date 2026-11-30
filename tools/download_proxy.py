"""Use the desktop proxy settings for Studio source and dependency downloads."""
from __future__ import annotations

import argparse
import os
import subprocess
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

PYPI_INDEX = 'https://pypi.org/simple/'
NPM_REGISTRY = 'https://registry.npmjs.org/'
CRAN = 'https://cloud.r-project.org/'
LOCAL_BYPASS = 'localhost,127.0.0.1,::1'

# Windows PowerShell runs on .NET Framework, whose system proxy implementation
# reads the current Windows user's manual proxy, bypass list and PAC rules.
_SYSTEM_PROXY_SCRIPT = """
$ErrorActionPreference = 'Stop'
$destination = [Uri]$env:GCAM_STUDIO_PROXY_DESTINATION
$proxy = [System.Net.WebRequest]::GetSystemWebProxy().GetProxy($destination)
if ($proxy -and $proxy -ne $destination) { $proxy.AbsoluteUri }
"""


def system_proxy(url: str) -> str:
    destination = urlsplit(url)
    if not destination.hostname or destination.hostname in {'localhost', '127.0.0.1', '::1'}:
        return ''
    if os.name == 'nt':
        powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        try:
            result = subprocess.run(
                [str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', _SYSTEM_PROXY_SCRIPT],
                env={**os.environ, 'GCAM_STUDIO_PROXY_DESTINATION': url}, capture_output=True,
                text=True, encoding='utf-8', errors='replace', timeout=8,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
        # Keep manual Windows proxy support if automatic settings cannot be read.
        if urllib.request.proxy_bypass_registry(destination.netloc):
            return ''
        return urllib.request.getproxies_registry().get(destination.scheme, '')
    if urllib.request.proxy_bypass(destination.netloc):
        return ''
    proxies = urllib.request.getproxies()
    return proxies.get(destination.scheme, proxies.get('all', ''))


def download(command: list[str], *, cwd: Path, target_url: str, env: dict[str, str] | None = None,
             proxy_override: str | None = None) -> None:
    original = dict(env if env is not None else os.environ)
    proxy = system_proxy(target_url) if proxy_override is None else proxy_override

    def run(selected_proxy: str) -> int:
        child_env = original.copy()
        proxy_keys = {'http_proxy', 'https_proxy', 'all_proxy', 'pip_proxy',
                      'npm_config_proxy', 'npm_config_https_proxy', 'npm_config_http_proxy', 'npm_config_noproxy'}
        for key in set(child_env) | {name.upper() for name in proxy_keys} | proxy_keys:
            if key.lower() in proxy_keys:
                child_env[key] = selected_proxy
        bypass = LOCAL_BYPASS if selected_proxy else '*'
        child_env['NO_PROXY'] = child_env['no_proxy'] = child_env['npm_config_noproxy'] = bypass
        args = list(command)
        if '-m' in args and args[args.index('-m') + 1] == 'pip':
            index = args.index('-m') + 2
            args[index:index] = ['--proxy', selected_proxy]
        elif Path(args[0]).name.lower() in ('npm', 'npm.cmd'):
            args += [f'--proxy={selected_proxy}', f'--https-proxy={selected_proxy}', f'--noproxy={bypass}']
        elif Path(args[0]).stem.lower() == 'git':
            # Override both generic and URL-specific Git configuration. A
            # github.com-specific proxy otherwise wins over a generic override.
            args[1:1] = ['-c', f'http.proxy={selected_proxy}', '-c', f'http.{target_url}.proxy={selected_proxy}']
        return subprocess.run(args, cwd=cwd, env=child_env).returncode

    if proxy:
        for attempt in range(1, 4):
            print(f'[网络] 代理下载尝试 {attempt}/3', flush=True)
            if run(proxy) == 0:
                return
        print('[网络] 本次操作通过代理连续失败三次，改为直连。', flush=True)
    if run('') != 0:
        raise RuntimeError('依赖下载失败，请检查网络后重新运行启动.bat。')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proxy', default=None)
    parser.add_argument('target_url')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    download(args.command, cwd=Path.cwd(), target_url=args.target_url, proxy_override=args.proxy)
