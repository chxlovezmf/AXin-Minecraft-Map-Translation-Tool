"""Machine translation integration for Minecraft Map Translation Tool.

Supports DeepL and OpenAI-compatible engines
(ChatGPT, DeepSeek, 通义千问, etc.).
"""

from typing import Optional
import threading
import re
import os
from pathlib import Path
import json
import time
import hashlib
import secrets
import sqlite3
import tempfile
import shutil
from collections import OrderedDict
from contextlib import closing
from urllib.parse import urlsplit, urlunsplit
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import requests

from format_codes import format_codes, repair_duplicate_prefix
import prompting
import qa
from translation_stats import TranslationStats, failure_kind
from glossary import GlossaryMatcher
from translation_modes import mode_options
from translation_project import Project
from writeback_task import user_task_root
import local_data


BATCH_SIZE = 10
DEFAULT_ENGINE = "OpenAI 兼容"
# Short timeout for blocked regions — fail fast instead of waiting 30s
HTTP_TIMEOUT = 10
OPENAI_TIMEOUT = (6, 45)
OPENAI_MAX_RETRIES = 1
OPENAI_RETRY_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}

ENGINE_WORKERS = {
    "DeepL": 3,
    "OpenAI 兼容": 4,
}

# ── Engine registry ──
ENGINES = {
    "DeepL": {
        "label": "DeepL 翻译",
        "hint": "官方 API；支持批量请求，需 API Key",
        "config_fields": [
            {"key": "api_key", "label": "API Key", "secret": True},
        ],
        "config_url": "https://www.deepl.com/pro-api",
    },
    "OpenAI 兼容": {
        "label": "大模型 / 中转 API",
        "hint": "支持 OpenAI 兼容接口、DeepSeek、通义、CCSwitch 中转等",
        "config_fields": [
            {"key": "api_key", "label": "API Key", "secret": True},
            {"key": "base_url", "label": "接口地址", "placeholder": "https://api.openai.com/v1"},
            {"key": "model", "label": "模型", "placeholder": "gpt-4o-mini"},
        ],
    },
}

# ── Engine configuration persistence ──
# _engine_configs maps engine name -> config dict.
#   - DeepL: one official API configuration.
#   - OpenAI 兼容: {profile_name: {"api_key":..., "base_url":..., "model":...}} (multiple profiles)
# New saves live in user data; the project config is a read-only legacy fallback.
_ui_settings: dict = {}
_engine_configs: dict[str, dict] = {}
_active_openai: Optional[str] = None   # currently selected OpenAI profile name

LEGACY_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
CONFIG_FILE = str(user_task_root().parent / "config.json")


def _load_config():
    """Load engine configs from config.json on startup. Tolerates missing/corrupt files."""
    global _engine_configs, _active_openai, _ui_settings
    data = None
    candidates = [CONFIG_FILE]
    if Path(CONFIG_FILE) == local_data.data_root() / 'config.json':
        candidates.append(str(local_data.legacy_data_root() / 'config.json'))
    candidates.append(LEGACY_CONFIG_FILE)
    for candidate in dict.fromkeys(candidates):
        try:
            with open(candidate, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
                break
        except (json.JSONDecodeError, OSError):
            continue
    if data is None:
        return
    try:
        configs = data.get("configs", {})
        if isinstance(configs, dict):
            _engine_configs = configs
            # Older builds could save one OpenAI-compatible profile as a flat
            # dict. Normalize it once so the profile UI and translator both
            # handle old config files safely.
            legacy = _engine_configs.get("OpenAI 兼容")
            if isinstance(legacy, dict) and "api_key" in legacy:
                _engine_configs["OpenAI 兼容"] = {"default": legacy}
                _active_openai = "default"
        active = data.get("active_openai")
        if isinstance(active, str) and active in _engine_configs.get("OpenAI 兼容", {}):
            _active_openai = active
        ui = data.get("ui")
        if isinstance(ui, dict):
            _ui_settings = ui
    except (json.JSONDecodeError, OSError):
        pass


def _save_config():
    """Atomically save outside the project; retain a previous user config."""
    temporary = None
    try:
        data = {
            "configs": _engine_configs,
            "active_openai": _active_openai,
            "ui": _ui_settings,
        }
        destination = Path(CONFIG_FILE)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                         prefix=".config-", suffix=".tmp", delete=False) as f:
            temporary = Path(f.name)
            json.dump(data, f, ensure_ascii=False, indent=2)
        if destination.is_file():
            shutil.copy2(destination, destination.with_name("config.previous.json"))
        os.replace(temporary, destination)
        return True
    except OSError:
        return False
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def get_ui_settings() -> dict:
    """Return the last-used batch dialog choices (engine/profile/review)."""
    return dict(_ui_settings)


def set_ui_settings(values: dict):
    """Persist last-used UI choices without touching engine credentials."""
    if not isinstance(values, dict):
        return
    _ui_settings.update(values)
    _save_config()


def get_engine_config(engine: str) -> dict:
    """Return the active config dict for an engine (OpenAI 兼容 returns active profile)."""
    if engine not in ENGINES:
        return {}
    if engine == "OpenAI 兼容":
        return get_active_openai()
    return _engine_configs.get(engine, {})


def set_engine_config(engine: str, config: dict):
    """Set a config dict and persist it.

    For OpenAI 兼容, config may carry a "profile" name (defaults to "default");
    the profile becomes active. For other engines the whole dict is replaced.
    """
    global _active_openai
    if engine not in ENGINES:
        raise ValueError("不支持此翻译引擎")
    previous = {key: dict(value) if isinstance(value, dict) else value for key, value in _engine_configs.items()}
    previous_active = _active_openai
    if engine == "OpenAI 兼容":
        profile = config.get("profile") or "default"
        profiles = _engine_configs.setdefault("OpenAI 兼容", {})
        profiles[profile] = {k: v for k, v in config.items() if k != "profile"}
        _active_openai = profile
    else:
        _engine_configs[engine] = config
    if _save_config() is False:
        _engine_configs.clear()
        _engine_configs.update(previous)
        _active_openai = previous_active
        raise OSError("无法保存用户配置，请检查用户数据目录的写入权限")


# ── OpenAI 兼容 multi-profile helpers ──

def get_openai_profiles() -> list[str]:
    return list(_engine_configs.get("OpenAI 兼容", {}).keys())


def get_openai_profile(name: str) -> dict:
    """Return a specific OpenAI profile's config dict (empty if missing)."""
    return dict(_engine_configs.get("OpenAI 兼容", {}).get(name, {}))


def get_active_openai() -> dict:
    profiles = _engine_configs.get("OpenAI 兼容", {})
    if not profiles:
        return {}
    if _active_openai in profiles:
        return profiles[_active_openai]
    # Fall back to first profile if active name is stale
    return profiles[list(profiles.keys())[0]]


def get_active_openai_name() -> Optional[str]:
    """Return the name of the active OpenAI profile, or None if none exist."""
    profiles = _engine_configs.get("OpenAI 兼容", {})
    if _active_openai in profiles:
        return _active_openai
    return list(profiles.keys())[0] if profiles else None


