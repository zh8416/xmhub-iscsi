"""Configuration validation and user-owned view helpers for the iSCSI extension.

Derived from the Xiaomi NAS iscsi.cgi (GPL-3.0-or-later). Runs inside the
Hub-authenticated root WSGI backend; paths are always scoped to the owner
supplied by ``REMOTE_USER``.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path

import engine

STATE_DIR = engine.STATE_DIR
RUNTIME_DIR = engine.RUNTIME_DIR
STATE_FILE = engine.STATE_FILE
USER_RE = engine.USER_RE
NAME_RE = engine.NAME_RE
POOL_RE = engine.POOL_RE
IQN_RE = engine.IQN_RE
DIR_RE = engine.DIR_RE
DEFAULT_LUN_DIR = engine.DEFAULT_LUN_DIR
CHAP_USER_RE = engine.CHAP_USER_RE
CHAP_SECRET_RE = engine.CHAP_SECRET_RE
TID_MIN, TID_MAX = engine.TID_MIN, engine.TID_MAX
LUN_MIN, LUN_MAX = engine.LUN_MIN, engine.LUN_MAX
SIZE_MIN_GB, SIZE_MAX_GB = engine.SIZE_MIN_GB, engine.SIZE_MAX_GB
DEFAULTS = engine.DEFAULTS


def iqn_prefix():
    try:
        host = Path('/proc/sys/kernel/hostname').read_text(encoding='utf-8').strip().lower()
    except OSError:
        host = ''
    host = re.sub(r'[^a-z0-9-]', '-', host).strip('-') or 'nas'
    return 'iqn.%s.local.%s' % (datetime.now().strftime('%Y-%m'), host)


def ensure_state_dir():
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = STATE_DIR.stat()
    if st.st_uid != 0 or st.st_gid != 0:
        raise ValueError('插件状态目录属主异常')
    return STATE_DIR


def safe_lun_dir(pool, owner, directory, allow_root=False, allow_system_owned=False):
    """Resolve a relative LUN directory inside the owner's own pool tree."""
    if not isinstance(directory, str):
        return None
    creds = engine.owner_uid_gid(owner)
    if creds is None:
        return None
    uid, gid = creds
    directory = directory.strip('/')
    if not directory:
        if not allow_root:
            return None
        parts = []
    else:
        if not DIR_RE.fullmatch(directory):
            return None
        parts = directory.split('/')
        if any(part in ('', '.', '..', 'bak') for part in parts):
            return None
    root = Path('/nas') / pool / owner
    try:
        resolved_root = root.resolve(strict=True)
        resolved = (root / directory).resolve(strict=True)
    except OSError:
        return None
    if resolved != resolved_root and resolved_root not in resolved.parents:
        return None
    try:
        st = resolved.stat()
        if st.st_uid != uid:
            if not (allow_system_owned and st.st_gid == gid):
                return None
    except OSError:
        return None
    return root, resolved, '/'.join(parts)


def valid_lun_dir(pool, owner, directory):
    return safe_lun_dir(pool, owner, directory) is not None


def browse_lun_dirs(pool, owner, directory):
    found = safe_lun_dir(pool, owner, directory, allow_root=True, allow_system_owned=True)
    if found is None:
        raise ValueError('目录不存在、无权访问或超出你的数据范围')
    root, resolved, relative = found
    uid, gid = engine.owner_uid_gid(owner)
    entries = []
    for child in resolved.iterdir():
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            cst = child.stat()
            if cst.st_uid != uid and cst.st_gid != gid:
                continue
            name = child.name
            if not isinstance(name, str) or '/' in name or '\x00' in name:
                continue
            # Never enumerate the firmware-maintained RAID1 backup area or trash.
            if name in ('bak', '.#trash') or name.startswith('.'):
                continue
            entries.append({'name': name, 'path': (relative + '/' if relative else '') + name})
        except OSError:
            continue
    entries.sort(key=lambda item: item['name'])
    parent = relative.rsplit('/', 1)[0] if '/' in relative else ''
    return {'ok': True, 'path': relative, 'parent': parent, 'entries': entries,
            'hint': '仅列出你自己拥有、真实存在的文件夹；符号链接不可选。'}


