import copy
import json
import logging
import random
import re
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Condition, Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


JSON_INSTRUCTION = '\nOutput only a JSON object.'
AUTO_PROMPT_START = 4
DEFAULT_MANUAL_PROMPT_CONCURRENCY = 50
MAX_PROMPT_CONCURRENCY = 256
SCENE_PROMPT_ATTEMPTS = 3
IDENTITY_ATTEMPTS = 3
SCENE_ERROR_LOG = 'text-api-errors.jsonl'
SCENE_RESPONSE_LOG = 'text-api-responses.jsonl'


class ProviderError(RuntimeError):
    def __init__(self, detail, status=0, *, headers=None, codes=()):
        super().__init__(detail)
        self.status = status
        self.headers = headers or {}
        self.codes = codes


class ScenePromptError(ProviderError):
    def __init__(self, detail, results, pending, *, request_failed=False):
        super().__init__(detail)
        self.results = results
        self.scene_ids = list(pending)
        self.request_failed = request_failed


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def prompt_text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('请输入非空的提示词。')
    return value.strip()


def _json_messages(system, payload):
    return [{'role': 'system', 'content': system + JSON_INSTRUCTION},
            {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}]


def _completion_json(response):
    message = response['choices'][0]['message']['content'].strip()
    message = re.sub(r'^```(?:json)?\s*|\s*```$', '', message, flags=re.IGNORECASE)
    return json.loads(message)


def base_url(url, local=False):
    parsed = urlsplit(url.strip().rstrip('/'))
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        raise ValueError('请填写有效的服务地址。')
    local_hosts = {'127.0.0.1', 'localhost', '::1'}
    if (local or parsed.scheme == 'http') and parsed.hostname not in local_hosts:
        raise ValueError('ComfyUI 请使用本机地址，远程文本 API 请使用 HTTPS。')
    return parsed.geturl()


def request(url, data=None, key='', binary=False, local=False, timeout=120, *, on_headers=None):
    headers = {'Accept': 'image/*' if binary else 'application/json'}
    if data is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(data, ensure_ascii=False).encode('utf-8')
    if key:
        headers['Authorization'] = f'Bearer {key}'
    opener = build_opener(ProxyHandler({}), NoRedirect()) if local else build_opener(NoRedirect())
    try:
        with opener.open(Request(url, data, headers), timeout=timeout) as response:
            if on_headers is not None:
                on_headers(response.headers)
            raw = response.read(32 * 1024 * 1024 + 1)
    except HTTPError as error:
        raw_error = error.read(8192).decode('utf-8', errors='replace')
        if key:
            raw_error = raw_error.replace(key, '[API Key]')
        codes = ()
        if error.code == 429:
            try:
                detail = json.loads(raw_error).get('error') or {}
                codes = tuple(code for name in ('code', 'type') if isinstance(code := detail.get(name), str))
            except (ValueError, AttributeError):
                pass
        raise ProviderError(f'HTTP {error.code} {raw_error[:900]}', error.code,
                            headers=error.headers, codes=codes) from None
    except (URLError, TimeoutError, OSError) as error:
        raise ProviderError(f'服务连接失败（{error}）') from None
    if len(raw) > 32 * 1024 * 1024:
        raise ProviderError('服务响应超过 32 MB。')
    if binary:
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        raise ProviderError('服务返回了非 JSON 响应。') from None


def _reset_wait(headers):
    delays = []
    scales = {'h': 3600, 'm': 60, 's': 1, 'ms': 0.001}
    for bucket in ('requests', 'tokens', 'project-tokens'):
        if headers.get(f'x-ratelimit-remaining-{bucket}') != '0':
            continue
        value = headers.get(f'x-ratelimit-reset-{bucket}', '')
        if re.fullmatch(r'(?:\d+(?:\.\d+)?(?:ms|[hms]))+', value):
            delays.append(sum(float(number) * scales[unit]
                              for number, unit in re.findall(r'(\d+(?:\.\d+)?)(ms|[hms])', value)))
    return max(delays, default=0)


def _retry_after(headers):
    value = headers.get('Retry-After', '')
    if re.fullmatch(r'\d+(?:\.\d+)?', value):
        return float(value)
    if value:
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    return 0


