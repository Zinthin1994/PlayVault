"""Launches one game and waits for it to exit.

Used by both the PlayVault UI and the Steam library shortcuts it creates:
    playvault-launch <app_name> [extra game args]

Epic: cloud-save download -> fresh Epic auth via legendary -> umu-run game.exe
      -> wait -> playtime -> cloud-save upload.
Amazon: nile's dry run gives the exe + Amazon Games SDK environment, then the same as GOG
      (umu/Proton on SteamOS, native on Windows). No cloud saves (Amazon has none).
GOG:  cloud-save download (gogdl) -> umu-run <primary playTask> (or the native
      Linux start.sh) -> wait -> playtime -> cloud-save upload. No login needed,
      GOG games are DRM-free.
Windows: the same steps, but the game exe runs natively (no umu/Proton, no prefix) and
      cloud saves use the real user folders.
"""
import json
import os
import shlex
import signal
import subprocess
import sys
import time

from . import amazon, gog, host, legendary, paths, proton, store, toolenv, umu
from .util import read_json, write_json

_child = None


def _status_path(app_name):
    return os.path.join(paths.LOGS, f'{app_name}.status.json')


def _redact(cmd):
    out = []
    for a in cmd:
        if a.upper().startswith(('-AUTH_PASSWORD=', '-EPICOVT=')):
            a = a.split('=', 1)[0] + '=<hidden>'
        out.append(a)
    return out


def _on_signal(signum, frame):
    if _child and _child.poll() is None:
        host.terminate(_child.pid)


def _set_running(data):
    if data is None:
        cur = read_json(paths.RUNNING, None)
        if cur and cur.get('pid') == os.getpid():
            try:
                os.remove(paths.RUNNING)
            except OSError:
                pass
    else:
        write_json(paths.RUNNING, data)


def _split(args):
    """Split a user's launch-arguments string (Windows paths keep their backslashes)."""
    if not paths.IS_WINDOWS:
        return shlex.split(args)
    return [t[1:-1] if len(t) > 1 and t[0] == t[-1] == '"' else t for t in shlex.split(args, posix=False)]


def _clean_env(env):
    # bin/playvault switches Steam's keyboard hook off for the UI in Game Mode; games get it back
    for k in ('GTK_IM_MODULE', 'QT_IM_MODULE', 'XMODIFIERS'):
        orig = env.pop(f'PLAYVAULT_ORIG_{k}', None)
        if orig == '__unset__':
            env.pop(k, None)
        elif orig is not None:
            env[k] = orig
    for k in list(env):
        if k.startswith(('ELECTRON_', 'CHROME_')) or k in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV',
                                                           'LEGENDARY_CONFIG_PATH'):
            env.pop(k, None)
    return env


def _wine_root(prefix):
    # umu/Proton keep the real wine prefix in <prefix>/pfx (umu links it back to <prefix>)
    for cand in (prefix, os.path.join(prefix, 'pfx')):
        if os.path.isdir(os.path.join(cand, 'drive_c')):
            return cand
    return None


def _proton_env(app_name, g, s, gameid, store_name, prefix):
    env = _clean_env(os.environ.copy())
    env.update({
        'WINEPREFIX': prefix,
        'GAMEID': gameid,
        'STORE': store_name,
        'PROTONPATH': proton.resolve(g['proton'] or s['default_proton']),
    })
    if g.get('proton_log'):
        env.update({'PROTON_LOG': '1', 'PROTON_LOG_DIR': paths.LOGS, 'UMU_LOG': '1'})
    return env


def _user_env(env, g):
    for k, v in (g.get('env') or {}).items():
        if k:
            env[str(k)] = str(v)
    return env