def mkdir_lun_dir(pool, owner, directory, name):
    if not isinstance(name, str) or not name or len(name) > 255 or name in ('.', '..', 'bak') \
       or '/' in name or '\x00' in name or name.strip() != name or name.startswith('.'):
        raise ValueError('文件夹名称无效（1-255 字符，不能含 / 或首尾空格）')
    found = safe_lun_dir(pool, owner, directory, allow_root=True, allow_system_owned=True)
    if found is None:
        raise ValueError('上级目录不存在、无权访问或超出你的数据范围')
    uid, gid = engine.owner_uid_gid(owner)
    root, resolved, relative = found
    target = resolved / name
    if target.exists() or target.is_symlink():
        raise ValueError('同名文件夹已存在')
    try:
        target.mkdir(mode=0o775)
        os.chown(str(target), uid, gid)
    except OSError as exc:
        raise ValueError('创建失败：' + str(exc)[:120])
    return {'ok': True, 'path': (relative + '/' if relative else '') + name,
            'message': '已创建文件夹 ' + name}


def read_config():
    path = STATE_DIR / 'config.json'
    if path.is_symlink() or not path.is_file():
        return json.loads(json.dumps(DEFAULTS))
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('bad config')
        result = json.loads(json.dumps(DEFAULTS))
        glob = data.get('global', {})
        if isinstance(glob, dict):
            for key in ('enabled', 'ioThreads'):
                if key in glob:
                    result['global'][key] = glob[key]
        targets = data.get('targets', [])
        if isinstance(targets, list):
            result['targets'] = targets
        result['revision'] = data.get('revision', 0) if isinstance(data.get('revision'), int) else 0
        return result
    except (OSError, ValueError):
        raise ValueError('已保存的配置损坏，请重置为默认值后重新保存')


def write_config(config):
    ensure_state_dir()
    path = STATE_DIR / 'config.json'
    fd, temporary = tempfile.mkstemp(prefix='.config-', dir=str(STATE_DIR))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(config, stream, ensure_ascii=False, indent=1)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.chown(temporary, 0, 0)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def audit(owner, action, summary, result):
    ensure_state_dir()
    path = STATE_DIR / 'audit.log'
    entry = {'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
             'user': owner, 'action': action, 'summary': summary, 'result': result}
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + '\n')


def validate_config(payload, owner, pool):
    problems = []
    glob = payload.get('global', {})
    if not isinstance(glob, dict):
        raise ValueError('global 字段无效')
    enabled = glob.get('enabled', True)
    threads = glob.get('ioThreads', 4)
    if not isinstance(enabled, bool):
        problems.append('总开关必须为布尔值')
    if isinstance(threads, bool) or not isinstance(threads, int) or not (1 <= threads <= 16):
        problems.append('IO 线程数须为 1-16 的整数')
    targets = payload.get('targets', [])
    if not isinstance(targets, list) or len(targets) > TID_MAX:
        raise ValueError('targets 字段无效或数量超限')
    seen_tid, seen_iqn, clean = set(), set(), []
    for item in targets:
        if not isinstance(item, dict):
            problems.append('存在无效的 target')
            continue
        tid = item.get('tid')
        if isinstance(tid, bool) or not isinstance(tid, int) or not (TID_MIN <= tid <= TID_MAX) or tid in seen_tid:
            problems.append('TID 无效或重复')
            continue
        seen_tid.add(tid)
        name = item.get('name', '')
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            problems.append('TID %d 名称无效（字母数字开头，1-32 位）' % tid)
            continue
        iqn = item.get('iqn', '')
        if not isinstance(iqn, str) or not IQN_RE.fullmatch(iqn):
            problems.append('TID %d 的 IQN 格式无效' % tid)
            continue
        if iqn in seen_iqn:
            problems.append('IQN 不能重复')
            continue
        seen_iqn.add(iqn)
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
        if any(not isinstance(x, str) or not IQN_RE.fullmatch(x) for x in acl):
            problems.append('TID %d 存在无效 initiator IQN' % tid)
            continue
        luns = item.get('luns', [])
        if not isinstance(luns, list) or len(luns) > 16:
            problems.append('TID %d 的 LUN 数量无效或超限（最多 16）' % tid)
            continue
        seen_lun, lun_ok, clean_luns = set(), True, []
        for lun_item in luns:
            if not isinstance(lun_item, dict):
                problems.append('TID %d 的 LUN 项无效' % tid)
                lun_ok = False
                break
            lun = lun_item.get('lun')
            if isinstance(lun, bool) or not isinstance(lun, int) or not (LUN_MIN <= lun <= LUN_MAX) or lun in seen_lun:
                problems.append('TID %d 的 LUN 编号无效或重复' % tid)
                lun_ok = False
                break
            seen_lun.add(lun)
            size = lun_item.get('sizeGB')
            if isinstance(size, bool) or not isinstance(size, int) or not (SIZE_MIN_GB <= size <= SIZE_MAX_GB):
                problems.append('LUN %d 容量无效（1-16384 GB）' % lun)
                lun_ok = False
                break
            lp = lun_item.get('pool', pool)
            lname = lun_item.get('name', '')
            ldir = lun_item.get('dir', DEFAULT_LUN_DIR)
            if not isinstance(lp, str) or not POOL_RE.fullmatch(lp) or not isinstance(lname, str) or not NAME_RE.fullmatch(lname):
                problems.append('LUN %d 的磁盘名称或存储池无效' % lun)
                lun_ok = False
                break
            if not valid_lun_dir(lp, owner, ldir):
                problems.append('LUN %d 的磁盘目录无效：须为自己数据目录内已建好的文件夹' % lun)
                lun_ok = False
                break
            clean_luns.append({'lun': lun, 'sizeGB': size, 'pool': lp, 'name': lname, 'dir': ldir})
        if not lun_ok:
            continue
        clean.append({
            'tid': tid, 'name': name, 'iqn': iqn,
            'enabled': bool(item.get('enabled', True)),
            'chapEnabled': chap_enabled,
            'chapUser': chap_user if chap_enabled else '',
            'chapSecret': chap_secret if chap_enabled else '',
            'aclMode': acl_mode, 'acl': acl if acl_mode == 'custom' else [],
            'luns': clean_luns,
        })
    if problems:
        raise ValueError('；'.join(problems))
    return {'enabled': bool(enabled), 'ioThreads': threads, 'targets': clean}