def set_active_openai(profile: str):
    global _active_openai
    profiles = _engine_configs.get("OpenAI 兼容", {})
    if profile in profiles:
        _active_openai = profile
        _save_config()


def add_openai_profile(name: str, config: dict):
    """Add or overwrite an OpenAI profile and make it active."""
    profiles = _engine_configs.setdefault("OpenAI 兼容", {})
    profiles[name] = dict(config)
    global _active_openai
    _active_openai = name
    _save_config()


def delete_openai_profile(name: str):
    """Delete an OpenAI profile; if it was active, fall back to the first remaining."""
    global _active_openai
    profiles = _engine_configs.get("OpenAI 兼容", {})
    if name not in profiles:
        return
    del profiles[name]
    if _active_openai == name:
        remaining = list(profiles.keys())
        _active_openai = remaining[0] if remaining else None
    _save_config()


def is_engine_configured(engine: str) -> bool:
    info = ENGINES.get(engine)
    if not info:
        return False
    if engine == "OpenAI 兼容":
        return bool(get_active_openai())
    cfg = _engine_configs.get(engine, {})
    for field in info.get("config_fields", []):
        if not cfg.get(field["key"]):
            return False
    return True


_load_config()


def normalize_openai_chat_endpoint(base_url: str) -> str:
    """Normalize a provider/relay base URL to an OpenAI chat endpoint.

    Accepted input examples::

        https://api.openai.com/v1
        https://api.deepseek.com
        https://relay.example.com/v1/chat/completions
        http://127.0.0.1:3456

    CCSwitch-style relays and most provider SDKs expose ``/v1`` as the base
    path. Keeping this logic in one place prevents the common double/missing
    ``/v1`` error that otherwise makes a configured API look broken.
    """
    raw = (base_url or "").strip()
    if not raw:
        raw = "https://api.openai.com/v1"
    raw = raw.rstrip("/")

    try:
        parts = urlsplit(raw)
        path = parts.path.rstrip("/")
        lower_path = path.lower()
        if lower_path.endswith("/chat/completions"):
            final_path = path
        elif lower_path.endswith("/responses"):
            # The translator sends Chat Completions payloads. If a user copied
            # a provider's Responses URL, reuse its /v1 prefix instead of
            # producing the invalid /responses/v1/... path.
            final_path = f"{path[:-len('/responses')]}/chat/completions"
        elif re.search(r"/v\d+(?:beta)?$", lower_path):
            final_path = f"{path}/chat/completions"
        else:
            final_path = f"{path}/v1/chat/completions"
        return urlunsplit((parts.scheme, parts.netloc, final_path, parts.query, parts.fragment))
    except ValueError:
        # Preserve a useful deterministic fallback for a malformed value; the
        # request will then fail with a normal network/URL error.
        return f"{raw}/v1/chat/completions"

_http_local = threading.local()


def _get_http_session() -> requests.Session:
    """Return one reusable HTTP session per worker thread."""
    session = getattr(_http_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        })
        _http_local.session = session
    return session


# ── Language registry ──
# code: 内部规范语言码；官方 API 的具体变体由请求层映射。
# label: GUI 显示名
LANGUAGES = {
    "auto":   {"label": "自动检测"},
    "zh-CN":  {"label": "简体中文"},
    "zh-TW":  {"label": "繁体中文"},
    "en":     {"label": "英语"},
    "ja":     {"label": "日语"},
    "ko":     {"label": "韩语"},
    "fr":     {"label": "法语"},
    "de":     {"label": "德语"},
    "es":     {"label": "西班牙语"},
    "ru":     {"label": "俄语"},
    "pt":     {"label": "葡萄牙语"},
    "it":     {"label": "意大利语"},
    "vi":     {"label": "越南语"},
    "th":     {"label": "泰语"},
}


def lang_label(code: str) -> str:
    info = LANGUAGES.get(code)
    return info["label"] if info else code


def lang_code(label: str) -> str:
    for code, info in LANGUAGES.items():
        if info["label"] == label:
            return code
    return label


_HTML_TAG_RE = re.compile(r'<[^>]*>')
_RATE_LIMIT_HINTS = (
    "MYMEMORY WARNING",
    "YOU USED ALL AVAILABLE FREE",
    "TOO MANY REQUESTS",
    "API RATE LIMIT",
)

# These tokens are part of Minecraft/map data rather than natural language.
# They are temporarily replaced before sending text to a model and restored
# only when every marker is present in the response.
_PROTECTED_TOKEN_RE = re.compile(
    r"§[0-9A-FK-ORa-fk-or]"
    r"|@[pares]\[[^\]\r\n]+\]"
    r"|\$\{[^{}\r\n]+\}"
    r"|\{\{[^{}\r\n]+\}\}"
    r"|(?<!\w)\{[A-Za-z_][\w.-]*\}"
    r"|%(?:\d+\$)?[sdif]"
    r"|\\[nrt]"
    r"|\b(?:minecraft|custom):[A-Za-z0-9_./-]+\b"
)

_TYPE_HINTS = {
    "sign": "这是同一块告示牌的完整文字，多行内容用换行分隔；请结合上下文翻译，保留换行，不要逐词拆译。",
    "entity_name": "这是实体显示名称，只翻译显示给玩家看的名称。",
    "command": "这是从命令中提取出的玩家可见消息，只翻译消息内容，不要输出命令语法。",
    "book": "这是书页内容，保留段落和换行，不要删减信息。",
    "scoreboard": "这是计分板显示文本，保持简短。",
    "level_name": "这是世界名称，保持简短自然。",
}

_last_translation_error = ""
_translation_error_local = threading.local()
_translation_cache = OrderedDict()
_translation_cache_lock = threading.Lock()
_CACHE_LIMIT = 5000
_CACHE_PATH = os.path.join(os.path.dirname(__file__), '.codex-tmp', 'translation-cache.sqlite3')
_LEGACY_CACHE_PATH = _CACHE_PATH
_disk_cache_lock = threading.Lock()


def _cache_snapshot(map_path=None):
    result = {}
    paths = [_CACHE_PATH] if _CACHE_PATH != _LEGACY_CACHE_PATH else local_data.cache_paths(map_path)
    for candidate in paths:
        try:
            path = local_data._checked(candidate)
            if path.is_file():
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    result.update(db.execute("SELECT key, value FROM translations"))
        except (OSError, ValueError, sqlite3.Error):
            continue
    return result


def _cache_session(map_path=None, *, writable=False):
    isolated = _CACHE_PATH != _LEGACY_CACHE_PATH
    path = Path(_CACHE_PATH) if isolated else local_data.cache_scope(map_path) / 'cache.sqlite3'
    disabled = False
    if writable and not isolated:
        try:
            local_data.prepare_cache_scope(map_path)
        except (OSError, ValueError):
            disabled = True  # Invalid/unavailable cache must not block translation.
    return dict(values=_cache_snapshot(map_path), writes={}, path=path,
                namespace=None if isolated else str(path.resolve()), map_path=map_path, write_disabled=disabled)


def _memory_cache_key(key):
    session = getattr(_translation_error_local, 'cache_session', None) or {}
    namespace = session.get('namespace')
    return (namespace,) + key if namespace else key


