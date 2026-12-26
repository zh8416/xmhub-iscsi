"""Root-side iSCSI target engine for the xmhub-iscsi extension.

Derived from the Xiaomi NAS iscsi_agent.py (GPL-3.0-or-later) and adapted to
the Xiaomi NAS Plugin Hub extension contract:

* Config / effective state lives in ``XMHUB_STATE_DIR`` (persistent eMMC).
* Lock and one-shot command mailbox live in ``/run/xmhub-iscsi`` (tmpfs).
* Native tgt binaries are bundled under ``backend/bin`` (linux-arm64).
* Firmware plugin registration is handled by the Hub; no native-entry healing.
* Single-owner model: ``REMOTE_USER`` supplied by the Hub gateway.
"""
from __future__ import annotations

import fcntl
import json
import os
import pwd
import re
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent / 'bin'
LOADER = BIN_DIR / 'ld-musl-aarch64.so.1'
TGTD = BIN_DIR / 'tgtd'
TGTADM = BIN_DIR / 'tgtadm'
START_SH = BIN_DIR / 'tgtd-start.sh'
STOP_SH = BIN_DIR / 'tgtd-stop.sh'

STATE_DIR = Path(os.environ.get('XMHUB_STATE_DIR') or '/data/backup/plugins/iscsi/state')
RUNTIME_DIR = Path('/run/xmhub-iscsi')
CONFIG_FILE = STATE_DIR / 'config.json'
STATE_FILE = STATE_DIR / 'state.json'
EFFECTIVE = STATE_DIR / 'effective.json'
COMMAND_FILE = RUNTIME_DIR / 'command.json'
LOCK_FILE = RUNTIME_DIR / 'engine.lock'

SERVICE = 'iscsi-target.service'
SERVICE_UNIT = Path('/etc/systemd/system/' + SERVICE)
BOOT_DIR = Path('/etc/systemd/system/minas.boot_check.service.d')
BOOT_CONF = BOOT_DIR / '90-iscsi-target.conf'

PORT = 3260
IO_THREADS = 4
TID_MIN, TID_MAX = 1, 64
LUN_MIN, LUN_MAX = 1, 255   # tgtd reserves LUN 0 for the controller
SIZE_MIN_GB, SIZE_MAX_GB = 1, 16384
USER_RE = re.compile(r'^u[0-9]+$')
IQN_RE = re.compile(r'^iqn\.[0-9]{4}-[0-9]{2}\.[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?:[A-Za-z0-9:.-]+$')
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$')
POOL_RE = re.compile(r'^pool[0-9]+$')
DIR_RE = re.compile(r'^[^/\x00][^\x00]{0,254}$')
DEFAULT_LUN_DIR = 'data/ISCSI'
CHAP_USER_RE = re.compile(r'^[A-Za-z0-9]{1,32}$')
CHAP_SECRET_RE = re.compile(r'^[A-Za-z0-9]{12,16}$')

DEFAULTS = {
    'revision': 0,
    'global': {'enabled': True, 'ioThreads': IO_THREADS},
    'targets': [],
}

ENGINE_LOCK = threading.RLock()


def log(message):
    try:
        subprocess.run(['logger', '-t', 'xmhub-iscsi', message], timeout=5, check=False)
    except Exception:
        pass


def run(args, timeout=40):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        return proc.returncode, (proc.stdout or '').strip(), (proc.stderr or '').strip()
    except Exception as exc:
        return 1, '', str(exc)


def ensure_dirs():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)


def atomic(path, text, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(text.encode('utf-8'))
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), 0, 0)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def owner_uid_gid(owner):
    """Resolve the NAS owner's real uid/gid from /etc/passwd."""
    if not isinstance(owner, str) or not USER_RE.fullmatch(owner):
        return None
    try:
        pw = pwd.getpwnam(owner)
    except KeyError:
        return None
    return pw.pw_uid, pw.pw_gid