def _play(app_name, cmd, cwd, env, log):
    """Run the game, wait for it, record playtime. Returns (rc, seconds)."""
    global _child
    start = time.time()
    _set_running({'app_name': app_name, 'pid': os.getpid(), 'started': start, 'stage': 'running'})
    cwd = cwd if cwd and os.path.isdir(cwd) else None
    _child = subprocess.Popen(cmd, cwd=cwd, env=env,
                              stdout=log.file, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              **host.spawn_kwargs())
    _set_running({'app_name': app_name, 'pid': os.getpid(), 'child': _child.pid, 'started': start,
                  'stage': 'running'})
    rc = _child.wait()
    duration = time.time() - start
    log(f'Game exited with code {rc} after {int(duration)}s')
    if duration > 15:
        store.add_playtime(app_name, duration)
    return rc, duration


def _wine_path(p):
    """A Linux path as Wine sees it (the Z: drive maps /)."""
    return 'Z:' + str(p).replace('/', '\\')


def launch_amazon(app_name, extra, log):
    s = store.get_settings()
    g = store.get_game(app_name)
    inst = amazon.installed().get(app_name)
    if not inst:
        log(f'{app_name} is not installed.')
        return 1, 'Game is not installed'
    try:
        exe, task_args, cwd, game_env = amazon.launch_info(amazon.pid(app_name))
    except RuntimeError as e:
        log(str(e))
        return 1, str(e)
    cmd_tail = list(task_args) + (_split(g['args']) if g['args'] else []) + list(extra)

    if paths.IS_WINDOWS:
        env = _user_env(_clean_env(os.environ.copy()), g)
        env.update(game_env)
        cmd = [exe] + cmd_tail
        log(f'Native Windows build: {shlex.join(cmd)}')
        rc, duration = _play(app_name, cmd, cwd, env, log)
    else:
        runner = umu.umu_run()
        if not runner:
            return 1, 'umu-launcher is missing - re-run the installer'
        prefix = os.path.join(paths.PREFIXES, app_name)
        os.makedirs(prefix, exist_ok=True)
        ratings = read_json(paths.RATINGS, {}) or {}
        steam_appid = g.get('steam_appid') or (ratings.get(app_name) or {}).get('steam_appid')
        gameid = g.get('umu_gameid') or umu.game_id(amazon.pid(app_name), steam_appid, store='amazon')
        env = _user_env(_proton_env(app_name, g, s, gameid, 'amazon', prefix), g)
        # the Amazon Games SDK lives on the Linux side; the game sees it through Wine's Z: drive
        env.update({k: (_wine_path(v) if k in ('FUEL_DIR', 'AMAZON_GAMES_SDK_PATH') else v)
                    for k, v in game_env.items()})
        cmd = [runner, exe] + cmd_tail
        log(f'Proton: {env["PROTONPATH"]}   GAMEID: {gameid}   Prefix: {prefix}')
        log('Command: ' + shlex.join(cmd))
        if not _wine_root(prefix):
            log('First launch: umu will set up the Proton prefix (and download Proton/runtime if needed).')
        rc, duration = _play(app_name, cmd, cwd, env, log)
    if duration < 15 and rc != 0:
        return rc, f'Game exited after {int(duration)}s with code {rc} - see the launch log'
    return 0, None


def launch(app_name, extra, log):
    if not gog.is_gog(app_name) and toolenv.needed():
        log('The system Python was updated - reinstalling the store clients first...')
        log('Done.' if toolenv.repair() else 'That failed - see the messages below.')
    if amazon.is_amazon(app_name):
        return launch_amazon(app_name, extra, log)
    if gog.is_gog(app_name):
        return launch_gog(app_name, extra, log)
    return launch_epic(app_name, extra, log)