def clear_memory_cache(scope=None):
    with _translation_cache_lock:
        if scope is None:
            _translation_cache.clear()
        else:
            namespace = str((Path(scope) / 'cache.sqlite3').resolve())
            for key in list(_translation_cache):
                if key[0] == namespace:
                    del _translation_cache[key]


def _flush_cache(session):
    if not session["writes"] or session.get('write_disabled'):
        return
    try:
        with _disk_cache_lock:
            path = session.get('path', _CACHE_PATH)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path, timeout=2)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS translations (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.executemany("INSERT OR REPLACE INTO translations VALUES (?, ?)", session["writes"].items())
    except (OSError, sqlite3.Error):
        pass


def _disk_cache(key, value=None):
    """Best-effort local cache; never persist provider credentials."""
    digest = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()
    session = getattr(_translation_error_local, "cache_session", None)
    if session is not None:
        if value is None:
            return session["values"].get(digest)
        session["writes"][digest] = value
        return None
    if _CACHE_PATH == _LEGACY_CACHE_PATH:
        session = _cache_session(writable=value is not None)
        if value is None:
            return session['values'].get(digest)
        session['writes'][digest] = value
        _flush_cache(session)
        return None
    try:
        with _disk_cache_lock:
            os.makedirs(os.path.dirname(_CACHE_PATH), exist_ok=True)
            with closing(sqlite3.connect(_CACHE_PATH, timeout=2)) as connection, connection:
                connection.execute('CREATE TABLE IF NOT EXISTS translations (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                if value is None:
                    row = connection.execute('SELECT value FROM translations WHERE key=?', (digest,)).fetchone()
                    return row[0] if row else None
                connection.execute('INSERT OR REPLACE INTO translations VALUES (?, ?)', (digest, value))
    except (OSError, sqlite3.Error):
        # An unavailable cache must not prevent translation.
        return None


def _translation_cancelled():
    check = getattr(_translation_error_local, "cancel_check", None)
    return bool(check and check())


def get_last_translation_error() -> str:
    """Return a credential-free diagnostic for the translation run."""
    return _last_translation_error


def _set_translation_error(message: str):
    global _last_translation_error
    _last_translation_error = message
    _translation_error_local.message = message


def _protect_translation_tokens(text: str) -> tuple[str, list[str]]:
    tokens: list[str] = []

    def replace(match):
        tokens.append(match.group(0))
        return f"__MC_KEEP_{len(tokens) - 1}__"

    return _PROTECTED_TOKEN_RE.sub(replace, text), tokens


def _restore_translation_tokens(text: Optional[str], tokens: list[str]) -> Optional[str]:
    if text is None:
        return None
    restored = text
    for index, token in enumerate(tokens):
        marker = f"__MC_KEEP_{index}__"
        if restored.count(marker) != 1:
            _set_translation_error("译文丢失或重复格式占位符，已拒绝写入")
            return None
        restored = restored.replace(marker, token)
    if re.search(r"__MC_KEEP_\d+__", restored):
        return None
    expected = [code for token in tokens for code in format_codes(token)]
    if format_codes(restored) != expected:
        _set_translation_error('译文新增、丢失或改变格式码，已拒绝写入')
        return None
    return restored


def _sanitize_translation(result: Optional[str]) -> Optional[str]:
    """Clean translation output before it's written into the map.

    Upstream responses may contain HTML markup or rate-limit banners in a
    "successful" response body. Strip response markup and normalize whitespace,
    and treat rate-limit spam as a failure (None).
    """
    if not result:
        return result
    cleaned = re.sub(r"<think>.*?</think>", "", result, flags=re.DOTALL | re.IGNORECASE)
    if "<think>" in cleaned.lower():
        _set_translation_error("模型只返回了未结束的思考段，没有完整译文")
        return None
    cleaned = _HTML_TAG_RE.sub('', cleaned)
    # Keep intentional line breaks in books and command messages. Only
    # normalize platform-specific newline bytes and trim the outer padding.
    cleaned = cleaned.replace('\r\n', '\n').replace('\r', '\n').strip()
    if not cleaned:
        return None
    if any(hint in cleaned.upper() for hint in _RATE_LIMIT_HINTS):
        return None
    return cleaned


def _language_description(code: str, role: str) -> str:
    if code == "auto":
        return "自动检测到的原语言" if role == "source" else "自动检测"
    return f"{lang_label(code)} ({code})"


def _language_prompt(source, target):
    return (f"原文语言：{_language_description(source, 'source')}\n"
            f"目标语言：{_language_description(target, 'target')}\n")


DEEPL_FREE_URL = "https://api-free.deepl.com/v2/translate"
DEEPL_PRO_URL = "https://api.deepl.com/v2/translate"


def deepl_endpoint(config=None):
    config = config or {}
    key = config.get("api_key", "")
    key = key if isinstance(key, str) else ""
    # Retain old paid-key routing when no explicit endpoint was saved.
    legacy = DEEPL_PRO_URL if key and not key.endswith(":fx") else DEEPL_FREE_URL
    raw = (config.get("base_url") or legacy).strip().rstrip("/")
    parts = urlsplit(raw)
    if (parts.scheme != "https" or parts.hostname not in ("api-free.deepl.com", "api.deepl.com")
            or parts.username or parts.password or parts.port not in (None, 443)
            or parts.query or parts.fragment or parts.path not in ("", "/v2", "/v2/translate")):
        raise ValueError("DeepL 地址须为官方 API Free/Developer 或 API Pro 的 HTTPS 地址")
    return f"https://{parts.hostname}/v2/translate"


def _deepl_error(response, key):
    status = response.status_code
    reasons = {400: "请求参数无效，请检查源语言和目标语言",
               403: "认证失败；检查密钥权限以及 API Free/Developer、Pro 地址是否匹配",
               404: "接口地址不存在", 413: "请求超过 128 KiB，请缩小批次或文本长度",
               414: "请求地址过长", 429: "请求过于频繁，请稍后再试",
               456: "字符额度、账户费用上限或密钥额度已用尽",
               500: "服务暂时异常，请稍后再试", 503: "服务暂时不可用",
               504: "服务响应超时", 529: "服务限流，请稍后再试"}
    reason = reasons.get(status, "接口重定向已拒绝" if 300 <= status < 400 else "接口请求失败")
    try:
        data = response.json()
        error = data.get("error") if isinstance(data, dict) else None
        message = data.get("message") or (error.get("message") if isinstance(error, dict) else None) if isinstance(data, dict) else None
        if isinstance(message, str):
            if key:
                message = re.sub(re.escape(key), "[已隐藏密钥]", message, flags=re.IGNORECASE)
            message = re.sub(r"[A-Za-z0-9_:-]{20,}", "[已隐藏标识]", message)
            reason += "；" + message.replace("\n", " ")[:180]
    except (ValueError, TypeError):
        pass
    return f"DeepL HTTP {status}：{reason}"


def _retry_delay(attempt, retry_after=None):
    """Shared exponential schedule; DeepL additionally honors Retry-After."""
    delay = 0.8 * (2 ** attempt)
    if retry_after is not None:
        try:
            requested = float(retry_after)
        except (TypeError, ValueError):
            from email.utils import parsedate_to_datetime
            try:
                requested = parsedate_to_datetime(str(retry_after)).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                requested = 0
        if requested > 30:
            return None  # Never retry earlier than a long server-requested wait.
        delay = max(delay, requested)
    return min(30, delay)


def _wait_for_retry(delay):
    end = time.monotonic() + delay
    while time.monotonic() < end:
        if _translation_cancelled():
            return False
        time.sleep(min(0.1, max(0, end - time.monotonic())))
    return not _translation_cancelled()


class _DeepLPolicy:
    """One batch run shares pacing, rate-limit cooldown and terminal stop."""
    def __init__(self):
        self.lock = threading.Lock()
        self.next_request = 0.0
        self.fatal = threading.Event()
        self.error = ""

    def defer(self, delay):
        with self.lock:
            self.next_request = max(self.next_request, time.monotonic() + delay)

    def wait_turn(self):
        while not self.fatal.is_set() and not _translation_cancelled():
            with self.lock:
                delay = self.next_request - time.monotonic()
                if delay <= 0:
                    self.next_request = time.monotonic() + 0.15
                    return True
            if not _wait_for_retry(delay):
                return False
        return False


def _deepl_request(method, endpoint, key, *, payload=None, retries=0, metrics=None, policy=None, metadata=None, respect_cancel=True):
    """Retry transport failures only; a successful HTTP body is never replayed."""
    retry_statuses = {429, 500, 502, 503, 504, 529}
    for attempt in range(retries + 1):
        if (respect_cancel and _translation_cancelled()) or (policy is not None and not policy.wait_turn()):
            if policy is not None and policy.error:
                _set_translation_error(policy.error)
            return None
        record = dict(provider='DeepL', items=len((payload or {}).get('text', [])),
                      attempt=attempt + 1, status='sent', started_at=time.time())
        started = time.monotonic()
        if metrics is not None:
            metrics.add(requests=1, retries=int(attempt > 0))
            with metrics.lock:
                metrics.requests.append(record)
        if metadata is not None:
            metadata['record'] = record
        response = None
        delay = None
        try:
            session = _get_http_session()
            kwargs = dict(headers={'Authorization': f'DeepL-Auth-Key {key}'},
                          timeout=HTTP_TIMEOUT, allow_redirects=False)
            if payload is not None:
                kwargs['json'] = payload
            response = getattr(session, method)(endpoint, **kwargs)
            status = response.status_code
            record['status'] = status
            headers = getattr(response, 'headers', {})
            headers = headers if isinstance(headers, (dict, requests.structures.CaseInsensitiveDict)) else {}
            trace = headers.get('X-Trace-ID')
            if isinstance(trace, str) and key not in trace:
                record['trace_id'] = re.sub(r'[^A-Za-z0-9_.:-]', '', trace)[:120]
            if status == 200:
                return response
            message = _deepl_error(response, key)
            record['error'] = message
            _set_translation_error(message)
            if status not in retry_statuses:
                if policy is not None:
                    policy.error = getattr(_translation_error_local, 'message', '')
                    policy.fatal.set()
                return response
            delay = _retry_delay(attempt, headers.get('Retry-After'))
        except requests.RequestException as exc:
            record.update(status='network_error', error_type=type(exc).__name__)
            _set_translation_error(f'DeepL 网络请求失败（{type(exc).__name__}），检查网络通道和接口地址')
            # Misconfigured proxy/certificate/address requires intervention.
            transient = isinstance(exc, (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError)) and not isinstance(exc, (requests.exceptions.ProxyError, requests.exceptions.SSLError))
            if not transient:
                if policy is not None:
                    policy.error = getattr(_translation_error_local, 'message', '')
                    policy.fatal.set()
                return None
            record['delivery_uncertain'] = not isinstance(exc, requests.ConnectTimeout)
            delay = _retry_delay(attempt)
        finally:
            record.update(finished_at=time.time(), elapsed_seconds=round(time.monotonic()-started, 3))
        if attempt >= retries or delay is None:
            return response
        if response is not None:
            response.close()
        # Small jitter prevents all workers retrying at precisely the same time.
        delay += secrets.randbelow(201) / 1000
        record['retry_delay_seconds'] = delay
        if policy is not None:
            policy.defer(delay)
        if not _wait_for_retry(delay):
            return None
    return None


def _deepl_translate_batch(texts, source, target, config=None, *, metadata=None, retries=0):
    """Official request; UI connection test keeps its one-request behavior."""
    cfg = dict(config if config is not None else get_engine_config('DeepL'))
    raw_key = cfg.get('api_key', '')
    key = raw_key.strip() if isinstance(raw_key, str) else ''
    details = metadata if metadata is not None else {}
    metrics = getattr(_translation_error_local, 'metrics', None)
    try:
        if not key or any(char.isspace() for char in key):
            raise ValueError('DeepL 未配置有效 API Key，密钥不能包含空白或换行')
        endpoint = deepl_endpoint(cfg)
        variants = {'zh-CN': 'ZH-HANS', 'zh-TW': 'ZH-HANT', 'en': 'EN-US', 'pt': 'PT-PT'}
        payload = dict(text=texts, target_lang=variants.get(target, target.upper()), show_billed_characters=True)
        if source != 'auto':
            payload['source_lang'] = 'ZH' if source in ('zh-CN','zh-TW') else source.upper()
        if len(json.dumps(payload, ensure_ascii=False).encode('utf8')) > 128*1024:
            raise ValueError('DeepL 请求超过 128 KiB，未发送；请缩小批次或文本长度')
        response = _deepl_request('post', endpoint, key, payload=payload, retries=retries,
            metrics=metrics, policy=getattr(_translation_error_local,'deepl_policy',None) if retries else None,
            metadata=details)
        if response is None:
            return [None] * len(texts)
        with response:
            if response.status_code != 200:
                return [None] * len(texts)
            data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get('translations'), list):
            raise ValueError('DeepL 响应不是有效的 translations 数组')
        rows = data['translations']
        counts = [row.get('billed_characters') if isinstance(row,dict) else None for row in rows]
        billed = sum(counts) if len(rows)==len(texts) and all(type(n) is int and n>=0 for n in counts) else None
        details['billed_characters'] = billed
        if metrics is not None:
            metrics.deepl_response(billed)
            details['record']['billed_characters'] = billed
        if len(rows)!=len(texts) or any(not isinstance(row,dict) or not isinstance(row.get('text'),str) or not row['text'].strip() for row in rows):
            raise ValueError('DeepL 返回的译文条数或文本格式不正确')
        if any(key in row['text'] for row in rows):
            raise ValueError('DeepL 响应包含密钥内容，已拒绝该响应')
        _set_translation_error('')
        return [row['text'] for row in rows]
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        message = str(exc) if isinstance(exc,ValueError) else f'DeepL 响应处理失败（{type(exc).__name__}）'
        _set_translation_error(message.replace(key,'[已隐藏密钥]') if key else message)
    return [None] * len(texts)


def get_deepl_usage(config=None):
    """Explicit, single GET /v2/usage; never translates or saves credentials."""
    cfg = dict(config if config is not None else get_engine_config('DeepL'))
    key = cfg.get('api_key', '')
    try:
        if not isinstance(key,str) or not key.strip() or any(c.isspace() for c in key):
            raise ValueError('请填写有效 DeepL 密钥')
        endpoint = deepl_endpoint(cfg).rsplit('/',1)[0] + '/usage'
        response = _deepl_request('get',endpoint,key,respect_cancel=False)
        if response is None:
            return None, get_last_translation_error()
        with response:
            if response.status_code != 200:
                return None, _deepl_error(response,key)
            data = response.json()
        count, limit = data.get('character_count'), data.get('character_limit')
        if type(count) is not int or type(limit) is not int or min(count,limit)<0:
            raise ValueError('DeepL 未返回有效的字符用量和额度')
        result = dict(used=count,limit=limit,remaining=max(0,limit-count))
        key_used,key_limit = data.get('api_key_character_count'),data.get('api_key_character_limit')
        if type(key_used) is int and type(key_limit) is int and min(key_used,key_limit)>=0:
            result['key_remaining'] = max(0,key_limit-key_used)
        return result, ''
    except (ValueError, TypeError, AttributeError, requests.RequestException):
        return None, '额度查询失败，请检查 DeepL 配置和网络通道'


def test_deepl_connection(config=None):
    """Explicit UI action only: one EN -> ZH-HANS request with five characters."""
    details = {}
    value = _deepl_translate_batch(["Hello"], "en", "zh-CN", config, metadata=details)[0]
    if value is None:
        return False, getattr(_translation_error_local, "message", "") or "DeepL 未返回有效译文"
    if not re.search(r"[\u4e00-\u9fff]", value):
        return False, "接口已响应，但未得到中文译文；请核对服务、语言及账户权限"
    count = details.get("billed_characters")
    billed = str(count) if count is not None else "未知（接口未返回）"
    return True, f"连接成功：{value[:60]}；本次计费字符：{billed}"


def _openai_system_prompt(project=None, *, target="zh-CN", texts=(), matcher=None) -> str:
    if project is not None:
        return prompting.system_prompt(project, target=target, texts=texts, matcher=matcher)
    return (
        "You are a careful Minecraft map localization translator. "
        "Translate only player-visible natural-language text. "
        "Never invent, summarize, explain, or add quotation marks. "
        "Preserve Minecraft formatting codes, placeholders, selectors, resource IDs, "
        "escape sequences, numbers, and line breaks exactly when they are marked."
    )


def _openai_translate(
    text: str, source='en', target='zh-CN', text_type: Optional[str] = None,
    project=None,
) -> Optional[str]:
    """Translate one text via OpenAI-compatible API using requests."""
    protected_text, tokens = _protect_translation_tokens(text)
    hint = _TYPE_HINTS.get(text_type or "", "")
    prompt = (
        _language_prompt(source, target) +
        f"{hint}\n"
        "只返回译文本身，不要解释。所有 __MC_KEEP_n__ 标记必须原样保留。\n\n"
        f"原文：{protected_text}"
    )
    result = _openai_chat_completion([
        {"role": "system", "content": _openai_system_prompt(project, target=target, texts=(text,))},
        {"role": "user", "content": prompt},
    ])
    return _restore_translation_tokens(result, tokens)


def _openai_chat_completion(
    messages: list[dict], config: Optional[dict] = None
) -> Optional[str]:
    """Call an OpenAI-compatible chat endpoint with bounded HTTP retries."""
    cfg = config or getattr(_translation_error_local, "profile", None) or get_active_openai()
    api_key = cfg.get("api_key", "")
    endpoint = normalize_openai_chat_endpoint(
        cfg.get("base_url", "https://api.openai.com/v1")
    )
    model = cfg.get("model", "gpt-4o-mini")
    if not api_key:
        _set_translation_error("未配置 API Key")
        return None

    payload = {
        "model": model,
        "messages": messages,
    }
    thinking = getattr(_translation_error_local, "thinking", None)
    if getattr(_translation_error_local, "low_cost", False):
        thinking = "disabled"
    if thinking and urlsplit(endpoint).hostname == "api.deepseek.com":
        payload["thinking"] = {"type": thinking}

    for attempt in range(OPENAI_MAX_RETRIES + 1):
        if _translation_cancelled():
            _set_translation_error("翻译已取消，未发送后续请求")
            return None
        metrics = getattr(_translation_error_local, "metrics", None)
        request_started = time.monotonic()
        record = dict(attempt=attempt + 1, status="sent",
                      started_at=time.time(),
                      items=getattr(_translation_error_local, "items", 0),
                      phase=getattr(_translation_error_local, "phase", "draft"))
        prompt_characters = sum(len(m["content"]) for m in messages)
        user_prompt = messages[-1]["content"] if messages else ""
        marker = "原文 / 初翻稿：\n" if record["phase"] == "review" else "待译条目：\n"
        record["prompt_characters"] = prompt_characters
        record["payload_characters"] = len(user_prompt.split(marker, 1)[1]) if marker in user_prompt else prompt_characters
        if metrics is not None:
            metrics.add(requests=1, retries=int(attempt > 0),
                        prompt_characters=prompt_characters)
            with metrics.lock:
                metrics.requests.append(record)
        try:
            resp = requests.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=OPENAI_TIMEOUT,
            )
        except requests.RequestException as exc:
            record["elapsed_seconds"] = time.monotonic() - request_started
            record["finished_at"] = record["started_at"] + record["elapsed_seconds"]
            record["status"] = "network_error"
            # A refused proxy or unavailable route should fail fast rather than
            # repeatedly waiting for the same unreachable network path.
            _set_translation_error(f"网络请求失败（{type(exc).__name__}）：检查网络通道、代理及接口地址")
            return None

        try:
            record["status"] = resp.status_code
            if resp.status_code in OPENAI_RETRY_STATUS_CODES:
                if attempt < OPENAI_MAX_RETRIES:
                    time.sleep(_retry_delay(attempt))
                    continue
                _set_translation_error(f"接口返回 HTTP {resp.status_code}")
                return None
            if resp.status_code >= 400:
                _set_translation_error(f"接口返回 HTTP {resp.status_code}")
                return None
            data = resp.json()
            if metrics is not None:
                metrics.response(data)
                record["usage"] = data.get("usage")
            content = data["choices"][0]["message"]["content"]
            if isinstance(content, str):
                _set_translation_error("")
                return re.sub(r"^\s*<think>.*?</think>\s*", "", content, flags=re.DOTALL | re.IGNORECASE)
            if isinstance(content, list):
                parts = [
                    part.get("text", "") for part in content
                    if isinstance(part, dict) and isinstance(part.get("text", ""), str)
                ]
                joined = "".join(parts)
                if joined:
                    _set_translation_error("")
                    return re.sub(r"^\s*<think>.*?</think>\s*", "", joined, flags=re.DOTALL | re.IGNORECASE)
            _set_translation_error("接口返回的 content 不是文本")
            return None
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            _set_translation_error(f"接口响应格式异常: {exc}")
            return None
        finally:
            record["elapsed_seconds"] = time.monotonic() - request_started
            record["finished_at"] = record["started_at"] + record["elapsed_seconds"]
            resp.close()

    return None


