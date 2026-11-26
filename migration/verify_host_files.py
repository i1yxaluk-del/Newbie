#!/usr/bin/env python3
"""Проверки восстановленных host-файлов в отдельном сетевом пространстве Linux.

Запуск только после проверки SHA-256: sudo unshare --net python3 verify_host_files.py ROOT.
Порталы используют зависимости, уже установленные на проверочном хосте, и копии SQLite.
"""
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen


def main(root):
    if os.stat('/proc/self/ns/net').st_ino == os.stat('/proc/1/ns/net').st_ino:
        raise SystemExit('Требуется отдельное сетевое пространство: unshare --net')
    subprocess.run(['ip', 'link', 'set', 'lo', 'up'], check=True)
    links = json.loads(subprocess.check_output(['ip', '-j', 'link', 'show']))
    if {link['ifname'] for link in links} != {'lo'}:
        raise SystemExit('Проверочная сеть должна содержать только loopback')
    checks = {}
    for portal, port in [('matrix-invite', 8896), ('xmpp-invite', 8895)]:
        restored = root / 'opt' / portal
        executable = Path('/opt') / portal / 'venv/bin/python'
        with tempfile.TemporaryDirectory(prefix='msp-dr-portal-') as scratch:
            data = Path(scratch) / 'data'
            shutil.copytree(restored / 'data', data)
            env = {'PATH': '/usr/bin:/bin', 'DB_DIR': str(data), 'PROSODY_INVITE_API': '',
                   'SYNAPSE_URL': 'http://127.0.0.1:8008', 'PYTHONDONTWRITEBYTECODE': '1'}
            with subprocess.Popen([str(executable), '-m', 'uvicorn', 'app:app', '--host',
                                   '127.0.0.1', '--port', str(port)], cwd=restored, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
                try:
                    checks[portal] = False
                    for _ in range(20):
                        if proc.poll() is not None:
                            break
                        try:
                            with urlopen(f'http://127.0.0.1:{port}/', timeout=1) as response:
                                checks[portal] = response.status == 200 and bool(response.read(4096))
                            break
                        except OSError:
                            time.sleep(0.5)
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
    with tempfile.TemporaryDirectory(prefix='msp-dr-caddy-') as scratch:
        scratch = Path(scratch)
        original = subprocess.run(['caddy', 'adapt', '--adapter', 'caddyfile', '--config',
                                   str(root / 'etc/caddy/Caddyfile')], capture_output=True, cwd=scratch)
        checks['archived_caddyfile_adapt'] = original.returncode == 0
        # Временный Caddyfile обслуживает только восстановленную статику. Боевые routes не активируются.
        config = scratch / 'Caddyfile'
        config.write_text(f'http://127.0.0.1:8188 {{\nroot * "{root / "var/www/landing"}"\nfile_server\n}}\n')
        with subprocess.Popen(['caddy', 'run', '--config', str(config), '--adapter', 'caddyfile'],
                              env={'PATH': '/usr/bin:/bin', 'HOME': str(scratch)},
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                checks['caddy_landing'] = False
                for _ in range(20):
                    if proc.poll() is not None:
                        break
                    try:
                        with urlopen('http://127.0.0.1:8188/', timeout=1) as response:
                            checks['caddy_landing'] = response.read() == (root / 'var/www/landing/index.html').read_bytes()
                        break
                    except OSError:
                        time.sleep(0.5)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    with tempfile.TemporaryDirectory(prefix='msp-dr-turn-') as scratch:
        scratch = Path(scratch)
        config = scratch / 'turnserver.conf'
        src = root / 'etc/turnserver.conf'
        lines = []
        for line in src.read_text().splitlines():
            name, sep, value = line.partition('=')
            name = name.strip()
            if name in {'cert', 'pkey'} and sep:
                path = (root / value.strip().lstrip('/')).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    raise RuntimeError('TURN certificate or key is missing from the restored files')
                lines.append(f'{name}={path}')
            elif name not in {'external-ip', 'listening-ip', 'relay-ip', 'listening-port',
                              'tls-listening-port', 'userdb', 'log-file', 'pidfile'}:
                lines.append(line)
        database = scratch / 'turndb'
        shutil.copy2(root / 'var/lib/turn/turndb', database)
        lines.extend(['listening-ip=127.0.0.1', 'relay-ip=127.0.0.1', 'listening-port=13478',
                      'tls-listening-port=15349', f'userdb={database}', 'log-file=stdout',
                      f'pidfile={scratch / "turn.pid"}'])
        config.write_text('\n'.join(lines) + '\n')
        with subprocess.Popen(['turnserver', '-c', str(config)], cwd=scratch,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                checks['coturn_tls_listener'] = False
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
                for _ in range(20):
                    if proc.poll() is not None:
                        break
                    try:
                        with socket.create_connection(('127.0.0.1', 15349), timeout=1) as sock:
                            with context.wrap_socket(sock) as tls:
                                checks['coturn_tls_listener'] = bool(tls.getpeercert(binary_form=True))
                        break
                    except OSError:
                        time.sleep(0.5)
                checks['coturn_stun'] = False
                if checks['coturn_tls_listener']:
                    try:
                        stun = subprocess.run(['turnutils_stunclient', '-p', '13478', '127.0.0.1'],
                                              capture_output=True, timeout=6)
                        checks['coturn_stun'] = stun.returncode == 0 and b'127.0.0.1' in stun.stdout
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    print(json.dumps(checks, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('Укажите каталог root после распаковки host-files.tar.gz')
    raise SystemExit(main(Path(sys.argv[1]).resolve()))
