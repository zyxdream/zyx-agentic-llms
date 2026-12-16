"""Launch/stop Workspace's dedicated, persistent ChatGPT Chrome profile.

The profile lives in an ignored project-local directory. Sign in manually in
the opened Chrome window once; cookies stay in that local profile and are never
read or exported by the application.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import time
from urllib.parse import urlparse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / 'instance/dev'
STATE = RUNTIME / 'chatgpt-chrome.json'
LOG = RUNTIME / 'chatgpt-chrome.log'
DEFAULT_CDP_URL = 'http://127.0.0.1:9333'
DEFAULT_PROFILE = ROOT / 'instance/chatgpt_chrome_profile'


def _dotenv():
    try:
        from dotenv import dotenv_values
        path = ROOT / '.env'
        return dotenv_values(path) if path.exists() else {}
    except Exception:
        return {}


def _env(name, default=None):
    value = os.environ.get(name)
    if value is not None:
        return value
    value = _dotenv().get(name)
    return default if value is None else value


def cdp_url():
    value = (_env('CHATGPT_BROWSER_CDP_URL', DEFAULT_CDP_URL) or DEFAULT_CDP_URL).strip()
    parsed = urlparse(value)
    if parsed.scheme != 'http' or parsed.hostname not in {'127.0.0.1', 'localhost'} or not parsed.port:
        raise RuntimeError('CHATGPT_BROWSER_CDP_URL must be a loopback HTTP URL with an explicit port.')
    return value.rstrip('/')


def debug_port():
    return urlparse(cdp_url()).port


def profile_dir():
    value = (_env('CHATGPT_CHROME_PROFILE_DIR', str(DEFAULT_PROFILE)) or str(DEFAULT_PROFILE)).strip()
    path = Path(value).expanduser()
    return (path if path.is_absolute() else ROOT / path).resolve()


def chrome_path():
    explicit = (_env('CHATGPT_CHROME_PATH', '') or '').strip()
    candidates = [explicit] if explicit else [
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        str(Path.home() / 'Applications/Google Chrome.app/Contents/MacOS/Google Chrome'),
        shutil.which('google-chrome'),
        shutil.which('google-chrome-stable'),
        shutil.which('chromium'),
        shutil.which('chromium-browser'),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RuntimeError('Google Chrome was not found. Install Chrome or set CHATGPT_CHROME_PATH.')


def stamp(pid):
    result = subprocess.run(['ps', '-p', str(pid), '-o', 'lstart='], text=True, capture_output=True)
    return result.stdout.strip() if result.returncode == 0 else None


def alive(record):
    return bool(record and record.get('pid') and stamp(record['pid']) == record.get('started'))


def read_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(value):
    RUNTIME.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(value, indent=2) + '\n')


def open_port(port):
    with socket.socket() as client:
        client.settimeout(0.2)
        return client.connect_ex(('127.0.0.1', port)) == 0


def cdp_reachable(port=None):
    port = port or debug_port()
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/json/version', timeout=1) as response:
            return response.status < 500 and bool(json.loads(response.read().decode('utf-8')))
    except Exception:
        return False


def launch():
    RUNTIME.mkdir(parents=True, exist_ok=True)
    state = read_state()
    if alive(state):
        raise RuntimeError('The dedicated ChatGPT Chrome is already running. Use status; stop before relaunching.')
    port = debug_port()
    if open_port(port):
        raise RuntimeError(f'Port {port} belongs to another process. It has been left untouched.')
    profile = profile_dir()
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(profile, 0o700)
    command = [chrome_path(), f'--user-data-dir={profile}', f'--remote-debugging-port={port}',
               '--remote-debugging-address=127.0.0.1', '--remote-allow-origins=*',
               '--no-first-run', '--no-default-browser-check', 'https://chatgpt.com/']
    with LOG.open('a') as output:
        process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
    record = {'pid': process.pid, 'started': stamp(process.pid), 'command': command,
              'profile': str(profile), 'port': port}
    if not record['started']:
        raise RuntimeError('Dedicated ChatGPT Chrome could not start')
    save_state(record)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if open_port(port):
            return record
        if not alive(record):
            raise RuntimeError(f'Dedicated ChatGPT Chrome exited. See {LOG}')
        time.sleep(0.2)
    raise RuntimeError(f'Dedicated ChatGPT Chrome did not open its debugging port. See {LOG}')


def stop():
    state = read_state()
    if alive(state):
        try:
            os.killpg(state['pid'], signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and alive(state):
            time.sleep(0.1)
        if alive(state):
            try:
                os.killpg(state['pid'], signal.SIGKILL)
            except ProcessLookupError:
                pass
        print('Stopped the dedicated ChatGPT Chrome process.')
    else:
        print('Dedicated ChatGPT Chrome was not running.')
    if STATE.exists():
        save_state({})


def status():
    state = read_state()
    port = debug_port()
    running = alive(state)
    print('Dedicated ChatGPT Chrome:', 'running' if running else 'stopped')
    print('Profile:', profile_dir())
    print('CDP URL:', cdp_url())
    print('CDP reachable:', 'yes' if cdp_reachable(port) else 'no')
    if running:
        print('PID:', state.get('pid'))
    print('Sign in to ChatGPT in the dedicated Chrome window once; the ignored profile keeps the session.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['launch', 'status', 'stop'])
    args = parser.parse_args()
    try:
        if args.action == 'launch':
            record = launch()
            print('Launched dedicated ChatGPT Chrome. PID:', record['pid'])
            print('Profile:', record['profile'])
            print('Sign in to ChatGPT in that window once, then keep it open while running comparisons.')
        elif args.action == 'stop':
            stop()
        else:
            status()
    except Exception as exc:
        raise SystemExit(str(exc))


if __name__ == '__main__':
    main()