def prompt_concurrency_mode(settings):
    # Older projects can contain a saved concurrency cap without a mode.
    mode = settings.get('prompt_concurrency_mode', 'manual' if 'prompt_concurrency' in settings else 'auto')
    if mode not in ('auto', 'manual'):
        raise ValueError('请选择自动或手动并发模式。')
    return mode


class _SceneRequestLimit:
    PERMANENT_CODES = {
        'insufficient_quota', 'insufficient_balance', 'billing_hard_limit_reached', 'credit_balance_exhausted',
        'api_key_spend_limit_exceeded', 'project_spend_limit_exceeded', 'organization_spend_limit_exceeded',
        'organization_usage_limit_exceeded', 'usage_limit_exceeded',
    }

    def __init__(self, maximum, check_cancel, *, auto=False):
        self.maximum = maximum
        self.width = min(AUTO_PROMPT_START, maximum) if auto else maximum
        self.slow_start = auto
        self.check_cancel = check_cancel
        self.condition = Condition()
        self.active = self.epoch = self.successes = 0
        self.blocked_until = 0
        self.stopped = None

    def acquire(self):
        with self.condition:
            while True:
                if self.check_cancel is not None:
                    self.check_cancel()
                if self.stopped is not None:
                    raise ProviderError(str(self.stopped), self.stopped.status)
                if self.active < self.width and monotonic() >= self.blocked_until:
                    self.active += 1
                    return self.epoch
                self.condition.wait(timeout=0.2)

    def release(self, epoch, success):
        with self.condition:
            self.active -= 1
            if success and self.epoch == epoch and self.width < self.maximum:
                self.successes += 1
                if self.successes >= max(2, self.width):
                    increase = self.width if self.slow_start else 1
                    self.width = min(self.maximum, self.width + increase)
                    self.successes = 0
            self.condition.notify_all()

    def parallelism(self):
        with self.condition:
            return self.width

    def observe_headers(self, headers):
        delay = _reset_wait(headers)
        if delay:
            with self.condition:
                self.blocked_until = max(self.blocked_until, monotonic() + delay)

    def waiting(self):
        with self.condition:
            return self.stopped is None and monotonic() < self.blocked_until

    def send(self, url, data, key, **options):
        for retry in range(3):
            epoch = self.acquire()
            success = False
            try:
                response = request(url, data, key, **options, on_headers=self.observe_headers)
                success = True
                return response
            except ProviderError as error:
                if error.status != 429:
                    raise
                with self.condition:
                    if retry == 2 or self.PERMANENT_CODES.intersection(error.codes):
                        self.stopped = error
                        raise
                    if self.epoch == epoch:
                        self.width = max(1, self.width // 2)
                        self.slow_start = False
                        self.successes = 0
                        self.epoch += 1
                    delay = max(_retry_after(error.headers), _reset_wait(error.headers), 2 ** retry)
                    self.blocked_until = max(self.blocked_until, monotonic() + delay + random.uniform(0, 0.25))
            finally:
                self.release(epoch, success)


class TextAPI:
    def __init__(self, settings, key, check_cancel=None, *, scene_log_dir=None):
        url = base_url(settings['api_url'])
        self.url = url if url.endswith('/chat/completions') else url + '/chat/completions'
        self.local = urlsplit(url).hostname in {'127.0.0.1', 'localhost', '::1'}
        self.model = settings['api_model']
        self.key = key
        self.json_mode = True
        self.check_cancel = check_cancel
        self.scene_log_dir = scene_log_dir
        auto = prompt_concurrency_mode(settings) == 'auto'
        maximum = MAX_PROMPT_CONCURRENCY if auto else settings.get('prompt_concurrency', DEFAULT_MANUAL_PROMPT_CONCURRENCY)
        self.scene_limit = _SceneRequestLimit(maximum, check_cancel, auto=auto)
        self.log_lock = Lock()
        self.log_raw_scene_responses = settings.get('log_raw_scene_responses', False)

    def record_response(self, batch, attempt, response, parsed, json_mode, error=None, *, accepted=None):
        if batch is None or (error is None and not self.log_raw_scene_responses):
            return
        envelope = response if isinstance(response, dict) else {}
        choices = envelope.get('choices')
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = choice.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        usage = envelope.get('usage')
        record = {
            **batch,
            'time': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'model': self.model,
            'attempt': attempt,
            'response_id': envelope.get('id'),
            'finish_reason': choice.get('finish_reason'),
            'json_mode': json_mode,
            'completion_tokens': usage.get('completion_tokens') if isinstance(usage, dict) else None,
            'outcome': 'success' if error is None else 'invalid_response',
        }
        if error is not None:
            record.update(error_type=type(error).__name__, error=str(error))
            if not isinstance(content, str):
                record['content_type'] = type(content).__name__
        prompts = parsed.get('prompts') if isinstance(parsed, dict) else None
        if 'scene_ids' in batch and isinstance(prompts, dict):
            record['returned_scene_ids'] = list(prompts)
            record['missing_scene_ids'] = [scene_id for scene_id in batch['scene_ids'] if scene_id not in prompts]
        if accepted is not None:
            record['accepted_scene_ids'] = list(accepted)
        identity_map = record.pop('identity_map', None)
        if error is not None:
            if self.key:
                record['error'] = record['error'].replace(self.key, '[API Key]')
            self.append_log(SCENE_ERROR_LOG, record)
        if self.log_raw_scene_responses:
            if identity_map is not None:
                record['identity_map'] = identity_map
            if isinstance(content, str) and self.key:
                content = content.replace(self.key, '[API Key]')
            self.append_log(SCENE_RESPONSE_LOG, {**record, 'content': content if isinstance(content, str) else None})

    def append_log(self, filename, record):
        path = self.scene_log_dir / filename
        try:
            with self.log_lock, path.open('a', encoding='utf-8', errors='backslashreplace') as log:
                log.write(json.dumps(record, ensure_ascii=False) + '\n')
        except OSError:
            logging.getLogger(__name__).warning('无法写入文本模型诊断日志 %s', path)

    def _complete(self, messages, timeout, *, scene_prompt=False):
        if self.check_cancel is not None:
            self.check_cancel()
        body = {'model': self.model, 'messages': messages}
        json_mode = self.json_mode
        if json_mode:
            body['response_format'] = {'type': 'json_object'}
        send = self.scene_limit.send if scene_prompt else request
        try:
            return send(self.url, body, self.key, local=self.local, timeout=timeout), json_mode
        except ProviderError as error:
            if not (json_mode and error.status in {400, 422} and 'response_format' in str(error).lower()):
                raise
            self.json_mode = False
            del body['response_format']
            return send(self.url, body, self.key, local=self.local, timeout=timeout), False

    def ask(self, system, payload, validator, *, timeout=120, identity_batch=None):
        messages = _json_messages(system, payload)
        attempts = IDENTITY_ATTEMPTS if identity_batch is not None else 2
        batch = None
        if self.scene_log_dir is not None and identity_batch is not None:
            batch = {'stage': 'identity_audit', 'batch_id': uuid.uuid4().hex, 'batch_number': identity_batch,
                     'source_ids': list(payload['sources']), 'target_ids': list(payload['named_targets'])}
            if self.log_raw_scene_responses:
                batch['identity_map'] = {
                    code: {k: v for k, v in entry.items() if k in ('name', 'scope', 'self_target')}
                    for field in ('sources', 'named_targets') for code, entry in payload[field].items()}
        elif self.scene_log_dir is not None and 'scenes' in payload:
            batch = {'stage': 'scene_prompts', 'batch_id': uuid.uuid4().hex, 'scene_ids': list(payload['scenes'])}
        for attempt in range(1, attempts + 1):
            response, json_mode = self._complete(messages, timeout)
            parsed = None
            try:
                parsed = _completion_json(response)
                result = validator(parsed)
            except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
                self.record_response(batch, attempt, response, parsed, json_mode, error)
                if attempt == attempts:
                    context = f'角色称谓核对第 {identity_batch} 批，' if identity_batch is not None else ''
                    raise ProviderError(f'{context}文本模型未按要求返回内容（{error}）') from None
                messages[2:] = [{'role': 'user', 'content':
                                 f'Return the complete valid JSON object. Fix these errors from the last attempt: {error}'}]
            else:
                self.record_response(batch, attempt, response, parsed, json_mode)
                return result

    def ask_scene_prompts(self, system, payload, validate_scene, *, timeout=120):
        batch_id = uuid.uuid4().hex
        pending = payload['scenes']
        results = {}
        errors = []
        for attempt in range(1, SCENE_PROMPT_ATTEMPTS + 1):
            current = {**payload, 'scenes': pending}
            if errors:
                current['retry_errors'] = errors
            try:
                response, json_mode = self._complete(_json_messages(system, current), timeout, scene_prompt=True)
            except ProviderError as error:
                raise ScenePromptError(str(error), results, pending, request_failed=True) from None
            parsed = None
            accepted = {}
            errors = []
            try:
                parsed = _completion_json(response)
                prompts = parsed.get('prompts') if isinstance(parsed, dict) else None
                if not isinstance(prompts, dict):
                    raise ValueError('Return a top-level prompts object keyed by scene ID')
            except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
                errors.append(str(error))
            else:
                for scene_id in pending:
                    if scene_id not in prompts:
                        errors.append(f'prompts.{scene_id}: Missing requested scene')
                        continue
                    try:
                        accepted[scene_id] = validate_scene(scene_id, prompts[scene_id])
                    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
                        errors.append(str(error))
            failure = ValueError('\n'.join(errors)) if errors else None
            if self.scene_log_dir is not None:
                batch = {'stage': 'scene_prompts', 'batch_id': batch_id, 'scene_ids': list(pending)}
                self.record_response(batch, attempt, response, parsed, json_mode, failure, accepted=accepted)
            results.update(accepted)
            if failure is None:
                return {scene_id: results[scene_id] for scene_id in payload['scenes']}
            pending = {scene_id: scene for scene_id, scene in pending.items() if scene_id not in accepted}
        raise ScenePromptError(f'文本模型未按要求返回内容（{failure}）', results, pending)


class ComfyAPI:
    def __init__(self, settings):
        self.url = base_url(settings['comfy_url'], local=True)
        workflow = settings.get('workflow')
        if isinstance(workflow, dict) and isinstance(workflow.get('prompt'), dict):
            workflow = workflow['prompt']
        self.workflow = workflow
        if workflow is None:
            return
        if not isinstance(workflow, dict) or not workflow or not all(
                isinstance(node, dict) and isinstance(node.get('class_type'), str)
                and isinstance(node.get('inputs'), dict) for node in workflow.values()):
            raise ValueError('请上传从 ComfyUI 导出的 API 格式工作流 JSON。')
        samplers = [(key, node['inputs']) for key, node in self.workflow.items()
                    if node['class_type'] in {'KSampler', 'KSamplerAdvanced'}]
        if len(samplers) != 1:
            raise ValueError('工作流需要一个 KSampler 或 KSamplerAdvanced。')
        self.sampler, inputs = samplers[0]
        self.prompt_nodes = []
        for field in ('positive', 'negative'):
            link = inputs.get(field)
            if not isinstance(link, list) or len(link) != 2:
                raise ValueError('采样器需要连接独立的正负提示词节点。')
            node_id = str(link[0])
            node = self.workflow.get(node_id, {})
            if node.get('class_type') != 'CLIPTextEncode' or not isinstance(node.get('inputs', {}).get('text'), str):
                raise ValueError('采样器的正负输入请直接连接 CLIPTextEncode。')
            self.prompt_nodes.append(node_id)
        if len(set(self.prompt_nodes)) != 2:
            raise ValueError('工作流需要独立的正负提示词节点。')
        saves = [key for key, node in self.workflow.items() if node['class_type'] == 'SaveImage']
        if len(saves) != 1:
            raise ValueError('工作流需要一个 SaveImage 节点。')
        self.save = saves[0]
        self.seed_field = 'seed' if 'seed' in inputs else 'noise_seed'
        if not isinstance(inputs.get(self.seed_field), int):
            raise ValueError('采样器的种子需要是一个数值。')

    def get(self, route, binary=False):
        return request(self.url + route, local=True, binary=binary, timeout=15)

    def require_workflow(self):
        if self.workflow is None:
            raise ValueError('请在「编辑项目」里上传并保存 ComfyUI API 工作流 JSON，再开始出图。')

    def check(self):
        self.require_workflow()
        self.get('/system_stats')

    def submit(self, candidate, label, *, preview=False):
        self.require_workflow()
        workflow = copy.deepcopy(self.workflow)
        for node, prompt in zip(self.prompt_nodes, (candidate['positive'], candidate['negative'])):
            workflow[node]['inputs']['text'] = prompt
        workflow[self.sampler]['inputs'][self.seed_field] = candidate['seed']
        if preview:
            # Only resize the sampler's own empty latent, never linked dimensions or source images.
            latent = workflow[self.sampler]['inputs'].get('latent_image')
            if isinstance(latent, list) and latent:
                node = workflow.get(str(latent[0]), {})
                inputs = node.get('inputs', {})
                if (node.get('class_type') in {'EmptyFlux2LatentImage', 'EmptySD3LatentImage', 'EmptyLatentImage'}
                        and all(type(inputs.get(k)) is int for k in ('width', 'height'))):
                    inputs.update(width=768, height=1152)
            # PreviewImage writes to ComfyUI's temporary directory only.
            images = workflow[self.save]['inputs']['images']
            workflow[self.save] = {'class_type': 'PreviewImage', 'inputs': {'images': images}}
        else:
            workflow[self.save]['inputs']['filename_prefix'] = label
        submitted = request(self.url + '/prompt', {'prompt': workflow}, local=True, timeout=30)
        if not isinstance(submitted.get('prompt_id'), str):
            raise ProviderError('ComfyUI 没有返回任务编号。')
        return submitted['prompt_id']

    def result(self, prompt_id):
        job = self.get(f'/history/{prompt_id}').get(prompt_id)
        if job is None:
            return None
        status = job.get('status', {})
        if status.get('status_str') == 'error':
            detail = next((entry[1].get('exception_message', '') for entry in status.get('messages', [])
                           if entry[0] == 'execution_error'), '')
            raise ProviderError('ComfyUI 生成失败。' + detail[:600], status=422)
        outputs = job.get('outputs', {})
        queued_prompt = job.get('prompt') or []
        graph = queued_prompt[2] if len(queued_prompt) > 2 and isinstance(queued_prompt[2], dict) else {}
        save_nodes = [key for key, node in graph.items() if node.get('class_type') == 'SaveImage']
        save = save_nodes[0] if len(save_nodes) == 1 else getattr(self, 'save', None)
        if save in outputs:
            images = outputs[save].get('images', [])
        else:
            image_outputs = [row['images'] for row in outputs.values() if row.get('images')]
            images = image_outputs[0] if len(image_outputs) == 1 else []
        if not images:
            raise ProviderError('ComfyUI 已结束任务，SaveImage 没有输出。', status=422)
        image = images[0]
        query = urlencode({key: image[key] for key in ('filename', 'subfolder', 'type')})
        try:
            data = self.get('/view?' + query, binary=True)
        except ProviderError as error:
            if error.status == 404:
                raise ProviderError('ComfyUI 输出图片已不存在。', status=422) from None
            raise
        if data.startswith(b'\x89PNG\r\n\x1a\n'):
            return data, 'image/png'
        if data.startswith(b'\xff\xd8\xff'):
            return data, 'image/jpeg'
        raise ProviderError('SaveImage 返回的文件不是 PNG 或 JPEG。', status=422)

    def release_if_idle(self):
        queue = request(self.url + '/queue', local=True, timeout=5)
        if not isinstance(queue, dict) or any(not isinstance(queue.get(key), list)
                                              for key in ('queue_running', 'queue_pending')):
            raise ProviderError('无法确认绘图队列状态。')
        if queue['queue_running'] or queue['queue_pending']:
            return False
        request(self.url + '/free', {'unload_models': True, 'free_memory': True},
                binary=True, local=True, timeout=5)
        return True

    def pending(self, prompt_id):
        queue = self.get('/queue')
        return any(len(item) > 1 and item[1] == prompt_id
                   for key in ('queue_running', 'queue_pending') for item in queue.get(key, []))

    def cancel(self, prompt_id):
        try:
            result = request(self.url + f'/api/jobs/{quote(prompt_id, safe="")}/cancel',
                             {}, local=True, timeout=5)
        except ProviderError as error:
            if error.status not in {404, 405}:
                raise
            request(self.url + '/queue', {'delete': [prompt_id]}, binary=True, local=True, timeout=5)
        else:
            if isinstance(result, dict) and result.get('cancelled') is True:
                return True
        if self.pending(prompt_id):
            raise ProviderError('ComfyUI 尚未停止这张候选图。')
        return False
