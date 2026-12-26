"""WSGI application for the xmhub-iscsi extension (GPL-3.0-or-later).

The Hub's ``sdk_http.py`` runs this module as root behind an authenticated
local Unix socket, and supplies the NAS owner in ``environ["REMOTE_USER"]``.
All API routes are relative to the plugin prefix (``/api/<action>``).
"""
from __future__ import annotations

import json
import os
import threading
import time

import engine
import webui

MAX_BODY = 262144
POLL_SECONDS = 15
_owner = None
_started = False
_start_lock = threading.Lock()


def _background_loop(owner):
    while True:
        try:
            engine.apply(owner)
        except Exception as exc:
            engine.log('background apply failed: ' + str(exc))
        time.sleep(POLL_SECONDS)


def _start(owner):
    global _owner, _started
    with _start_lock:
        if _started:
            return
        engine.ensure_dirs()
        _owner = owner
        try:
            engine.apply(owner)
        except Exception as exc:
            engine.log('initial apply failed: ' + str(exc))
        threading.Thread(target=_background_loop, args=(owner,), daemon=True,
                         name='iscsi-apply').start()
        _started = True


def defer_update():
    """Avoid restarting tgtd while initiators have active sessions."""
    state = engine.read_state() or {}
    if state.get('nexus'):
        return True, '存在在线 iSCSI 会话，暂缓更新'
    return False


def _respond(start, status, payload):
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    start(status, [('Content-Type', 'application/json; charset=utf-8'),
                   ('Content-Length', str(len(body))),
                   ('Cache-Control', 'no-store'),
                   ('X-Content-Type-Options', 'nosniff')])
    return [body]


def _read_json(environ):
    try:
        length = int(environ.get('CONTENT_LENGTH') or '0')
    except ValueError:
        raise ValueError('请求大小无效')
    if not 0 < length <= MAX_BODY:
        raise ValueError('请求大小无效')
    raw = environ['wsgi.input'].read(length)
    if len(raw) != length:
        raise ValueError('请求不完整')
    data = json.loads(raw or b'{}')
    if not isinstance(data, dict):
        raise ValueError('无效请求')
    return data


def _dispatch(action, owner, data, method):
    pool = 'pool0'
    if action == 'status':
        return webui.status(owner)
    if action == 'get_config':
        return {'ok': True, 'config': webui.read_config(),
                'suggestIqn': '%s:%s' % (webui.iqn_prefix(), owner),
                'defaultPool': pool}
    if action == 'capabilities':
        return webui.capabilities(engine.read_state())
    if action == 'audit':
        path = webui.STATE_DIR / 'audit.log'
        items = []
        if path.is_file() and not path.is_symlink():
            for line in path.read_text(encoding='utf-8', errors='replace').splitlines()[-100:]:
                try:
                    items.append(json.loads(line))
                except ValueError:
                    continue
        return {'ok': True, 'entries': list(reversed(items))}
    if action == 'browse_dir':
        return webui.browse_lun_dirs(pool, owner, data.get('path', ''))
    if action == 'save_config':
        checked = webui.validate_config(data, owner, pool)
        config = {'revision': int(time.time()),
                  'global': {'enabled': checked['enabled'], 'ioThreads': checked['ioThreads']},
                  'targets': checked['targets']}
        webui.write_config(config)
        webui.audit(owner, '保存配置',
                    '总开关=%s 线程=%d Target数=%d' %
                    (checked['enabled'], checked['ioThreads'], len(checked['targets'])), '已提交')
        engine.apply(owner)
        return {'ok': True, 'revision': config['revision'], 'saved': True,
                'message': '已保存 %d 个 Target 配置并即时应用。' % len(checked['targets'])}
    if action == 'reset_config':
        config = {'revision': int(time.time()),
                  'global': {'enabled': True, 'ioThreads': 4}, 'targets': []}
        webui.write_config(config)
        webui.audit(owner, '恢复默认', '关闭全部 Target、线程 4', '已提交')
        engine.apply(owner)
        return {'ok': True, 'revision': config['revision'], 'saved': True,
                'message': '已恢复默认配置（无 Target）并即时应用。'}
    if action == 'mkdir_dir':
        result = webui.mkdir_lun_dir(pool, owner, data.get('path', ''), data.get('name', ''))
        webui.audit(owner, '新建文件夹', result['path'], '成功')
        return result
    if action == 'disconnect_session':
        result = webui.write_disconnect_command(data.get('tid'), data.get('sid'), data.get('requestId'))
        webui.audit(owner, '断开会话', 'TID=%s SID=%s' % (data.get('tid'), data.get('sid')), '已提交')
        engine.apply(owner)
        return result
    raise KeyError('未知操作')


def application(environ, start_response):
    owner = environ.get('REMOTE_USER') or _owner or ''
    if not engine.USER_RE.fullmatch(owner):
        return _respond(start_response, '403 Forbidden', {'ok': False, 'error': '无法确认机主身份'})
    try:
        _start(owner)
    except Exception as exc:
        engine.log('startup failed: ' + str(exc))
        return _respond(start_response, '500 Internal Server Error', {'ok': False, 'error': '服务初始化失败'})

    path = environ.get('PATH_INFO', '')
    if not path.startswith('/api/'):
        return _respond(start_response, '404 Not Found', {'ok': False, 'error': 'Not found'})
    action = path[5:].strip('/')
    method = environ.get('REQUEST_METHOD', 'GET')
    readonly = {'status', 'get_config', 'audit', 'capabilities', 'browse_dir'}
    if method == 'GET':
        if action not in readonly:
            return _respond(start_response, '405 Method Not Allowed', {'ok': False, 'error': 'Use POST'})
        data = {}
    elif method == 'POST':
        try:
            data = _read_json(environ)
        except ValueError as exc:
            return _respond(start_response, '400 Bad Request', {'ok': False, 'error': str(exc)})
    else:
        return _respond(start_response, '405 Method Not Allowed', {'ok': False, 'error': 'Method not allowed'})
    try:
        return _respond(start_response, '200 OK', _dispatch(action, owner, data, method))
    except ValueError as exc:
        return _respond(start_response, '200 OK', {'ok': False, 'error': str(exc)})
    except KeyError:
        return _respond(start_response, '404 Not Found', {'ok': False, 'error': '未知操作'})
    except Exception as exc:
        engine.log('api %s failed: %s' % (action, exc))
        return _respond(start_response, '500 Internal Server Error',
                        {'ok': False, 'error': '内部服务处理异常，请稍后重试'})


# Start the tgtd reconciliation loop on service startup, so a reboot restores
# the iSCSI target before the first UI request arrives.
_startup_owner = os.environ.get('NAS_USER_ID') or ''
if engine.USER_RE.fullmatch(_startup_owner):
    try:
        _start(_startup_owner)
    except Exception as exc:
        engine.log('module startup failed: ' + str(exc))