def test_openai_connection(config: Optional[dict] = None) -> tuple[bool, str]:
    """Make one short, non-translation request to validate a provider profile."""
    cfg = dict(config or get_active_openai())
    if not cfg.get("api_key"):
        return False, "未填写 API Key"
    if not cfg.get("model"):
        return False, "未填写模型名称"
    response = _openai_chat_completion([
        {"role": "system", "content": "Reply with exactly OK."},
        {"role": "user", "content": "Connection test. Reply with OK."},
    ], config=cfg)
    if response is None:
        return False, get_last_translation_error() or "接口没有返回有效内容"
    return True, "连接成功"


class _TranslationIDError(ValueError):
    """A response array cannot be matched to the requested items."""


def _response_object(pairs):
    result = {}
    for key, value in pairs:
        if key == "id" and key in result:
            raise _TranslationIDError("模型回包含重复的条目 ID 字段")
        result[key] = value
    return result


def _parse_translation_list(content: Optional[str], expected: int) -> Optional[list[Optional[str]]]:
    """Return translations ordered by the requested integer IDs."""
    if not content:
        return None

    raw = content.strip()
    if raw.startswith("```") and raw.endswith("```"):
        lines = raw.splitlines()
        raw = "\n".join(lines[1:-1])
    try:
        payload = json.loads(raw, object_pairs_hook=_response_object)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, dict):
        payload = payload.get("translations")
    if not isinstance(payload, list):
        return None

    by_id = {}
    for item in payload:
        item_id = item.get("id") if isinstance(item, dict) else None
        if type(item_id) is not int or not 1 <= item_id <= expected:
            raise _TranslationIDError("模型回包含未知或无效的条目 ID")
        if item_id in by_id:
            raise _TranslationIDError("模型回包含重复的条目 ID")
        by_id[item_id] = item.get("translation", item.get("text"))
    if len(by_id) != expected:
        raise _TranslationIDError("模型回包缺少条目 ID")
    return [_sanitize_translation(value) if isinstance(value, str) else None
            for value in (by_id[item_id] for item_id in range(1, expected + 1))]