def _service_unit_text():
    return (
        '[Unit]\n'
        'Description=iSCSI Target (user-space tgtd) for Xiaomi NAS Plugin Hub\n'
        'After=network-online.target\n'
        'Wants=network-online.target\n'
        '\n'
        '[Service]\n'
        'Type=simple\n'
        'User=root\n'
        'ExecStart=/bin/sh %s\n'
        'ExecStop=/bin/sh %s\n'
        'KillMode=none\n'
        'Restart=always\n'
        'RestartSec=3\n'
        'TimeoutStopSec=8\n'
        'LimitNOFILE=65536\n'
        '\n'
        '[Install]\n'
        'WantedBy=multi-user.target\n'
    ) % (START_SH, STOP_SH)


def ensure_service_unit():
    """Install the tgtd systemd unit idempotently (needs root)."""
    if not (TGTD.is_file() and TGTADM.is_file() and LOADER.is_file()
            and START_SH.is_file() and STOP_SH.is_file()):
        return 'tgt 运行文件缺失'
    try:
        text = _service_unit_text()
        if not SERVICE_UNIT.is_file() or SERVICE_UNIT.read_text(encoding='utf-8') != text:
            atomic(SERVICE_UNIT, text, 0o644)
        BOOT_DIR.mkdir(parents=True, exist_ok=True)
        boot_text = ('[Unit]\n'
                     'ExecStartPost=-/bin/sh -c '
                     "'/usr/bin/systemctl enable %s >/dev/null 2>&1; "
                     "/usr/bin/systemctl start %s >/dev/null 2>&1'\n") % (SERVICE, SERVICE)
        if not BOOT_CONF.is_file() or BOOT_CONF.read_text(encoding='utf-8') != boot_text:
            atomic(BOOT_CONF, boot_text, 0o644)
        run(['systemctl', 'daemon-reload'], timeout=20)
        return ''
    except Exception as exc:
        return 'systemd 单元配置失败：' + str(exc)[:160]


def load_desired():
    """Read the desired config written by the authenticated WSGI backend."""
    try:
        if CONFIG_FILE.is_symlink() or not CONFIG_FILE.is_file():
            return dict(DEFAULTS), None
        st = CONFIG_FILE.stat()
        if st.st_uid != 0 or st.st_gid != 0:
            log('desired config ownership mismatch')
            return dict(DEFAULTS), None
        data = json.loads(CONFIG_FILE.read_text(encoding='utf-8'))
        if isinstance(data, dict) and isinstance(data.get('revision'), int):
            return data, str(CONFIG_FILE)
    except (OSError, ValueError) as exc:
        log('invalid desired config: ' + str(exc))
    return dict(DEFAULTS), None