def launch_gog(app_name, extra, log):
    s = store.get_settings()
    g = store.get_game(app_name)
    inst = gog.installed().get(app_name)
    if not inst:
        log(f'{app_name} is not installed.')
        return 1, 'Game is not installed'
    try:
        exe, task_args, cwd = gog.play_task(inst)
    except RuntimeError as e:
        return 1, str(e)
    cmd_tail = list(task_args) + (_split(g['args']) if g['args'] else []) + list(extra)

    if inst.get('platform') == 'linux' or paths.IS_WINDOWS:
        env = _user_env(_clean_env(os.environ.copy()), g)
        cmd = [exe] + cmd_tail
        cloud = g['cloud_saves'] if g['cloud_saves'] is not None else s['cloud_saves']
        native_saves = paths.IS_WINDOWS and cloud
        if native_saves:
            try:
                gog.sync_saves(inst, None, 'download', log)
            except Exception as e:
                log(f'GOG cloud save download failed: {e!r}')
        log(f'Native {"Windows" if paths.IS_WINDOWS else "Linux"} build: {shlex.join(cmd)}')
        rc, duration = _play(app_name, cmd, cwd, env, log)
        if native_saves:
            try:
                gog.sync_saves(inst, None, 'upload', log)
            except Exception as e:
                log(f'GOG cloud save upload failed: {e!r}')
    else:
        runner = umu.umu_run()
        if not runner:
            return 1, 'umu-launcher is missing - re-run the installer'
        prefix = os.path.join(paths.PREFIXES, app_name)
        os.makedirs(prefix, exist_ok=True)
        cloud = g['cloud_saves'] if g['cloud_saves'] is not None else s['cloud_saves']
        root = _wine_root(prefix)
        if cloud and root:
            try:
                gog.sync_saves(inst, root, 'download', log)
            except Exception as e:
                log(f'GOG cloud save download failed: {e!r}')
        ratings = read_json(paths.RATINGS, {}) or {}
        steam_appid = g.get('steam_appid') or (ratings.get(app_name) or {}).get('steam_appid')
        gameid = g.get('umu_gameid') or umu.game_id(inst['id'], steam_appid, store='gog')
        env = _user_env(_proton_env(app_name, g, s, gameid, 'gog', prefix), g)
        cmd = [runner, exe] + cmd_tail
        log(f'Proton: {env["PROTONPATH"]}   GAMEID: {gameid}   Prefix: {prefix}')
        log('Command: ' + shlex.join(cmd))
        if not root:
            log('First launch: umu will set up the Proton prefix (and download Proton/runtime if needed).')
        rc, duration = _play(app_name, cmd, cwd, env, log)
        root = _wine_root(prefix)
        if cloud and root:
            try:
                gog.sync_saves(inst, root, 'upload', log)
            except Exception as e:
                log(f'GOG cloud save upload failed: {e!r}')
    if duration < 15 and rc != 0:
        return rc, f'Game exited after {int(duration)}s with code {rc} - see the launch log'
    return 0, None