def _openai_translate_batch(
    texts: list[str], source='en', target='zh-CN',
    text_types: Optional[list[str]] = None,
    project=None, contexts=None, *, matcher=None,
) -> Optional[list[Optional[str]]]:
    """Translate a chunk in one OpenAI-compatible request."""
    text_types = text_types or [None] * len(texts)
    protected_texts = []
    token_sets = []
    for text in texts:
        protected, tokens = _protect_translation_tokens(text)
        protected_texts.append(protected)
        token_sets.append(tokens)

    if project is not None:
        prompt = prompting.batch_user_prompt(protected_texts, text_types, contexts, project)
    else:
        hints = sorted({
            _TYPE_HINTS.get(kind, "") for kind in text_types if kind in _TYPE_HINTS
        })
        hint_text = "\n".join(hints)
        items = [{"id": index, "text": text} for index, text in enumerate(protected_texts, 1)]
        prompt = (
            f"{hint_text}\n"
            f"翻译下面 {len(texts)} 条文本。只返回 JSON 数组，元素包含 id 和 translation。"
            "每个输入 id 原样返回一次，不要添加说明或 Markdown。"
            "所有 __MC_KEEP_n__ 标记必须在对应字符串中原样保留。\n\n"
            f"输入 JSON 数组：\n{json.dumps(items, ensure_ascii=False)}"
        )

    prompt_texts = [*texts, *(c.get("speaker", "") for c in contexts or [])]
    content = _openai_chat_completion([
        {"role": "system", "content": _openai_system_prompt(project, target=target,
                                                           texts=prompt_texts, matcher=matcher)},
        {"role": "user", "content": _language_prompt(source, target) + prompt},
    ])
    parsed = _parse_translation_list(content, len(texts))
    if parsed is None:
        if content:
            _set_translation_error("模型返回的译文不是有效 JSON 数组，或条数与输入不一致；请换模型或缩短批次")
        return None
    restored = [
        _restore_translation_tokens(value, tokens)
        for value, tokens in zip(parsed, token_sets)
    ]
    if any(value is None for value in restored):
        _set_translation_error("模型丢失或改写了 Minecraft 格式占位符，已拒绝该译文以保护地图")
    return restored


