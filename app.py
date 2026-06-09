"""VISA device direct-mapping (passthrough) tool.

Frontend (Element Plus) is loaded into a pywebview window. The Python side
exposes a JsApi class via pywebview's `js_api`, while log messages are
pushed to the page through `window.evaluate_js`.

This is the *direct-only* build: the relay never decodes a protocol. For each
enabled protocol it pairs an accepted client connection one-to-one with a TCP
connection to the same protocol on the target and pumps bytes both ways
verbatim. HiSLIP and SOCKET are plain single-port mappings; VXI-11 is special
— the relay proxies the portmapper (port 111), which hands out the dynamic
core/async ports, then pumps those channels.

The UI takes a local (mapped) host and a remote (target) host plus one shared
set of protocol checkboxes. Each enabled protocol becomes its own passthrough,
listening locally and forwarding to the same protocol on the target.
"""

import json
import logging
import os
import pickle
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import webview

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from vxi11_server.transports import (
    AddressInfo,
    Transport,
    make_passthrough_source,
)
from vxi11_server.transports.base import HISLIP_DEFAULT_PORT, SOCKET_DEFAULT_PORT


def default_view_url() -> str:
    if 'VIEW_URL' in os.environ:
        return os.environ['VIEW_URL']

    base_dir = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
    bundled_index = base_dir / 'view' / 'dist' / 'index.html'
    if bundled_index.exists():
        return bundled_index.resolve().as_uri()

    local_index = Path(__file__).resolve().parent / 'view' / 'dist' / 'index.html'
    if local_index.exists():
        return local_index.resolve().as_uri()

    return 'http://localhost:5173'


def get_local_ipv4() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(('8.8.8.8', 80))
            host = sock.getsockname()[0]
            if host and not host.startswith('127.'):
                return host
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            host = info[4][0]
            if host and not host.startswith('127.'):
                return host
    except OSError:
        pass

    return None


def default_config(source_host: str | None = None, target_host: str = '192.168.1.10') -> dict:
    """Default merged config: all three protocols enabled, standard ports.

    A single protocol set applies to both ends. Each protocol keeps a separate
    local (listen) port and target (connect) port; VXI-11 uses the portmapper
    and needs no port.
    """
    return {
        'source_host': source_host or (get_local_ipv4() or '0.0.0.0'),
        'target_host': target_host,
        'vxi11': True,
        'hislip': {
            'enabled': True,
            'source_port': HISLIP_DEFAULT_PORT,
            'target_port': HISLIP_DEFAULT_PORT,
        },
        'socket': {
            'enabled': True,
            'source_port': SOCKET_DEFAULT_PORT,
            'target_port': SOCKET_DEFAULT_PORT,
        },
    }


def format_exception(exc: Exception) -> str:
    if isinstance(exc, KeyError) and exc.args:
        return str(exc.args[0])
    message = str(exc).strip()
    if message:
        return message
    return exc.__class__.__name__


_TRANSPORT_LABELS = {
    Transport.VXI11: 'VXI-11',
    Transport.HISLIP: 'HiSLIP',
    Transport.SOCKET: 'SOCKET',
}


_LOG_PRIORITY = {
    'DEBUG': 10,
    'INFO': 20,
    'SUCCESS': 20,
    'WARN': 30,
    'WARNING': 30,
    'ERROR': 40,
}
_DEFAULT_LOG_LEVEL = 'INFO'

# A fixed subdir under the OS temp dir. tempfile.gettempdir() returns a
# stable location across launches (/tmp on Linux, %TEMP% on Windows), so
# data saved here survives restarts. Intentionally NOT sys._MEIPASS,
# which is a fresh per-launch pyinstaller scratch dir.
_STATE_DIR_NAME = 'visa-mapping-tool'
_STATE_FILE_NAME = 'last_inputs.pkl'


def _state_file_path() -> Path:
    base = Path(tempfile.gettempdir()) / _STATE_DIR_NAME
    base.mkdir(parents=True, exist_ok=True)
    return base / _STATE_FILE_NAME