def launch_epic(app_name, extra, log):
    s = store.get_settings()
    g = store.get_game(app_name)
    inst = legendary.installed().get(app_name)
    if not inst:
        log(f'{app_name} is not installed.')
        return 1, 'Game is not installed'

    meta = legendary.metadata(app_name) or {}
    attrs = (meta.get('metadata') or {}).get('customAttributes') or {}
    cloud_supported = 'CloudSaveFolder' in attrs
    native = paths.IS_WINDOWS  # no Proton prefix: saves are in the real user folders
    prefix = os.path.join(paths.PREFIXES, app_name)
    if not native:
        os.makedirs(prefix, exist_ok=True)

    def wine_root():
        return None if native else _wine_root(prefix)

    def point_legendary_at_prefix():
        root = wine_root()
        if root:
            legendary.set_app_config(app_name, {'wine_prefix': root})

    point_legendary_at_prefix()
    cloud = g['cloud_saves'] if g['cloud_saves'] is not None else s['cloud_saves']
    offline = bool(g['offline'])
    prefix_ready = native or wine_root() is not None
    if cloud and cloud_supported and not offline and prefix_ready:
        log('Syncing cloud saves (download)...')
        # --accept-path: with -y legendary otherwise skips games whose save path isn't stored yet
        rc, out, err = legendary.run(['sync-saves', app_name, '--skip-upload', '--accept-path'], timeout=180)
        log((err or out).strip()[-1500:] or f'sync-saves exit {rc}')

    args = ['launch', app_name, '--json', '--no-wine']
    if offline:
        args.append('--offline')
    if s.get('skip_update_check'):
        args.append('--skip-version-check')
    log('Requesting launch parameters from Epic...')
    rc, out, err = legendary.run(args, timeout=120)
    if (rc != 0 or not out.strip().startswith('{')) and not offline and inst.get('can_run_offline'):
        log('Online launch failed, retrying in offline mode:\n' + err.strip()[-800:])
        rc, out, err = legendary.run(args + ['--offline'], timeout=60)
    if rc != 0 or not out.strip().startswith('{'):
        log(err.strip()[-2000:])
        reason = 'Could not get launch parameters from Epic'
        if 'out of date' in err:
            reason = 'An update is required - update the game in PlayVault (or allow outdated launches in Settings)'
        elif 'Login failed' in err:
            reason = 'Epic login expired - sign in again in PlayVault'
        return 1, reason
    p = json.loads(out)

    runner = None if native else umu.umu_run()
    if not native and not runner:
        return 1, 'umu-launcher is missing - re-run the installer'

    exe = os.path.normpath(os.path.join(p['game_directory'], p['game_executable']))
    cmd = [exe] if native else [runner, exe]
    cmd += p.get('game_parameters') or []
    cmd += p.get('user_parameters') or []
    cmd += p.get('egl_parameters') or []
    if g['args']:
        cmd += _split(g['args'])
    cmd += extra

    if native:
        env = _clean_env(os.environ.copy())
        env.update(p.get('environment') or {})
        _user_env(env, g)
        log('Command: ' + shlex.join(_redact(cmd)))
    else:
        ratings = read_json(paths.RATINGS, {}) or {}
        steam_appid = g.get('steam_appid') or (ratings.get(app_name) or {}).get('steam_appid')
        gameid = g.get('umu_gameid') or umu.game_id(app_name, steam_appid)

        env = _proton_env(app_name, g, s, gameid, 'egs', prefix)
        env.update(p.get('environment') or {})
        _user_env(env, g)

        log(f'Proton: {env["PROTONPATH"]}   GAMEID: {gameid}   Prefix: {prefix}')
        log('Command: ' + shlex.join(_redact(cmd)))
    if not prefix_ready:
        log('First launch: umu will set up the Proton prefix (and download Proton/runtime if needed).')

    cwd = next((d for d in (p.get('working_directory'), p.get('game_directory')) if d and os.path.isdir(d)), None)
    rc, duration = _play(app_name, cmd, cwd, env, log)

    point_legendary_at_prefix()  # prefix exists now even if this was the first launch
    if cloud and cloud_supported and not offline and (native or wine_root()):
        log('Syncing cloud saves (upload)...')
        r2, o2, e2 = legendary.run(['sync-saves', app_name, '--skip-download', '--accept-path'], timeout=180)
        log((e2 or o2).strip()[-1500:] or f'sync-saves exit {r2}')

    if duration < 15 and rc != 0:
        return rc, f'Game exited after {int(duration)}s with code {rc} - see the launch log'
    return 0, None


class _Log:
    def __init__(self, path):
        self.file = open(path, 'w', buffering=1, encoding='utf-8', errors='replace')

    def __call__(self, msg):
        self.file.write(time.strftime('[%H:%M:%S] ') + str(msg) + '\n')
        self.file.flush()


def main(argv):
    if not argv:
        print('usage: playvault-launch <app_name> [game args...]')
        return 2
    app_name, extra = argv[0], argv[1:]
    paths.ensure()
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    log = _Log(os.path.join(paths.LOGS, f'{app_name}.log'))
    log(f'PlayVault launching {app_name}')
    _set_running({'app_name': app_name, 'pid': os.getpid(), 'started': time.time(), 'stage': 'starting'})
    rc, err = 1, 'Unknown error'
    try:
        rc, err = launch(app_name, extra, log)
    except Exception as e:
        import traceback
        log(traceback.format_exc())
        rc, err = 1, f'Launcher crashed: {e!r}'
    finally:
        _set_running(None)
        write_json(_status_path(app_name), {'time': time.time(), 'ok': err is None, 'error': err})
    if err:
        log('ERROR: ' + err)
    return rc


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