def _openai_review_batch(originals, drafts, text_types, contexts, project, *, source, target, matcher=None):
    """Second pass: ask the same model to fix consistency/layout problems."""
    protected_drafts = [_protect_translation_tokens(draft or "") for draft in drafts]
    prompt = prompting.review_user_prompt(originals, [text for text, _ in protected_drafts],
                                          text_types, contexts, project)
    content = _openai_chat_completion([
        {"role": "system", "content": _openai_system_prompt(
            project, target=target, texts=[*originals, *(c.get("speaker", "") for c in contexts or [])],
            matcher=matcher) + "\n\n你现在以审校身份工作。"},
        {"role": "user", "content": _language_prompt(source, target) + prompt},
    ])
    try:
        parsed = _parse_translation_list(content, len(originals))
    except _TranslationIDError:
        return None  # Keep every verified draft when IDs cannot be matched.
    if parsed is None:
        return None
    revised = []
    for value, draft, (_, tokens) in zip(parsed, drafts, protected_drafts, strict=True):
        restored = _restore_translation_tokens(value, tokens) if draft and value else None
        # Comparing the restored sequence also catches extra raw tokens and
        # reordered markers that would change formatting or variable order.
        revised.append(restored if restored and _PROTECTED_TOKEN_RE.findall(restored) == tokens else None)
    return revised


# ── Single text translate ──

def translate_text(
    text: str, source='en', target='zh-CN', engine=DEFAULT_ENGINE,
    text_type: Optional[str] = None, project=None,
) -> Optional[str]:
    if not text or not text.strip():
        return text

    if engine == "OpenAI 兼容":
        result = _openai_translate(text, source, target, text_type, project=project)
    elif engine == "DeepL":
        protected, tokens = _protect_translation_tokens(text)
        result = _restore_translation_tokens(_deepl_translate_batch([protected], source, target, retries=3)[0], tokens)
    else:
        _set_translation_error("未知翻译引擎；请在批量翻译窗口重新选择")
        return None
    return _sanitize_translation(result)


# ── Batch translate ──

