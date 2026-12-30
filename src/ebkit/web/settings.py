"""单用户模型配置。保存在私有目录，环境密钥只在提交任务时解析。"""
from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path

from ebkit.conversion import ocr, ocr_model
from ebkit.conversion.models import ModelError, normalize_url
from ebkit.conversion.layout_model import MODELS, status as layout_status
from ebkit.infra.jsonio import atomic_write_text

ROLES = ('vision', 'decision')


class Settings:
    def __init__(self, home: Path, env: Path):
        self.path = home / 'settings.json'
        self.lock = threading.RLock()
        self.revision = uuid.uuid4().hex
        values = {}
        if env.is_file():
            for line in env.read_text(encoding='utf-8-sig').splitlines():
                name, _, value = line.strip().removeprefix('export ').partition('=')
                if name.strip() in ('API_KEY', 'API_URL', 'VISION_MODEL', 'DECISION_MODEL'):
                    values[name.strip()] = value.strip().strip('"\'')

        def getenv(key):
            return os.getenv(key, values.get(key, '')).strip()

        self.url = ''
        if getenv('API_URL'):
            try:
                self.url = normalize_url(getenv('API_URL'))
            except ModelError:
                pass  # 无效的环境地址或直接误填的密钥都不能回显到浏览器。
        self.key = getenv('API_KEY') if self.url else ''
        self.data = {role: {'api_url': self.url, 'enabled': False,
                            'model': getenv(role.upper() + '_MODEL') or 'auto/qwen3.8-flash',
                            'from_env': bool(self.key)} for role in ROLES}
        self.layout = 'auto'
        self.ocr = {'engine': 'rapidocr', 'fallback': True}
        if self.path.is_file():
            self.data = json.loads(self.path.read_text('utf-8'))
            self.layout = self.data.pop('layout', {}).get('engine', 'auto')
            # Preserve a previous explicit opt-in without enabling a remote engine by default.
            policy = self.data.pop('ocr', None)
            if policy is None:
                if self.data['vision']['enabled']:
                    self.ocr['engine'] = 'remote'
            else:
                self.ocr = self._policy(policy)
                if self.ocr['engine'] == 'remote' and self.data['vision']['enabled'] is not True:
                    self.ocr['engine'] = 'rapidocr'
                self.data['vision']['enabled'] = self.ocr['engine'] == 'remote'

    def _key(self, config):
        if config.get('from_env') and config['api_url'] == self.url:
            return self.key
        return config.get('api_key', '')

    def public(self) -> dict:
        from importlib.util import find_spec

        with self.lock:
            out = {'local_ocr': find_spec('rapidocr_onnxruntime') is not None, 'revision': self.revision}
            out['layout'] = layout_status(self.layout)
            out['ocr'] = {**self.ocr, 'engines': ocr.choices(),
                          'resident': self.ocr.get('resident', ocr_model.resident_requested()),
                          'server_available': bool(ocr_model.llama_server())}
            for role, cfg in self.data.items():
                out[role] = {k: cfg[k] for k in ('enabled', 'model', 'api_url')}
                out[role]['key_set'] = bool(self._key(cfg))
            return out

    def _prepare(self, role: str, body: dict, *, test=False) -> dict:
        if role not in ROLES or not isinstance(body, dict):
            raise ModelError('模型配置格式不正确')
        old = self.data[role]
        cfg = old.copy()
        enabled = body.get('enabled', old['enabled'])
        clear = body.get('clear_key', False)
        if type(enabled) is not bool or type(clear) is not bool:
            raise ModelError('模型开关格式不正确')
        cfg['enabled'] = enabled
        for field, limit in (('api_url', 1024), ('model', 180), ('api_key', 4096)):
            value = body.get(field, '' if field == 'api_key' else old[field])
            if not isinstance(value, str) or len(value) > limit or (value and not value.isprintable()):
                raise ModelError('接口地址、模型名或密钥格式不正确')
            if field == 'api_key':
                key = value.strip()
            else:
                cfg[field] = value.strip()
        if cfg['api_url']:
            cfg['api_url'] = normalize_url(cfg['api_url'])
        if key and clear:
            raise ModelError('请勿同时设置和清除密钥')
        if key or clear or old['api_url'] != cfg['api_url']:
            cfg.update(api_key=key, from_env=False)
        if test or enabled:
            from urllib.parse import urlsplit

            if not cfg['model'] or not cfg['api_url']:
                raise ModelError('请填写接口地址和模型名')
            if not self._key(cfg) and urlsplit(cfg['api_url']).hostname not in ('localhost', '127.0.0.1', '::1'):
                raise ModelError('远程模型需要密钥，修改接口地址后须重新填写')
        return cfg

    def _policy(self, data):
        if not isinstance(data, dict) or set(data) - {'engine', 'fallback', 'resident'}:
            raise ModelError('OCR 设置格式不正确')
        engine = ocr.validate(data.get('engine', self.ocr['engine']))
        fallback = data.get('fallback', self.ocr['fallback'])
        if type(fallback) is not bool:
            raise ModelError('OCR 回退开关必须是布尔值')
        policy = {'engine': engine, 'fallback': fallback}
        if 'resident' in data or 'resident' in self.ocr:
            value = data.get('resident', self.ocr.get('resident'))
            if type(value) is not bool:
                raise ModelError('复用本机专用模型的选项必须是布尔值')
            policy['resident'] = value
        return policy

    def save(self, body: dict) -> dict:
        with self.lock:
            if not isinstance(body, dict) or not body or set(body) - {*ROLES, 'layout', 'ocr'}:
                raise ModelError('请提交 OCR、版面或决策模型设置')
            layout = body.get('layout', {'engine': self.layout})
            if not isinstance(layout, dict) or layout.get('engine') not in ('auto', 'rules', *MODELS):
                raise ModelError('请选择有效的本地版面引擎')
            engine = layout['engine']
            if engine in MODELS and engine not in layout_status()['installed']:
                raise ModelError('本地版面模型未安装')
            policy = self._policy(body.get('ocr', {}))
            vision = body.get('vision', {})
            if not isinstance(vision, dict):
                raise ModelError('远程 OCR 配置格式不正确')
            if 'enabled' in vision:
                if type(vision['enabled']) is not bool:
                    raise ModelError('模型开关格式不正确')
                if 'ocr' in body and vision['enabled'] != (policy['engine'] == 'remote'):
                    raise ModelError('远程识图开关与 OCR 选择冲突')
                if 'ocr' not in body:
                    if vision['enabled']:
                        policy['engine'] = 'remote'
                    elif policy['engine'] == 'remote':
                        policy['engine'] = 'rapidocr'
            if 'ocr' in body:
                ocr.validate(policy['engine'], available=True)
            updated = self.data.copy()
            if 'ocr' in body or 'vision' in body:
                updated['vision'] = self._prepare('vision', {**vision, 'enabled': policy['engine'] == 'remote'})
            if 'decision' in body:
                updated['decision'] = self._prepare('decision', body['decision'])
            saved = {**updated, 'layout': {'engine': engine}, 'ocr': policy}
            atomic_write_text(self.path, json.dumps(saved, ensure_ascii=False))
            self.layout = engine
            self.ocr = policy
            self.data = updated
            self.revision = uuid.uuid4().hex
            return self.public()

    def for_test(self, role, body):
        with self.lock:
            if role == 'ocr':
                if not isinstance(body, dict):
                    raise ModelError('OCR 测试格式不正确')
                engine = ocr.validate(body.get('engine'), available=True)
                result = {'ocr': {'engine': engine, 'fallback': False}}
                if engine == 'remote':
                    result['vision'] = self.for_test('vision', body.get('vision', {}))
                return result
            cfg = self._prepare(role, body, test=True)
            return {**cfg, 'api_key': self._key(cfg)}

    def for_crop(self, body):
        with self.lock:
            engine = ocr.validate(body.get('engine', 'rapidocr'), available=True)
            result = {'ocr': {'engine': engine, 'fallback': self.ocr['fallback']}}
            if engine == 'remote':
                if self.ocr['engine'] != 'remote' or body.get('confirm_remote') is not True:
                    raise ModelError('请先启用远程 OCR 并确认本次发送选区')
                if body.get('revision') != self.revision:
                    raise ModelError('远程 OCR 设置已更新，请重新选择并确认')
                result['vision'] = self.for_test('vision', {})
            return result

    def snapshot(self, *, local=False) -> dict:
        with self.lock:
            result = {'layout_engine': self.layout}
            if not local or self.ocr['engine'] not in ('rapidocr', 'remote'):
                result['ocr'] = self.ocr.copy()
            if not local:
                result.update({role: self.for_test(role, {}) for role in ROLES if self.data[role]['enabled']})
            return result