def status(owner):
    state = engine.read_state()
    config = read_config()
    if state:
        for t in state.get('targets', []):
            t.pop('chapSecret', None)
    safe_config = json.loads(json.dumps(config))
    for t in safe_config.get('targets', []):
        if 'chapSecret' in t and t['chapSecret']:
            t['chapSecret'] = '***'
    return {
        'ok': True, 'pluginVersion': '1.0.12', 'account': owner,
        'desired': safe_config, 'state': state,
        'hasState': state is not None,
        'pending': bool(state and state.get('pending')),
        'errors': (state or {}).get('errors') or [],
        'limits': (state or {}).get('limits', {
            'port': 3260, 'portFixed': True, 'ioThreadsRange': [1, 16],
            'tidRange': [TID_MIN, TID_MAX], 'sizeRangeGB': [SIZE_MIN_GB, SIZE_MAX_GB],
            'kernelLio': False, 'applyIntervalSeconds': 15,
        }),
    }


def capabilities(state):
    limits = (state or {}).get('limits', {})
    return {
        'ok': True, 'limits': limits,
        'note': ('本机内核未提供 LIO target，插件使用用户态 tgtd 提供标准 iSCSI target；'
                 '服务端口固定 3260；LUN 以稀疏文件（Thin Provisioning）形式按需占用空间；'
                 '支持 CHAP 单向认证、按 initiator IQN 的访问控制与在线会话查看。'),
    }


def write_disconnect_command(tid, sid, rid):
    if isinstance(tid, bool) or not isinstance(tid, int) or not (TID_MIN <= tid <= TID_MAX):
        raise ValueError('TID 无效')
    if isinstance(sid, bool) or not isinstance(sid, int) or not (1 <= sid <= 65535):
        raise ValueError('会话 ID 无效')
    if not isinstance(rid, str) or not rid or len(rid) > 64 or not re.fullmatch(r'[A-Za-z0-9._-]+', rid):
        raise ValueError('请求编号无效')
    command = {'action': 'disconnect_session', 'tid': tid, 'sid': sid, 'requestId': rid}
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = RUNTIME_DIR / 'command.json'
    fd, temporary = tempfile.mkstemp(prefix='.command-', dir=str(RUNTIME_DIR))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(command, stream, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.chown(temporary, 0, 0)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {'ok': True, 'requestId': rid,
            'message': '断开请求已提交，正在应用（断开后该 initiator 需重新连接）。'}