def _prepare_translation(texts, source="en", target="zh-CN", engine=DEFAULT_ENGINE,
                         text_types=None, contexts=None, project=None, review=False,
                         review_only_issues=False, low_cost=False, ignore_cache=False,
                         cancel_event=None, mode=None, _profile=None, _reuse=None):
    total = len(texts)
    metrics = TranslationStats(total, engine=engine)
    if text_types is None:
        text_types = [None] * total
    elif len(text_types) != total:
        raise ValueError("text_types 必须与 texts 长度一致")

    if contexts is None:
        contexts = [{} for _ in range(total)]
    elif len(contexts) != total:
        raise ValueError("contexts 必须与 texts 长度一致")

    _set_translation_error("")
    if engine not in ENGINES:
        raise ValueError("未知翻译引擎")
    if mode is not None:
        low_cost = False  # Presets override legacy switches, without provider errors.
    if low_cost:
        endpoint = normalize_openai_chat_endpoint(get_active_openai().get("base_url", ""))
        if engine != "OpenAI 兼容" or urlsplit(endpoint).hostname != "api.deepseek.com":
            raise ValueError("低成本模式目前仅验证 DeepSeek 官方接口兼容")

    if mode is not None:
        options = mode_options(mode)
        review, review_only_issues = options["review"], options["review_only_issues"]
        if engine == "OpenAI 兼容" and project is None:
            project = Project()
    use_context = project is not None and engine == "OpenAI 兼容"
    review = bool(review and use_context)
    matcher = GlossaryMatcher(project) if project is not None else None

    def context_signature(context) -> str:
        if not use_context or not context:
            return ""
        semantic = {k: v for k, v in context.items() if k in ("speaker", "neighbors") and v}
        return json.dumps(semantic, ensure_ascii=False, sort_keys=True, default=str) if semantic else ""

    unique = {}
    context_by_key = {}
    for idx, text in enumerate(texts):
        key = (text, text_types[idx], context_signature(contexts[idx]))
        unique.setdefault(key, []).append(idx)
        context_by_key.setdefault(key, {k: v for k, v in (contexts[idx] or {}).items()
                                       if k in ("speaker", "neighbors") and v})
    metrics.data["unique"] = len(unique)

    profile = _profile if _profile is not None else (get_active_openai() if engine == "OpenAI 兼容" else get_engine_config(engine))
    # Include provider/model/config without storing plaintext credentials in cache keys.
    cache_profile = {k: v for k, v in profile.items() if k != "pricing"}
    if engine == "DeepL" and cache_profile.get("base_url"):
        previous_profile = {k: v for k, v in cache_profile.items() if k != "base_url"}
        if deepl_endpoint(cache_profile) == deepl_endpoint(previous_profile):
            cache_profile.pop("base_url")  # Explicitly saving the same URL reuses old cache keys.
    profile_id = hashlib.sha256(json.dumps(cache_profile, sort_keys=True).encode()).hexdigest()
    prompt_source = project if use_context else None
    project_digest = project.digest() if project is not None else ""
    prompt_version = hashlib.sha256(
        (_openai_system_prompt(prompt_source, target=target) + json.dumps(_TYPE_HINTS, sort_keys=True)).encode()
    ).hexdigest()
    cache_version = 'v5' if project is not None else 'v4'
    cache_prefix = (cache_version, prompt_version, project_digest, engine, profile_id,
                    source, target, 'review' if review else 'draft')
    old_prefix = cache_prefix
    if review_only_issues or low_cost:
        cache_prefix = cache_prefix + ("issues" if review_only_issues else "all", bool(low_cost))

    if mode is not None:
        cache_prefix = old_prefix + ("mode", mode)
    results: list[Optional[str]] = [None] * total
    done = 0
    errors = []
    pending = []
    for key, indices in unique.items():
        if cancel_event is not None and cancel_event.is_set():
            for reused_key, value in (_reuse or {}).items():
                for idx in unique.get(reused_key, []):
                    if not results[idx]:
                        results[idx] = value
                        done += 1
                        metrics.add(local_cache_positions=1)
            break
        if source != "auto" and source == target:
            for idx in indices:
                results[idx] = key[0]
            done += len(indices)
            metrics.add(identity_positions=len(indices))
            continue
        with _translation_cache_lock:
            cached = (_reuse or {}).get(key) or (None if ignore_cache else _translation_cache.get(_memory_cache_key(cache_prefix + key)))
        if not cached and not ignore_cache:
            cached = _disk_cache(cache_prefix + key)
            if not cached and (review_only_issues or low_cost or mode is not None):
                cached = _disk_cache(old_prefix + key)
            if not cached:
                for idx in indices:
                    old_context = json.dumps(contexts[idx], ensure_ascii=False, sort_keys=True, default=str) if use_context and contexts[idx] else ""
                    old_key = (texts[idx], text_types[idx], old_context)
                    if old_key != key:
                        cached = _disk_cache(old_prefix + old_key)
                        if cached:
                            break
        if cached:
            # Old cache remains byte-for-byte intact; repair only a provable
            # extra prefix in memory and never bill for repairing it.
            fixed = repair_duplicate_prefix(key[0], cached)
            if fixed is not None:
                cached = fixed
                metrics.add(local_format_repairs=len(indices))
            elif format_codes(key[0]) != format_codes(cached):
                errors.append('缓存译文格式码不一致，请本地校对；未重新请求 API')
                cached = None
                for idx in indices:
                    metrics.failures[idx] = 'format'
            for idx in indices:
                results[idx] = cached
            done += len(indices)
            metrics.add(local_cache_positions=len(indices) if cached else 0)
        else:
            pending.append(key)
    return dict(texts=texts, text_types=text_types, contexts=contexts, project=project,
                source=source, target=target, engine=engine, mode=mode,
                review=review, review_only_issues=review_only_issues, low_cost=low_cost,
                unique=unique, pending=pending, results=results, done=done, errors=errors,
                context_by_key=context_by_key, cache_prefix=cache_prefix,
                prompt_source=prompt_source, matcher=matcher, metrics=metrics, profile=profile)


def prepare_translation(texts, **options):
    """Read-only exact preview of batch deduplication and cache lookup; no API."""
    previous = getattr(_translation_error_local, "cache_session", None)
    map_path = options.pop('map_path', None)
    _translation_error_local.cache_session = _cache_session(map_path)
    try:
        plan = _prepare_translation(texts, **options)
        plan['map_path'] = map_path
        return plan
    finally:
        _translation_error_local.cache_session = previous


def translation_chunks(pending, engine):
    """The same initial probe and length/item limits for preview and dispatch."""
    if not pending:
        return []
    probe_size = 2 if engine == "OpenAI 兼容" else 1
    chunks = [pending[:probe_size]]
    current, characters = [], 0
    for key in pending[probe_size:]:
        if current and (len(current) >= BATCH_SIZE or characters + len(key[0]) > 3500):
            chunks.append(current)
            current, characters = [], 0
        current.append(key)
        characters += len(key[0])
    if current:
        chunks.append(current)
    return chunks


