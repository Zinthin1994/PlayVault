"""Keeps the Python venv with the Epic and Amazon clients (legendary, nile) working.

A SteamOS update can bring a newer Python (3.13 -> 3.14). The venv then starts with the new
Python, but its packages sit in lib/python3.13, so neither client can start any more. This
adds the packages for the new version to the same venv; logins and games live in data/ and are
not touched. On Windows every Python version has its own folder, so a venv never changes version.
"""
import os
import re
import shutil
import subprocess
import sys

from . import amazon, paths
from .util import log, tail

VENV = os.path.join(paths.ROOT, 'venv')
LEGENDARY_URL = 'https://github.com/derrod/legendary/archive/refs/heads/master.zip'


def _lib():
    return os.path.join(VENV, 'lib', 'python%d.%d' % sys.version_info[:2])


def needed():
    """True if we run in PlayVault's venv but the clients aren't installed for this Python."""
    if paths.IS_WINDOWS or os.path.realpath(sys.prefix) != os.path.realpath(VENV):
        return False
    return not os.path.isdir(os.path.join(_lib(), 'site-packages', 'legendary'))


def _run(cmd):
    env = {k: v for k, v in os.environ.items() if k not in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV')}
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning('%s failed: %r', ' '.join(cmd[:4]), e)
        return False
    if p.returncode != 0:
        log.warning('%s failed: %s', ' '.join(cmd[:4]), tail(p.stderr or p.stdout, 400))
    return p.returncode == 0


def _pip(*args):
    return _run([paths.VENV_PYTHON, '-m', 'pip', 'install', '--quiet', '--disable-pip-version-check',
                 '--retries', '1', '--upgrade', *args])


def repair():
    """Reinstall the clients if needed. Returns True if they are in place. Safe to call from the
    backend and a game launch at the same time."""
    if not needed():
        return True
    import fcntl
    with open(os.path.join(paths.DATA, 'toolenv.lock'), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not needed():  # the other process did it while we waited
            return True
        log.info('Python is now %d.%d: reinstalling the Epic and Amazon clients', *sys.version_info[:2])
        base = getattr(sys, '_base_executable', None)
        if not base or os.path.realpath(os.path.dirname(base)) == os.path.realpath(os.path.join(VENV, 'bin')):
            base = '/usr/bin/python3'
        if not _run([base, '-m', 'venv', VENV]):  # keeps what's there, adds pip for this version
            return False
        # legendary goes last: needed() looks for it, so an interrupted repair starts over
        _pip(amazon.NILE_URL)
        if not (_pip(LEGENDARY_URL) or _pip('legendary-gl')) or needed():
            return False
        _remove_old()
        log.info('Epic and Amazon clients reinstalled')
        return True


def _remove_old():
    cur = os.path.basename(_lib())
    for d in ('lib', 'bin'):
        for name in os.listdir(os.path.join(VENV, d)):
            if name == cur or not re.match(r'^python3\.\d+$', name):
                continue
            path = os.path.join(VENV, d, name)
            if os.path.islink(path):
                os.remove(path)
            else:
                shutil.rmtree(path, ignore_errors=True)