def load_command():
    try:
        if COMMAND_FILE.is_symlink() or not COMMAND_FILE.is_file():
            return None
        data = json.loads(COMMAND_FILE.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def process_command(command, owner, nexus, config):
    """Validate and apply one-shot session disconnect command."""
    if not command:
        return None
    rid = command.get('requestId')
    if not isinstance(rid, str) or not rid or len(rid) > 64:
        rid = '—'
    try:
        COMMAND_FILE.unlink()
    except OSError:
        pass
    if command.get('action') != 'disconnect_session':
        return {'requestId': rid, 'ok': False, 'message': '未知请求'}
    tid, sid = command.get('tid'), command.get('sid')
    live = {(n.get('tid'), n.get('sid')) for n in nexus if n.get('sid') is not None}
    valid = (not isinstance(tid, bool) and isinstance(tid, int) and TID_MIN <= tid <= TID_MAX
             and not isinstance(sid, bool) and isinstance(sid, int) and 1 <= sid <= 65535)
    owned_tids = {t['tid'] for t in config.get('targets', [])
                  if isinstance(t, dict) and isinstance(t.get('tid'), int)}
    if valid and tid not in owned_tids:
        valid = False
    if valid and (tid, sid) not in live:
        valid = False
    if not valid:
        return {'requestId': rid, 'ok': False, 'message': '会话不存在或已断开'}
    code, _, err = tgtadm('--op', 'delete', '--mode', 'session',
                          '--tid', tid, '--sid', sid, timeout=20)
    if code == 0:
        log('disconnected sid=%d tid=%d for %s' % (sid, tid, owner))
        return {'requestId': rid, 'ok': True,
                'message': '已断开 TID %d 的会话 %d' % (tid, sid)}
    return {'requestId': rid, 'ok': False,
            'message': '断开失败：' + (err or 'tgtadm 报错')[:160]}


def _backing_path(pool, name, owner, directory=None):
    """Resolve a LUN image path strictly inside the owner's pool tree."""
    if not isinstance(pool, str) or not POOL_RE.fullmatch(pool):
        return None
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        return None
    creds = owner_uid_gid(owner)
    if creds is None:
        return None
    if directory is None or directory == '':
        directory = DEFAULT_LUN_DIR
    if not isinstance(directory, str) or not DIR_RE.fullmatch(directory):
        return None
    root = Path('/nas') / pool / owner
    if not root.is_dir():
        return None
    directory = directory.strip('/')
    if any(part in ('', '.', '..', 'bak') for part in directory.split('/')):
        return None
    parent = root / directory
    try:
        resolved_root = root.resolve(strict=True)
        resolved = parent.resolve(strict=True)
    except OSError:
        return None
    if resolved != resolved_root and resolved_root not in resolved.parents:
        return None
    try:
        st = resolved.stat()
        if st.st_uid != creds[0] and st.st_gid != creds[1]:
            return None
    except OSError:
        return None
    return resolved / (name + '.img')


def validate(desired, owner):
    """Strictly validate desired state. Returns (config, problems)."""
    problems = []
    config = {
        'revision': desired.get('revision', 0) if isinstance(desired.get('revision'), int) else 0,
        'global': {'enabled': True, 'ioThreads': IO_THREADS},
        'targets': [],
    }
    glob = desired.get('global', {})
    if not isinstance(glob, dict):
        problems.append('global 字段无效')
    else:
        enabled = glob.get('enabled', True)
        if not isinstance(enabled, bool):
            problems.append('总开关必须为布尔值')
        else:
            config['global']['enabled'] = enabled
        threads = glob.get('ioThreads', IO_THREADS)
        if isinstance(threads, bool) or not isinstance(threads, int) or not (1 <= threads <= 16):
            problems.append('IO 线程数须为 1-16 的整数')
        else:
            config['global']['ioThreads'] = threads

    targets = desired.get('targets', [])
    if not isinstance(targets, list) or len(targets) > TID_MAX:
        problems.append('targets 字段无效或数量超限')
        return None, problems
    seen_tid, seen_iqn = set(), set()
    for idx, item in enumerate(targets):
        if not isinstance(item, dict):
            problems.append('target #%d 无效' % (idx + 1))
            continue
        tid = item.get('tid')
        if isinstance(tid, bool) or not isinstance(tid, int) or not (TID_MIN <= tid <= TID_MAX):
            problems.append('target #%d 的 TID 无效' % (idx + 1))
            continue
        if tid in seen_tid:
            problems.append('TID %d 重复' % tid)
            continue
        seen_tid.add(tid)
        name = item.get('name', '')
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            problems.append('TID %d 名称无效' % tid)
            continue
        iqn = item.get('iqn', '')
        if not isinstance(iqn, str) or not IQN_RE.fullmatch(iqn):
            problems.append('TID %d 的 IQN 无效' % tid)
            continue
        if iqn in seen_iqn:
            problems.append('IQN 重复')
            continue
        seen_iqn.add(iqn)
        enabled = item.get('enabled', True)
        if not isinstance(enabled, bool):
            problems.append('TID %d 启用状态无效' % tid)
            continue
        chap_enabled = item.get('chapEnabled', False)
        chap_user = item.get('chapUser', '')
        chap_secret = item.get('chapSecret', '')
        if not isinstance(chap_enabled, bool):
            problems.append('TID %d 的 CHAP 开关无效' % tid)
            continue
        if chap_enabled:
            if not isinstance(chap_user, str) or not CHAP_USER_RE.fullmatch(chap_user):
                problems.append('TID %d 的 CHAP 用户名无效（1-32 位字母数字）' % tid)
                continue
            if not isinstance(chap_secret, str) or not CHAP_SECRET_RE.fullmatch(chap_secret):
                problems.append('TID %d 的 CHAP 密码无效（12-16 位字母数字）' % tid)
                continue
        acl_mode = item.get('aclMode', 'all')
        if acl_mode not in ('all', 'custom'):
            problems.append('TID %d 的 ACL 模式无效' % tid)
            continue
        acl = item.get('acl', [])
        if not isinstance(acl, list):
            problems.append('TID %d 的 ACL 列表无效' % tid)
            continue
        clean_acl = []
        for initiator in acl:
            if not isinstance(initiator, str) or not IQN_RE.fullmatch(initiator):
                problems.append('TID %d 的 initiator IQN 无效' % tid)
                break
            clean_acl.append(initiator)
        else:
            luns = item.get('luns', [])
            if not isinstance(luns, list) or len(luns) > 16:
                problems.append('TID %d 的 LUN 列表无效或超限' % tid)
                continue
            seen_lun = set()
            clean_luns = []
            lun_ok = True
            for lun_item in luns:
                if not isinstance(lun_item, dict):
                    problems.append('TID %d 的 LUN 项无效' % tid)
                    lun_ok = False
                    break
                lun = lun_item.get('lun')
                if isinstance(lun, bool) or not isinstance(lun, int) or not (LUN_MIN <= lun <= LUN_MAX):
                    problems.append('TID %d 的 LUN 编号无效' % tid)
                    lun_ok = False
                    break
                if lun in seen_lun:
                    problems.append('TID %d 的 LUN 编号重复' % tid)
                    lun_ok = False
                    break
                seen_lun.add(lun)
                size = lun_item.get('sizeGB')
                if isinstance(size, bool) or not isinstance(size, int) or not (SIZE_MIN_GB <= size <= SIZE_MAX_GB):
                    problems.append('LUN %d 容量无效（1-16384 GB）' % lun)
                    lun_ok = False
                    break
                pool = lun_item.get('pool', 'pool0')
                lname = lun_item.get('name', '')
                directory = lun_item.get('dir', DEFAULT_LUN_DIR)
                real = _backing_path(pool, lname, owner, directory)
                if not real:
                    problems.append('LUN %d 的磁盘目录无效或不属于该用户（目录须预先创建）' % lun)
                    lun_ok = False
                    break
                clean_luns.append({'lun': lun, 'sizeGB': size, 'pool': pool, 'name': lname,
                                   'dir': directory, 'path': str(real), '_real': str(real)})
            if not lun_ok:
                continue
            config['targets'].append({
                'tid': tid, 'name': name, 'iqn': iqn, 'enabled': enabled,
                'chapEnabled': chap_enabled,
                'chapUser': chap_user if chap_enabled else '',
                'chapSecret': chap_secret if chap_enabled else '',
                'aclMode': acl_mode, 'acl': clean_acl if acl_mode == 'custom' else [],
                'luns': clean_luns,
            })
    return config, problems


def tgtadm(*args, timeout=30):
    return run([str(LOADER), str(TGTADM), '--lld', 'iscsi'] + [str(a) for a in args], timeout=timeout)


def show_targets():
    """Parse tgtadm output into targets + I_T nexus details."""
    code, out, _ = tgtadm('--op', 'show', '--mode', 'target')
    result = {}
    nexus = []
    if code:
        return result, nexus
    current = None
    last_lun = None
    section = ''
    pending_initiator = None
    for line in out.splitlines():
        match = re.match(r'^Target (\d+): (\S+)', line)
        if match:
            current = {'tid': int(match.group(1)), 'iqn': match.group(2),
                       'luns': set(), 'acl': set(), 'accounts': set(),
                       'sessions': 0, 'sids': set()}
            result[current['tid']] = current
            last_lun = None
            section = ''
            continue
        if current is None:
            continue
        if line.strip().startswith('I_T nexus information:'):
            section = 'nexus'; continue
        if line.strip().startswith('LUN information:'):
            section = 'lun'; continue
        if line.strip().startswith('Account information:'):
            section = 'account'; continue
        if line.strip().startswith('ACL information:'):
            section = 'acl'; continue
        if 'I_T nexus:' in line:
            sid_match = re.search(r'I_T nexus:\s*(\d+)\b', line)
            sid = int(sid_match.group(1)) if sid_match else 0
            current['sids'].add(sid)
            current['sessions'] += 1
            pending_initiator = {'tid': current['tid'], 'sid': sid,
                                 'target': current['iqn'], 'initiator': '', 'ip': ''}
            nexus.append(pending_initiator)
            continue
        im = re.match(r'^\s+Initiator:\s+(\S+)', line)
        if im and pending_initiator is not None:
            pending_initiator['initiator'] = im.group(1)
            continue
        ipm = re.match(r'^\s+IP Address:\s+(\S+)', line)
        if ipm and pending_initiator is not None:
            pending_initiator['ip'] = ipm.group(1)
            continue
        lm = re.match(r'^\s+LUN: (\d+)', line)
        if lm:
            last_lun = int(lm.group(1))
            continue
        pm = re.match(r'^\s+Backing store path: (\S+)', line)
        if pm:
            if last_lun not in (None, 0) and pm.group(1) != 'None':
                current['luns'].add(last_lun)
            continue
        stripped = line.strip()
        if section == 'acl' and (stripped.startswith('iqn.') or stripped == 'ALL'):
            current['acl'].add(stripped)
    return result, nexus


def ensure_service(enabled):
    """Keep the tgtd systemd service in the desired state."""
    if not (TGTD.is_file() and LOADER.is_file() and TGTADM.is_file() and SERVICE_UNIT.is_file()):
        return False, 'tgt 运行文件缺失'
    active = run(['systemctl', 'is-active', SERVICE], timeout=15)[0] == 0
    if not enabled:
        if active:
            run(['systemctl', 'stop', SERVICE], timeout=25)
        if run(['systemctl', 'is-active', SERVICE], timeout=15)[0] == 0:
            return False, '服务仍在运行'
        return True, ''
    if not active:
        code, _, err = run(['systemctl', 'start', SERVICE], timeout=40)
        if code:
            return False, '服务启动失败：' + err[:160]
    if run(['systemctl', 'is-active', SERVICE], timeout=15)[0] != 0:
        return False, '服务未处于运行状态'
    return True, ''


def ensure_backing(path, size_gb):
    if not path:
        return False, 'LUN 路径无效'
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, '无法创建 LUN 目录：' + str(exc)[:120]
    if not target.exists():
        code, _, err = run(['truncate', '-s', '%dG' % size_gb, str(target)], timeout=30)
        if code:
            return False, '创建 LUN 文件失败：' + err[:120]
    return True, ''


def account_setup(name, secret, present):
    if present:
        tgtadm('--op', 'new', '--mode', 'account', '--user', name, '--password', secret)
    else:
        tgtadm('--op', 'delete', '--mode', 'account', '--user', name)


def sync_targets(config, previous):
    errors = []
    current, _ = show_targets()
    desired_by_tid = {t['tid']: t for t in config['targets']}
    for tid in list(current):
        if tid not in desired_by_tid:
            tgtadm('--op', 'delete', '--mode', 'target', '--tid', tid)
    prev_targets = {}
    if isinstance(previous, dict):
        prev_targets = {t.get('tid'): t for t in previous.get('effective', {}).get('targets', [])
                        if isinstance(t, dict)}
    for t in config['targets']:
        tid = t['tid']
        exists = tid in current
        prev = prev_targets.get(tid, {})
        if not exists:
            tgtadm('--op', 'new', '--mode', 'target', '--tid', tid, '-T', t['iqn'])
        chap_key = (t['chapEnabled'], t['chapUser'], t['chapSecret'])
        prev_chap = (bool(prev.get('chapEnabled')), prev.get('chapUser', ''), prev.get('chapSecret', ''))
        if t['chapEnabled']:
            if not prev_chap[0] or prev_chap[1:] != chap_key[1:]:
                account_setup(t['chapUser'], t['chapSecret'], False)
                account_setup(t['chapUser'], t['chapSecret'], True)
                tgtadm('--op', 'bind', '--mode', 'account', '--tid', tid, '--user', t['chapUser'])
        elif prev_chap[0] and prev_chap[1]:
            tgtadm('--op', 'unbind', '--mode', 'account', '--tid', tid, '--user', prev_chap[1])
            account_setup(prev_chap[1], prev_chap[2], False)
        cur_luns = current.get(tid, {}).get('luns', set())
        desired_luns = {l['lun'] for l in t['luns']}
        for lun in sorted(cur_luns - desired_luns):
            tgtadm('--op', 'delete', '--mode', 'logicalunit', '--tid', tid, '--lun', lun)
        for l in t['luns']:
            if l['lun'] not in cur_luns:
                ok, err = ensure_backing(l.get('_real'), l['sizeGB'])
                if not ok:
                    errors.append('TID %d LUN %d：%s' % (tid, l['lun'], err))
                    continue
                tgtadm('--op', 'new', '--mode', 'logicalunit', '--tid', tid, '--lun', l['lun'],
                       '-b', l.get('_real', ''))
        mode_changed = prev.get('aclMode') != t['aclMode']
        if mode_changed or not exists:
            if prev.get('aclMode') == 'all':
                tgtadm('--op', 'unbind', '--mode', 'target', '--tid', tid, '-I', 'ALL')
            for initiator in prev.get('acl', []):
                tgtadm('--op', 'unbind', '--mode', 'target', '--tid', tid, '-I', initiator)
            if t['aclMode'] == 'all':
                tgtadm('--op', 'bind', '--mode', 'target', '--tid', tid, '-I', 'ALL')
            else:
                for initiator in t['acl']:
                    tgtadm('--op', 'bind', '--mode', 'target', '--tid', tid, '-I', initiator)
        if not t['enabled'] and exists:
            tgtadm('--op', 'delete', '--mode', 'target', '--tid', tid)
    return errors


def service_state():
    code, out, _ = run(['systemctl', 'is-active', SERVICE], timeout=15)
    return code == 0 and out == 'active'


def listening_ports():
    result = []
    for proc_file, label in (('/proc/net/tcp', '0.0.0.0'), ('/proc/net/tcp6', '[::]')):
        try:
            for line in Path(proc_file).read_text(encoding='utf-8').splitlines()[1:]:
                parts = line.split()
                if len(parts) < 4:
                    continue
                port = int(parts[1].split(':')[1], 16)
                if port == PORT and parts[3] == '0A':
                    result.append('%s:%d' % (label, PORT))
                    break
        except (OSError, ValueError, IndexError):
            pass
    return result


def apply(owner):
    """Reconcile desired config with the running tgtd; return public state."""
    ensure_dirs()
    with ENGINE_LOCK:
        errors = []
        desired, source = load_desired()
        config, problems = validate(desired, owner)
        if config is None or problems:
            errors = problems or ['期望配置校验失败']
            try:
                config = json.loads(EFFECTIVE.read_text(encoding='utf-8')) if EFFECTIVE.is_file() else dict(DEFAULTS)
            except (OSError, ValueError):
                config = dict(DEFAULTS)
            log('invalid desired config, keeping last effective: ' + '; '.join(errors))
        previous = {}
        if STATE_FILE.is_file():
            try:
                previous = json.loads(STATE_FILE.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                previous = {}
        prev_effective = {}
        if EFFECTIVE.is_file():
            try:
                prev_effective = json.loads(EFFECTIVE.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                prev_effective = {}

        prev_glob = prev_effective.get('global', {})
        threads_changed = prev_glob.get('ioThreads') != config['global']['ioThreads']
        # Publish the desired IO thread count before any service (re)start so
        # tgtd-start.sh always launches with the effective value.
        atomic(RUNTIME_DIR / 'io_threads', str(config['global']['ioThreads']) + '\n', 0o644)
        if config['global']['enabled'] and threads_changed and service_state():
            run(['systemctl', 'restart', SERVICE], timeout=40)
        unit_error = ensure_service_unit()
        if unit_error:
            errors.append(unit_error)
        ok, err = ensure_service(config['global']['enabled'])
        if not ok:
            errors.append(err)
        if config['global']['enabled']:
            for message in sync_targets(config, {'effective': prev_effective}):
                errors.append(message)

        current, nexus = show_targets()
        command_result = None
        try:
            command_result = process_command(load_command(), owner, nexus, config)
        except Exception as exc:
            log('command processing failed: ' + str(exc))

        effective_text = json.dumps(config, ensure_ascii=False, indent=1) + '\n'
        if not EFFECTIVE.is_file() or EFFECTIVE.read_text(encoding='utf-8') != effective_text:
            atomic(EFFECTIVE, effective_text, 0o600)

        applied_at = (datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                      if not previous or previous.get('appliedRevision') != config['revision']
                      else previous.get('appliedAt', '—'))
        targets_view = []
        current, nexus = show_targets()
        for t in config['targets']:
            live = current.get(t['tid'], {})
            targets_view.append({
                'tid': t['tid'], 'name': t['name'], 'iqn': t['iqn'],
                'enabled': t['enabled'] and t['tid'] in current,
                'chapEnabled': t['chapEnabled'], 'chapUser': t['chapUser'],
                'aclMode': t['aclMode'], 'acl': t['acl'],
                'luns': [{'lun': l['lun'], 'sizeGB': l['sizeGB'],
                          'dir': l.get('dir', DEFAULT_LUN_DIR), 'path': l['path']}
                         for l in t['luns']],
                'sessions': live.get('sessions', 0),
            })
        state = {
            'ok': not errors,
            'appliedAt': applied_at,
            'appliedRevision': config['revision'],
            'desiredRevision': desired.get('revision', 0) if isinstance(desired, dict) else 0,
            'pending': desired.get('revision', 0) != config['revision'],
            'configOwner': owner,
            'configSource': source,
            'effective': config,
            'targets': targets_view,
            'nexus': nexus,
            'service': {'active': service_state(), 'port': PORT,
                        'ioThreads': config['global']['ioThreads'], 'listening': listening_ports()},
            'errors': errors,
            'commandResult': command_result,
            'limits': {
                'port': PORT, 'portFixed': True,
                'ioThreadsRange': [1, 16], 'tidRange': [TID_MIN, TID_MAX],
                'sizeRangeGB': [SIZE_MIN_GB, SIZE_MAX_GB],
                'applyIntervalSeconds': 15,
                'kernelLio': False,
                'note': '内核无 LIO target 支持，使用用户态 tgtd；端口固定 3260；LUN 为稀疏文件（Thin）。',
            },
        }
        for t in state['targets']:
            t.pop('chapSecret', None)
        if 'effective' in state:
            for t in state['effective'].get('targets', []):
                if 'chapSecret' in t:
                    t['chapSecret'] = '***' if t['chapSecret'] else ''
        if state != previous:
            atomic(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=1) + '\n', 0o644)
        return state


def read_state():
    try:
        if STATE_FILE.is_file():
            return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        pass
    return None