def _validate_port(label: str, value) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValueError(f'{label} 端口需为整数')
    if not 1 <= port <= 65535:
        raise ValueError(f'{label} 端口需在 1–65535 之间')
    return port


def _build_passthrough_pairs(cfg: dict) -> list[tuple[AddressInfo, AddressInfo]]:
    """Turn the merged UI config into (source, target) AddressInfo pairs.

    One pair per enabled protocol. The source carries the local listen host
    and port; the target carries the remote host and connect port.
    """
    if not isinstance(cfg, dict):
        raise ValueError('配置无效')
    source_host = (cfg.get('source_host') or '').strip()
    target_host = (cfg.get('target_host') or '').strip()
    if not source_host:
        raise ValueError('映射设备: 主机 IP 不能为空')
    if not target_host:
        raise ValueError('目标设备: 主机 IP 不能为空')

    pairs: list[tuple[AddressInfo, AddressInfo]] = []

    if cfg.get('vxi11'):
        src = AddressInfo(
            raw=f'TCPIP::{source_host}::inst0::INSTR',
            transport=Transport.VXI11,
            host=source_host,
            device='inst0',
        )
        dst = AddressInfo(
            raw=f'TCPIP::{target_host}::inst0::INSTR',
            transport=Transport.VXI11,
            host=target_host,
            device='inst0',
        )
        pairs.append((src, dst))

    hislip = cfg.get('hislip') or {}
    if hislip.get('enabled'):
        src_port = _validate_port('映射 HiSLIP', hislip.get('source_port', HISLIP_DEFAULT_PORT))
        dst_port = _validate_port('目标 HiSLIP', hislip.get('target_port', HISLIP_DEFAULT_PORT))
        src = AddressInfo(
            raw=f'TCPIP::{source_host}::hislip0::INSTR',
            transport=Transport.HISLIP,
            host=source_host,
            hislip_name='hislip0',
            port=src_port,
        )
        dst = AddressInfo(
            raw=f'TCPIP::{target_host}::hislip0::INSTR',
            transport=Transport.HISLIP,
            host=target_host,
            hislip_name='hislip0',
            port=dst_port,
        )
        pairs.append((src, dst))

    sock = cfg.get('socket') or {}
    if sock.get('enabled'):
        src_port = _validate_port('映射 SOCKET', sock.get('source_port', SOCKET_DEFAULT_PORT))
        dst_port = _validate_port('目标 SOCKET', sock.get('target_port', SOCKET_DEFAULT_PORT))
        src = AddressInfo(
            raw=f'TCPIP::{source_host}::{src_port}::SOCKET',
            transport=Transport.SOCKET,
            host=source_host,
            port=src_port,
        )
        dst = AddressInfo(
            raw=f'TCPIP::{target_host}::{dst_port}::SOCKET',
            transport=Transport.SOCKET,
            host=target_host,
            port=dst_port,
        )
        pairs.append((src, dst))

    if not pairs:
        raise ValueError('至少需要启用一个协议')
    return pairs