def batch_translate(
    texts: list[str],
    source='en',
    target='zh-CN',
    engine=DEFAULT_ENGINE,
    progress_callback=None,
    cancel_event=None,
    text_types: Optional[list[str]] = None,
    ignore_cache: bool = False,
    project=None,
    contexts=None,
    review: bool = False,
    review_only_issues: bool = False,
    low_cost: bool = False,
    stats: Optional[dict] = None,
    mode: Optional[str] = None,
    _profile=None,
    _reuse=None,
    map_path=None,
) -> list[Optional[str]]:
    """
    Translate a list of texts using concurrent batched API calls.

    ``project`` carries the per-map glossary/style (see translation_project);
    ``contexts`` adds speaker/scene/neighbour hints per text. With ``review``
    the same model runs a second consistency/layout pass (two-pass mode).
    """
    if engine not in ENGINES:
        raise ValueError("未知翻译引擎")
    total = len(texts)
    if total == 0:
        return []
    cache_session = _cache_session(map_path, writable=True)

    def finish():
        _flush_cache(cache_session)
        _translation_error_local.cache_session = None
        _translation_error_local.metrics = None
        _translation_error_local.low_cost = False
        _translation_error_local.thinking = None
        _translation_error_local.profile = None
        _translation_error_local.cancel_check = None
        for index, value in enumerate(results):
            if not value and index not in metrics.failures:
                metrics.failures[index] = "cancelled" if cancel_event and cancel_event.is_set() else "not_processed"
        if stats is not None:
            stats.update(metrics.snapshot())
        return results

    _translation_error_local.cache_session = cache_session
    try:
        plan = _prepare_translation(texts, source, target, engine, text_types, contexts, project,
                                    review, review_only_issues, low_cost, ignore_cache, cancel_event,
                                    mode, _profile, _reuse)
    except Exception:
        _translation_error_local.cache_session = None
        raise
    text_types, contexts, project = plan["text_types"], plan["contexts"], plan["project"]
    review, review_only_issues = plan["review"], plan["review_only_issues"]
    unique, pending, results = plan["unique"], plan["pending"], plan["results"]
    done, errors, metrics = plan["done"], plan["errors"], plan["metrics"]
    prompt_source, matcher = plan["prompt_source"], plan["matcher"]
    context_by_key, cache_prefix = plan["context_by_key"], plan["cache_prefix"]
    results_lock, done_lock = threading.Lock(), threading.Lock()
    stop_event = threading.Event()
    deepl_policy = _DeepLPolicy() if engine == "DeepL" else None
    if progress_callback:
        progress_callback(done, total, "准备试译；已复用有效缓存" if done else "先试译，验证接口和响应格式")

    def interrupted():
        return stop_event.is_set() or (cancel_event and cancel_event.is_set())

    def _worker(keys) -> tuple[int, bool]:
        nonlocal done
        if interrupted():
            return 0, False
        _translation_error_local.message = ""
        _translation_error_local.metrics = metrics
        _translation_error_local.cache_session = cache_session
        _translation_error_local.low_cost = low_cost if mode is None else False
        _translation_error_local.thinking = mode_options(mode)["thinking"] if mode else None
        _translation_error_local.profile = plan["profile"]
        _translation_error_local.items = len(keys)
        _translation_error_local.cancel_check = interrupted
        _translation_error_local.deepl_policy = deepl_policy
        chunk = [key[0] for key in keys]
        chunk_types = [key[1] for key in keys]
        chunk_contexts = [context_by_key[key] for key in keys]
        result_chunk: list[Optional[str]] = []
        id_error = False
        try:
            if source != "auto" and source == target:
                result_chunk = list(chunk)
            elif engine == "OpenAI 兼容":
                _translation_error_local.phase = "draft"
                result_chunk = _openai_translate_batch(
                    chunk, source, target, chunk_types,
                    project=prompt_source, contexts=chunk_contexts, matcher=matcher,
                )
                if result_chunk is None:
                    result_chunk = [None] * len(chunk)
                elif review and any(result_chunk) and not interrupted():
                    _translation_error_local.phase = "review"
                    selected = [i for i, value in enumerate(result_chunk) if value and
                                (not review_only_issues or (qa.needs_review if mode == "standard" else qa.check)(
                                    chunk[i], value, chunk_types[i], project, target=target, matcher=matcher))]
                    _translation_error_local.items = len(selected)
                    metrics.add(review_items=len(selected))
                    revised = _openai_review_batch(
                        [chunk[i] for i in selected], [result_chunk[i] for i in selected],
                        [chunk_types[i] for i in selected], [chunk_contexts[i] for i in selected], prompt_source,
                        source=source, target=target, matcher=matcher,
                    ) if selected else None
                    if revised and len(revised) == len(selected):
                        for i, value in zip(selected, revised):
                            result_chunk[i] = value or result_chunk[i]
            elif engine == "DeepL":
                protected = [_protect_translation_tokens(text) for text in chunk]
                translated = _deepl_translate_batch(
                    [item[0] for item in protected], source, target, plan["profile"], retries=3)
                result_chunk = [_restore_translation_tokens(_sanitize_translation(t), item[1])
                                for t, item in zip(translated, protected)]
        except _TranslationIDError as exc:
            _set_translation_error(str(exc))
            result_chunk = [None] * len(chunk)
            id_error = True
        except Exception as exc:
            _set_translation_error(f"{engine} 请求失败（{type(exc).__name__}），检查配置、网络或接口响应")
            result_chunk = [None] * len(chunk)

        if deepl_policy is not None and deepl_policy.fatal.is_set():
            stop_event.set()
        issue_indices = set()
        if project is not None and any(value for value in result_chunk):
            for index, problems in qa.check_batch(chunk, result_chunk, chunk_types, project, target=target,
                                                  matcher=matcher):
                issue_indices.add(index)
                if problems and len(errors) < 3:
                    errors.append("质检：" + problems[0])

        successes = 0
        # Callback order matches completed work even when workers finish simultaneously.
        with results_lock:
            if any(not value for value in result_chunk):
                errors.append(getattr(_translation_error_local, "message", "") or "引擎没有返回有效译文")
            for index, (key, translated) in enumerate(zip(keys, result_chunk)):
                if translated:
                    successes += 1
                    if mode is not None or index not in issue_indices:
                        with _translation_cache_lock:
                            memory_key = _memory_cache_key(cache_prefix + key)
                            _translation_cache[memory_key] = translated
                            _translation_cache.move_to_end(memory_key)
                            while len(_translation_cache) > _CACHE_LIMIT:
                                _translation_cache.popitem(last=False)
                        _disk_cache(cache_prefix + key, translated)
                for idx in unique[key]:
                    results[idx] = translated
                    if not translated:
                        metrics.failures[idx] = failure_kind(
                            getattr(_translation_error_local, "message", "") or "")
                with done_lock:
                    done += len(unique[key])
                if progress_callback:
                    progress_callback(done, total, key[0][:30])
        return successes, id_error

    if not pending or interrupted():
        return finish()
    # Probe a real small batch before creating concurrent API work.
    batches = translation_chunks(pending, engine)
    probe, chunks = batches[0], batches[1:]
    probe_successes, probe_id_error = _worker(probe)
    if not probe_successes and not probe_id_error:
        reason = errors[0] if errors else "未获得有效译文"
        _set_translation_error(f"小批试译失败：{reason}。已暂停整批请求，检查配置/网络后重试")
        return finish()

    worker_count = ENGINE_WORKERS[engine]
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        chunk_iter = iter(chunks)
        futures = set()
        failures = int(probe_id_error)
        while True:
            while not interrupted() and len(futures) < worker_count:
                chunk = next(chunk_iter, None)
                if chunk is None:
                    break
                futures.add(executor.submit(_worker, chunk))
            if not futures:
                break
            completed, futures = wait(futures, return_when=FIRST_COMPLETED)
            for future in completed:
                successes, _ = future.result()
                failures = failures + 1 if not successes else 0
                if failures >= 2:
                    stop_event.set()
                    if not get_last_translation_error():
                        _set_translation_error("连续两批无有效译文，已停止后续请求")

    if errors:
        _set_translation_error(errors[0])
    return finish()