class JsApi:
    """Methods exposed to the webview as ``window.pywebview.api.*``."""

    def __init__(self):
        self._window = None
        self._sources: list = []
        self._running = False
        self._config: dict | None = None
        self._lock = threading.Lock()
        self._log_level = _DEFAULT_LOG_LEVEL
        self._persisted: dict = self._load_persisted()

    def attach_window(self, window: 'webview.Window') -> None:
        self._window = window

    # ---- pickle persistence ------------------------------------------

    def _load_persisted(self) -> dict:
        try:
            with _state_file_path().open('rb') as f:
                data = pickle.load(f)
        except (FileNotFoundError, EOFError, pickle.UnpicklingError, OSError):
            return {}
        if not isinstance(data, dict):
            return {}
        level = data.get('log_level')
        if isinstance(level, str) and level.upper() in _LOG_PRIORITY:
            self._log_level = level.upper()
        return data

    def _save_persisted(self) -> None:
        data = {
            'config': self._persisted.get('config'),
            'log_level': self._log_level,
        }
        try:
            with _state_file_path().open('wb') as f:
                pickle.dump(data, f)
        except OSError:
            pass

    # ---- log push -----------------------------------------------------

    def push_log(self, level: str, msg: str) -> None:
        if not self._window:
            return
        if _LOG_PRIORITY.get(level.upper(), 0) < _LOG_PRIORITY.get(self._log_level, 0):
            return
        payload = json.dumps({
            'level': level,
            'time': time.strftime('%H:%M:%S'),
            'msg': msg,
        })
        try:
            self._window.evaluate_js(f'window.__pushLog && window.__pushLog({payload})')
        except Exception:
            pass

    def set_log_level(self, level: str):
        level_up = level.upper() if isinstance(level, str) else ''
        if level_up not in _LOG_PRIORITY:
            return {'ok': False, 'message': f'未知日志等级: {level}'}
        self._log_level = level_up
        self._save_persisted()
        return {'ok': True, 'level': level_up}

    # ---- public js api ------------------------------------------------

    def get_status(self):
        return {
            'running': self._running,
            'config': self._config,
            'log_level': self._log_level,
        }

    def get_persisted_state(self):
        return {
            'config': self._persisted.get('config'),
            'log_level': self._log_level,
        }

    def get_default_config(self):
        local = get_local_ipv4() or '0.0.0.0'
        return default_config(local)

    def start_mapping(self, config: dict):
        with self._lock:
            if self._running:
                return {'ok': False, 'message': '映射已在运行'}

            try:
                pairs = _build_passthrough_pairs(config)
            except ValueError as exc:
                return {'ok': False, 'message': str(exc)}

            self._persisted['config'] = config
            self._save_persisted()

            started: list = []
            try:
                for src_addr, dst_addr in pairs:
                    src = make_passthrough_source(src_addr, dst_addr, self.push_log)
                    src.start()
                    started.append(src)
                    self.push_log(
                        'INFO',
                        f'  · {_TRANSPORT_LABELS[src_addr.transport]} '
                        f'{src_addr.raw} → {dst_addr.raw} [TCP 直转]',
                    )

                self._sources = started
                self._running = True
                self._config = config
                self.push_log(
                    'SUCCESS',
                    f'映射已启动: {len(pairs)} 个协议直连转发',
                )
                return {'ok': True}
            except Exception as exc:
                message = format_exception(exc)
                self.push_log('ERROR', f'启动失败: {message}')
                for src in started:
                    try:
                        src.stop()
                    except Exception:
                        pass
                self._sources = []
                self._running = False
                self._config = None
                return {'ok': False, 'message': f'启动失败: {message}'}

    def stop_mapping(self):
        with self._lock:
            if not self._running:
                return {'ok': True}
            try:
                self._cleanup()
                self.push_log('INFO', '映射已停止')
                return {'ok': True}
            except Exception as exc:
                message = format_exception(exc)
                self.push_log('ERROR', f'停止失败: {message}')
                return {'ok': False, 'message': f'停止失败: {message}'}

    def _cleanup(self):
        for src in self._sources:
            try:
                src.stop()
            except Exception as exc:
                self.push_log(
                    'WARN',
                    f'source 收尾异常 (已忽略): {format_exception(exc)}',
                )
        self._sources = []
        self._running = False
        self._config = None


api = JsApi()


def main():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )

    url = default_view_url()

    window = webview.create_window(
        title='VISA 设备映射工具',
        url=url,
        js_api=api,
        width=960,
        height=720,
        confirm_close=True,
        text_select=True,
    )
    api.attach_window(window)

    debug = os.environ.get('VIEW_DEBUG', '1') != '0'
    webview.start(debug=debug)


if __name__ == '__main__':
    main()
