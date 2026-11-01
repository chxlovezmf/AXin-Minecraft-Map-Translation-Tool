"""Machine translation integration for Minecraft Map Translation Tool.

Supports Google, Bing, Baidu, DeepL, and OpenAI-compatible engines
(ChatGPT, DeepSeek, 通义千问, etc.).
"""

from typing import Optional
import threading
import re
import os
import json
import time
import hashlib
import secrets
import sqlite3
from collections import OrderedDict
from contextlib import closing
from urllib.parse import urlsplit, urlunsplit
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import requests


BATCH_SIZE = 10
MAX_WORKERS = 8
# Short timeout for blocked regions — fail fast instead of waiting 30s
HTTP_TIMEOUT = 10
OPENAI_TIMEOUT = (6, 45)
OPENAI_MAX_RETRIES = 1
OPENAI_RETRY_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}

# Free web endpoints are more sensitive to concurrency than official APIs.
# Keep them conservative while allowing configured APIs to use a few workers.
ENGINE_WORKERS = {
    "Google": 2,
    "Bing": 1,
    "百度": 1,
    "DeepL": 3,
    "OpenAI 兼容": 4,
}

# ── Engine registry ──
ENGINES = {
    "Google": {
        "label": "Google 翻译",
        "hint": "需借助梯子访问 google.com",
        "has_batch": False,
    },
    "Bing": {
        "label": "必应翻译 (Bing)",
        "hint": "免密钥网页接口；可用性受网络、限流和页面变化影响",
        "has_batch": False,
    },
    "百度": {
        "label": "百度翻译",
        "hint": "需免费注册百度翻译 API",
        "has_batch": True,
        "needs_config": True,
        "config_fields": [
            {"key": "appid", "label": "App ID"},
            {"key": "appkey", "label": "密钥 (App Key)", "secret": True},
        ],
        "config_url": "https://fanyi-api.baidu.com/choose",
    },
    "DeepL": {
        "label": "DeepL 翻译",
        "hint": "需要 DeepL API Key，适合高质量长文本",
        "has_batch": False,
        "needs_config": True,
        "config_fields": [
            {"key": "api_key", "label": "API Key", "secret": True},
        ],
        "config_url": "https://www.deepl.com/pro-api",
    },
    "OpenAI 兼容": {
        "label": "大模型 / 中转 API",
        "hint": "支持 OpenAI 兼容接口、DeepSeek、通义、CCSwitch 中转等",
        "has_batch": False,
        "needs_config": True,
        "config_fields": [
            {"key": "api_key", "label": "API Key", "secret": True},
            {"key": "base_url", "label": "接口地址", "placeholder": "https://api.openai.com/v1"},
            {"key": "model", "label": "模型", "placeholder": "gpt-4o-mini"},
        ],
    },
}

# ── Engine configuration persistence ──
# _engine_configs maps engine name -> config dict.
#   - 百度:  {"appid": ..., "appkey": ...}  (single config)
#   - OpenAI 兼容: {profile_name: {"api_key":..., "base_url":..., "model":...}} (multiple profiles)
# Persisted to config.json next to this module.
_engine_configs: dict[str, dict] = {}
_active_openai: Optional[str] = None   # currently selected OpenAI profile name

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def _load_config():
    """Load engine configs from config.json on startup. Tolerates missing/corrupt files."""
    global _engine_configs, _active_openai
    if not os.path.exists(CONFIG_FILE):
        return
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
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
    except (json.JSONDecodeError, OSError):
        pass


def _save_config():
    """Persist engine configs to config.json."""
    try:
        data = {
            "configs": _engine_configs,
            "active_openai": _active_openai,
        }
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def get_engine_config(engine: str) -> dict:
    """Return the active config dict for an engine (OpenAI 兼容 returns active profile)."""
    if engine == "OpenAI 兼容":
        return get_active_openai()
    return _engine_configs.get(engine, {})


def set_engine_config(engine: str, config: dict):
    """Set a config dict and persist it.

    For OpenAI 兼容, config may carry a "profile" name (defaults to "default");
    the profile becomes active. For other engines the whole dict is replaced.
    """
    global _active_openai
    if engine == "OpenAI 兼容":
        profile = config.get("profile") or "default"
        profiles = _engine_configs.setdefault("OpenAI 兼容", {})
        profiles[profile] = {k: v for k, v in config.items() if k != "profile"}
        _active_openai = profile
    else:
        _engine_configs[engine] = config
    _save_config()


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
    if not info.get("needs_config"):
        return True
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

# Bing translator session cache (ttranslatev3 endpoint)
_bing_session = None        # requests.Session with translator page cookies
_bing_base_url = 'https://www.bing.com'
_bing_key = ""              # from params_AbusePreventionHelper[0]
_bing_token = ""            # from params_AbusePreventionHelper[1]
_bing_ig = ""               # IG:"..." from page
_bing_iid = ""              # data-iid from <div id="rich_tta">
_bing_count = 0             # per-request counter for IID
_bing_expires: float = 0
_bing_lock = threading.Lock()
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
# code: 内部规范语言码(同时被 Google/deep_translator 理解)
# label: GUI 显示名
# engine_codes: 各引擎使用的语言码(缺省 = code)
LANGUAGES = {
    "auto":   {"label": "自动检测", "engine_codes": {"Bing": "auto-detect"}},
    "zh-CN":  {"label": "简体中文", "engine_codes": {"Bing": "zh-Hans", "百度": "zh", "DeepL": "ZH"}},
    "zh-TW":  {"label": "繁体中文", "engine_codes": {"Bing": "zh-Hant", "百度": "cht"}},
    "en":     {"label": "英语", "engine_codes": {"Bing": "en", "百度": "en", "DeepL": "EN"}},
    "ja":     {"label": "日语", "engine_codes": {"Bing": "ja", "百度": "jp", "DeepL": "JA"}},
    "ko":     {"label": "韩语", "engine_codes": {"Bing": "ko", "百度": "kor", "DeepL": "KO"}},
    "fr":     {"label": "法语", "engine_codes": {"Bing": "fr", "百度": "fra", "DeepL": "FR"}},
    "de":     {"label": "德语", "engine_codes": {"Bing": "de", "百度": "de", "DeepL": "DE"}},
    "es":     {"label": "西班牙语", "engine_codes": {"Bing": "es", "百度": "spa", "DeepL": "ES"}},
    "ru":     {"label": "俄语", "engine_codes": {"Bing": "ru", "百度": "ru", "DeepL": "RU"}},
    "pt":     {"label": "葡萄牙语", "engine_codes": {"Bing": "pt", "百度": "pt"}},
    "it":     {"label": "意大利语", "engine_codes": {"Bing": "it", "百度": "it", "DeepL": "IT"}},
    "vi":     {"label": "越南语", "engine_codes": {"Bing": "vi", "百度": "vie"}},
    "th":     {"label": "泰语", "engine_codes": {"Bing": "th", "百度": "th"}},
}
LANGUAGE_CODES = list(LANGUAGES.keys())
LANGUAGE_LABELS = {info["label"] for info in LANGUAGES.values()}


def lang_label(code: str) -> str:
    info = LANGUAGES.get(code)
    return info["label"] if info else code


def lang_code(label: str) -> str:
    for code, info in LANGUAGES.items():
        if info["label"] == label:
            return code
    return label


def engine_lang_code(code: str, engine: str) -> str:
    """Translate a canonical language code to an engine-specific one."""
    info = LANGUAGES.get(code)
    if not info:
        return code
    return info["engine_codes"].get(engine, code)


# ── Backward compat aliases ──
def is_baidu_configured() -> bool:
    return is_engine_configured("百度")


def set_baidu_credentials(appid: str, appkey: str):
    set_engine_config("百度", {"appid": appid, "appkey": appkey})


# ── Translator factory ──

def _get_translator(engine: str, source='en', target='zh-CN'):
    """Get translator instance for the given engine."""
    if engine == "Google":
        return None  # handled via _google_translate with proper timeout

    if engine == "Bing":
        return None  # handled via _bing_translate

    if engine == "百度":
        cfg = _engine_configs.get("百度", {})
        if not cfg.get("appid") or not cfg.get("appkey"):
            return None
        from deep_translator import BaiduTranslator
        try:
            return BaiduTranslator(source=engine_lang_code(source, engine),
                                   target=engine_lang_code(target, engine),
                                   appid=cfg["appid"], appkey=cfg["appkey"])
        except Exception:
            return None

    if engine == "DeepL":
        cfg = _engine_configs.get("DeepL", {})
        if not cfg.get("api_key"):
            return None
        from deep_translator import DeeplTranslator
        try:
            return DeeplTranslator(
                api_key=cfg["api_key"],
                source=engine_lang_code(source, engine),
                target=engine_lang_code(target, engine),
            )
        except Exception:
            return None

    return None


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
_disk_cache_lock = threading.Lock()


def _disk_cache(key, value=None):
    """Best-effort local cache; never persist provider credentials."""
    digest = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()
    try:
        with _disk_cache_lock:
            os.makedirs(os.path.dirname(_CACHE_PATH), exist_ok=True)
            with closing(sqlite3.connect(_CACHE_PATH, timeout=2)) as connection, connection:
                connection.execute('CREATE TABLE IF NOT EXISTS translations (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                if value is None:
                    row = connection.execute('SELECT value FROM translations WHERE key=?', (digest,)).fetchone()
                    return row[0] if row else None
                connection.execute('INSERT OR REPLACE INTO translations VALUES (?, ?)', (digest, value))
                connection.execute('DELETE FROM translations WHERE rowid NOT IN (SELECT rowid FROM translations ORDER BY rowid DESC LIMIT ?)', (_CACHE_LIMIT,))
    except (OSError, sqlite3.Error):
        # An unavailable cache must not prevent translation.
        return None


def _web_translate(text, source, target, engine):
    """Preserve line breaks and protected tokens; never save partial pages."""
    translate = _google_translate if engine == 'Google' else _bing_translate
    limit = 4500 if engine == 'Google' else 900
    output = []
    for part in re.split(r'(\r\n|\r|\n)', text):
        if not part.strip():
            output.append(part)
            continue
        # Tokenize markers atomically so a segment cannot split a placeholder.
        units = re.findall(r'__MC_KEEP_\d+__|.', part)
        segments, current = [], ''
        for unit in units:
            if current and len(current) + len(unit) > limit:
                segments.append(current)
                current = ''
            current += unit
        if current:
            segments.append(current)
        for segment in segments:
            leading = segment[:len(segment) - len(segment.lstrip())]
            trailing = segment[len(segment.rstrip()):]
            if not segment.strip():
                output.append(segment)
                continue
            result = _sanitize_translation(translate(segment, source, target))
            if not result:
                return None
            output.append(leading + result + trailing)
    return ''.join(output)
_baidu_request_lock = threading.Lock()
_baidu_next_request = 0.0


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
    return restored


def _sanitize_translation(result: Optional[str]) -> Optional[str]:
    """Clean translation output before it's written into the map.

    Engines occasionally return junk — MyMemory leaks HTML tags
    (e.g. '<g id="1">') into the translated text, and rate-limit warnings can
    arrive as a "successful" response body. Strip tags, collapse whitespace,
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


def _google_translate(text: str, source='en', target='zh-CN') -> Optional[str]:
    """Translate via Google's mobile HTML endpoint.

    Uses translate.google.com/m (the mobile web page) instead of the
    translate_a/single JSON API, which returns HTTP 429 (rate limit) frequently.
    """
    try:
        resp = _get_http_session().get(
            "https://translate.google.com/m",
            params={"sl": source, "tl": target, "q": text},
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code == 429:
            _set_translation_error("Google HTTP 429：请求被限流，请稍后重试")
            return None
        resp.raise_for_status()
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        el = (soup.find("div", {"class": "result-container"})
              or soup.find("div", {"class": "t0"}))
        if el is None:
            _set_translation_error("Google 页面没有译文：可能是验证码、访问限制或页面格式变化")
            return None
        return el.get_text().strip()
    except requests.RequestException as exc:
        _set_translation_error(f"Google 网络请求失败（{type(exc).__name__}），检查网络通道和代理")
        return None
    except Exception as exc:
        _set_translation_error(f"Google 响应解析失败（{type(exc).__name__}）")
        return None


def _init_bing_session():
    """Fetch bing.com/translator and scrape the ttranslatev3 anti-abuse params."""
    global _bing_session, _bing_key, _bing_token, _bing_ig, _bing_iid, _bing_count, _bing_expires, _bing_base_url
    from bs4 import BeautifulSoup
    import time
    if _bing_session is not None and time.time() < _bing_expires:
        return True
    session = requests.Session()
    hdr = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    resp = session.get("https://www.bing.com/translator", headers=hdr, timeout=10)
    if resp.status_code != 200:
        _set_translation_error(f"Bing 初始化返回 HTTP {resp.status_code}")
        return False
    text = resp.text
    location = urlsplit(getattr(resp, 'url', 'https://www.bing.com/translator'))
    host = location.hostname or ''
    if location.scheme != 'https' or not (host == 'bing.com' or host.endswith('.bing.com')):
        _set_translation_error('Bing 跳转到了非预期站点，已停止请求')
        return False
    _bing_base_url = f'https://{host}'
    m = re.search(r'params_AbusePreventionHelper\s*=\s*\[(.*?)\]\s*;', text)
    if not m:
        return False
    abuse = [item.strip().strip('\'"') for item in m.group(1).split(',')]
    if len(abuse) < 2:
        return False
    ig_m = re.search(r'[\'"]?\b(?:IG|ig)[\'"]?\s*:\s*[\'"]([^\'"]+)[\'"]', text)
    if not ig_m:
        _set_translation_error("Bing 页面缺少 IG 参数：可能是验证码或页面格式变化")
        return False
    soup = BeautifulSoup(text, "html.parser")
    iid_div = soup.find("div", {"id": "rich_tta"})
    iid = iid_div["data-iid"] if iid_div and iid_div.has_attr("data-iid") else ""
    if not iid:
        candidates = soup.find_all(attrs={'data-iid': True})
        iid = candidates[-1]['data-iid'] if candidates else ''
    if not iid:
        return False
    _bing_session = session
    _bing_key = abuse[0]
    _bing_token = abuse[1]
    _bing_ig = ig_m.group(1)
    _bing_iid = iid
    _bing_count = 0
    _bing_expires = time.time() + 240  # refresh every 4 min
    return True


def _bing_translate(text: str, source='en', target='zh') -> Optional[str]:
    """Translate via Bing's free ttranslatev3 endpoint (no key needed).

    The old edge.microsoft.com/translate/auth flow returns 404 since Microsoft
    deprecated it; bing.com/ttranslatev3 is what the translator web page uses now.
    Bing intermittently answers business-level 400 ({"statusCode":400}) even for
    valid requests, so we refresh the session and retry once on such responses.
    """
    global _bing_session, _bing_expires, _bing_count
    tgt = engine_lang_code(target, "Bing")
    src = engine_lang_code(source, "Bing")
    for attempt in range(2):
        with _bing_lock:
            try:
                if not _init_bing_session():
                    if not get_last_translation_error():
                        _set_translation_error("Bing 页面缺少翻译令牌，可能被访问限制或页面结构变化")
                    return None
                _bing_count += 1
                url = f"{_bing_base_url}/ttranslatev3?isVertical=1&&IG={_bing_ig}&IID={_bing_iid}.{_bing_count}"
                data = {
                    "fromLang": src,
                    "text": text,
                    "to": tgt,
                    "token": _bing_token,
                    "key": _bing_key,
                }
                headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": f"{_bing_base_url}/translator",
                    "Origin": _bing_base_url,
                }
                resp = _bing_session.post(url, data=data, headers=headers, timeout=8)
                if resp.status_code == 429:
                    _set_translation_error("Bing HTTP 429：请求被限流")
                    _bing_session = None
                    _bing_expires = 0
                    if attempt == 0:
                        time.sleep(0.25)
                        continue
                    return None
                resp.raise_for_status()
                result = resp.json()
                # Business-level error response: {"statusCode":400,"errorMessage":""}
                if not isinstance(result, list) or not result:
                    _set_translation_error("Bing 未返回译文，翻译令牌可能失效或接口受限")
                    _bing_session = None
                    _bing_expires = 0
                    continue
                return result[0]["translations"][0]["text"]
            except Exception as exc:
                _set_translation_error(f"Bing 请求或解析失败（{type(exc).__name__}）")
                _bing_session = None
                _bing_expires = 0
                if attempt == 0:
                    time.sleep(0.25)
                    continue
                return None
    return None


def _language_description(code: str, role: str) -> str:
    if code == "auto":
        return "自动检测到的原语言" if role == "source" else "自动检测"
    return f"{lang_label(code)} ({code})"


def _official_translate_batch(texts, source, target, engine):
    """Use bounded official API calls; never silently truncate map text."""
    global _baidu_next_request
    cfg = get_engine_config(engine)
    try:
        if engine == "DeepL":
            key = cfg.get("api_key", "").strip()
            if not key:
                _set_translation_error("DeepL 未配置 API Key")
                return [None] * len(texts)
            endpoint = "https://api-free.deepl.com/v2/translate" if key.endswith(":fx") else "https://api.deepl.com/v2/translate"
            payload = {"text": texts, "target_lang": engine_lang_code(target, engine).upper()}
            if source != "auto":
                payload["source_lang"] = engine_lang_code(source, engine).upper()
            with _get_http_session().post(endpoint, json=payload,
                    headers={"Authorization": f"DeepL-Auth-Key {key}"}, timeout=HTTP_TIMEOUT) as response:
                if response.status_code >= 400:
                    _set_translation_error(f"DeepL HTTP {response.status_code}：检查密钥、额度及语言支持")
                    return [None] * len(texts)
                translations = response.json().get("translations", [])
            if len(translations) != len(texts):
                raise ValueError("translation count mismatch")
            return [item["text"] for item in translations]
        appid, appkey = cfg.get("appid", "").strip(), cfg.get("appkey", "").strip()
        if not appid or not appkey:
            _set_translation_error("百度未配置 App ID 或 App Key")
            return [None] * len(texts)
        translated = []
        for text in texts:
            with _baidu_request_lock:
                delay = _baidu_next_request - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                _baidu_next_request = time.monotonic() + 1.1
            salt = str(secrets.randbelow(100000000))
            sign = hashlib.md5((appid + text + salt + appkey).encode("utf-8")).hexdigest()
            with _get_http_session().post("https://fanyi-api.baidu.com/api/trans/vip/translate",
                    data={"q": text, "from": engine_lang_code(source, engine),
                          "to": engine_lang_code(target, engine), "appid": appid,
                          "salt": salt, "sign": sign}, timeout=HTTP_TIMEOUT) as response:
                if response.status_code >= 400:
                    _set_translation_error(f"百度 HTTP {response.status_code}")
                    translated.append(None)
                    continue
                data = response.json()
            if "error_code" in data:
                _set_translation_error(f"百度错误码 {data['error_code']}：检查密钥、额度、频率和语言设置")
                translated.append(None)
            else:
                translated.append("\n".join(item["dst"] for item in data.get("trans_result", [])) or None)
        return translated
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        _set_translation_error(f"{engine} 请求或响应异常（{type(exc).__name__}）")
        return [None] * len(texts)


def _openai_system_prompt() -> str:
    return (
        "You are a careful Minecraft map localization translator. "
        "Translate only player-visible natural-language text. "
        "Never invent, summarize, explain, or add quotation marks. "
        "Preserve Minecraft formatting codes, placeholders, selectors, resource IDs, "
        "escape sequences, numbers, and line breaks exactly when they are marked."
    )


def _openai_translate(
    text: str, source='en', target='zh-CN', text_type: Optional[str] = None
) -> Optional[str]:
    """Translate one text via OpenAI-compatible API using requests."""
    protected_text, tokens = _protect_translation_tokens(text)
    hint = _TYPE_HINTS.get(text_type or "", "")
    prompt = (
        f"原文语言：{_language_description(source, 'source')}\n"
        f"目标语言：{_language_description(target, 'target')}\n"
        f"{hint}\n"
        "只返回译文本身，不要解释。所有 __MC_KEEP_n__ 标记必须原样保留。\n\n"
        f"原文：{protected_text}"
    )
    result = _openai_chat_completion([
        {"role": "system", "content": _openai_system_prompt()},
        {"role": "user", "content": prompt},
    ])
    return _restore_translation_tokens(result, tokens)


def _openai_chat_completion(
    messages: list[dict], config: Optional[dict] = None
) -> Optional[str]:
    """Call an OpenAI-compatible chat endpoint with bounded HTTP retries."""
    cfg = config or get_active_openai()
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

    for attempt in range(OPENAI_MAX_RETRIES + 1):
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
            # A refused proxy or unavailable route should fail fast rather than
            # repeatedly waiting for the same unreachable network path.
            _set_translation_error(f"网络请求失败（{type(exc).__name__}）：检查网络通道、代理及接口地址")
            return None

        try:
            if resp.status_code in OPENAI_RETRY_STATUS_CODES:
                if attempt < OPENAI_MAX_RETRIES:
                    time.sleep(0.8 * (2 ** attempt))
                    continue
                _set_translation_error(f"接口返回 HTTP {resp.status_code}")
                return None
            if resp.status_code >= 400:
                _set_translation_error(f"接口返回 HTTP {resp.status_code}")
                return None
            data = resp.json()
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


def _parse_translation_list(content: Optional[str], expected: int) -> Optional[list[Optional[str]]]:
    """Parse a model response containing an ordered JSON translation list."""
    if not content:
        return None

    raw = content.strip()
    candidates = [raw]
    if raw.startswith("```") and raw.endswith("```"):
        lines = raw.splitlines()
        candidates.append("\n".join(lines[1:-1]).strip())
    start = raw.find("[")
    end = raw.rfind("]")
    if start >= 0 and end > start:
        candidates.append(raw[start:end + 1])

    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(payload, dict):
            payload = payload.get("translations")
        if not isinstance(payload, list) or len(payload) != expected:
            continue
        normalized = []
        valid = True
        for value in payload:
            if isinstance(value, str):
                normalized.append(_sanitize_translation(value))
            elif isinstance(value, dict):
                value = value.get("translation", value.get("text"))
                if not isinstance(value, str):
                    valid = False
                    break
                normalized.append(_sanitize_translation(value))
            else:
                valid = False
                break
        if valid:
            return normalized
    return None


def _openai_translate_batch(
    texts: list[str], source='en', target='zh-CN',
    text_types: Optional[list[str]] = None,
) -> Optional[list[Optional[str]]]:
    """Translate a chunk in one OpenAI-compatible request."""
    text_types = text_types or [None] * len(texts)
    protected_texts = []
    token_sets = []
    for text in texts:
        protected, tokens = _protect_translation_tokens(text)
        protected_texts.append(protected)
        token_sets.append(tokens)
    hints = sorted({
        _TYPE_HINTS.get(kind, "") for kind in text_types if kind in _TYPE_HINTS
    })
    hint_text = "\n".join(hints)
    prompt = (
        f"原文语言：{_language_description(source, 'source')}\n"
        f"目标语言：{_language_description(target, 'target')}\n"
        f"{hint_text}\n"
        f"按输入顺序翻译下面 {len(texts)} 条文本。只返回一个 JSON 数组，必须正好有 "
        f"{len(texts)} 个字符串；不要添加说明、编号或 Markdown。"
        "所有 __MC_KEEP_n__ 标记必须在对应字符串中原样保留。\n\n"
        f"输入 JSON 数组：\n{json.dumps(protected_texts, ensure_ascii=False)}"
    )
    content = _openai_chat_completion([
        {"role": "system", "content": _openai_system_prompt()},
        {"role": "user", "content": prompt},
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


# ── Single text translate ──

def translate_text(
    text: str, source='en', target='zh-CN', engine='Google',
    text_type: Optional[str] = None,
) -> Optional[str]:
    if not text or not text.strip():
        return text

    if engine == "OpenAI 兼容":
        result = _openai_translate(text, source, target, text_type)
    elif engine in {"Google", "Bing"}:
        protected, tokens = _protect_translation_tokens(text)
        result = _restore_translation_tokens(_web_translate(protected, source, target, engine), tokens)
        # Each segment was sanitized already; preserve the original page layout.
        return result
    elif engine in {"百度", "DeepL"}:
        protected, tokens = _protect_translation_tokens(text)
        result = _restore_translation_tokens(_official_translate_batch([protected], source, target, engine)[0], tokens)
    else:
        protected, tokens = _protect_translation_tokens(text)
        translator = _get_translator(engine, source, target)
        if translator:
            try:
                result = _restore_translation_tokens(translator.translate(protected), tokens)
            except Exception as exc:
                _set_translation_error(f"{engine} 翻译失败（{type(exc).__name__}），检查配置、额度与网络")
                result = None
        else:
            _set_translation_error(f"{engine} 初始化失败，检查密钥配置和所需依赖")
            result = None
    return _sanitize_translation(result)


# ── Batch translate ──

def batch_translate(
    texts: list[str],
    source='en',
    target='zh-CN',
    engine='Google',
    progress_callback=None,
    cancel_event=None,
    text_types: Optional[list[str]] = None,
    ignore_cache: bool = False,
) -> list[Optional[str]]:
    """
    Translate a list of texts using concurrent batched API calls.
    Deduplicates identical texts before translating to save requests.

    Args:
        texts: List of texts to translate
        source: Source language code
        target: Target language code
        engine: Translation engine name (key in ENGINES dict)
        progress_callback: Optional callback(current, total, text)
        cancel_event: Optional threading.Event — if set, stops early

    Returns:
        List of translated texts (None for failed / not-yet-translated)
    """
    total = len(texts)
    if total == 0:
        return []

    if text_types is None:
        text_types = [None] * total
    elif len(text_types) != total:
        raise ValueError("text_types 必须与 texts 长度一致")

    _set_translation_error("")
    if engine not in ENGINES:
        raise ValueError("未知翻译引擎")
    # Context is part of the key: a book and an entity name may need different wording.
    unique = {}
    for idx, t in enumerate(texts):
        unique.setdefault((t, text_types[idx]), []).append(idx)

    profile = get_active_openai() if engine == "OpenAI 兼容" else get_engine_config(engine)
    # Include provider/model/config without storing plaintext credentials in cache keys.
    profile_id = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
    prompt_version = hashlib.sha256((_openai_system_prompt() + json.dumps(_TYPE_HINTS, sort_keys=True)).encode()).hexdigest()
    cache_prefix = ('v2', prompt_version, engine, profile_id, source, target)

    results: list[Optional[str]] = [None] * total
    results_lock = threading.Lock()
    done = 0
    done_lock = threading.Lock()
    stop_event = threading.Event()
    errors = []
    pending = []
    for key, indices in unique.items():
        with _translation_cache_lock:
            cached = None if ignore_cache else _translation_cache.get(cache_prefix + key)
        if not cached and not ignore_cache:
            cached = _disk_cache(cache_prefix + key)
        if cached:
            for idx in indices:
                results[idx] = cached
            done += len(indices)
        else:
            pending.append(key)
    if progress_callback:
        progress_callback(done, total, "准备试译；已复用有效缓存" if done else "先试译，验证接口和响应格式")

    def interrupted():
        return stop_event.is_set() or (cancel_event and cancel_event.is_set())

    def _worker(keys) -> int:
        nonlocal done
        if interrupted():
            return 0
        _translation_error_local.message = ""
        chunk = [key[0] for key in keys]
        chunk_types = [key[1] for key in keys]
        result_chunk: list[Optional[str]] = []
        try:
            if source != "auto" and source == target:
                result_chunk = list(chunk)
            elif engine == "OpenAI 兼容":
                result_chunk = _openai_translate_batch(chunk, source, target, chunk_types)
                if result_chunk is None:
                    result_chunk = [None] * len(chunk)
            elif engine in {"百度", "DeepL"}:
                protected = [_protect_translation_tokens(text) for text in chunk]
                translated = _official_translate_batch([item[0] for item in protected], source, target, engine)
                result_chunk = [_restore_translation_tokens(_sanitize_translation(t), item[1])
                                for t, item in zip(translated, protected)]
            else:
                # Never repeat a failed batch as N more network calls.
                protected = [_protect_translation_tokens(text) for text in chunk]
                translator = _get_translator(engine, source, target)
                if translator and ENGINES.get(engine, {}).get("has_batch"):
                    batch_results = translator.translate_batch([item[0] for item in protected])
                    if not isinstance(batch_results, list) or len(batch_results) != len(chunk):
                        raise ValueError("unexpected translation batch shape")
                    result_chunk = [_restore_translation_tokens(_sanitize_translation(t), item[1])
                                    for t, item in zip(batch_results, protected)]
                else:
                    for text, kind in zip(chunk, chunk_types):
                        if interrupted():
                            break
                        result_chunk.append(translate_text(text, source, target, engine, kind))
        except Exception as exc:
            _set_translation_error(f"{engine} 请求失败（{type(exc).__name__}），检查配置、网络或接口响应")
            result_chunk = [None] * len(chunk)

        successes = 0
        # Callback order matches completed work even when workers finish simultaneously.
        with results_lock:
            if any(not value for value in result_chunk):
                errors.append(getattr(_translation_error_local, "message", "") or "引擎没有返回有效译文")
            for key, translated in zip(keys, result_chunk):
                if translated:
                    successes += 1
                    with _translation_cache_lock:
                        _translation_cache[cache_prefix + key] = translated
                        _translation_cache.move_to_end(cache_prefix + key)
                        while len(_translation_cache) > _CACHE_LIMIT:
                            _translation_cache.popitem(last=False)
                    _disk_cache(cache_prefix + key, translated)
                for idx in unique[key]:
                    results[idx] = translated
                with done_lock:
                    done += len(unique[key])
                if progress_callback:
                    progress_callback(done, total, key[0][:30])
        return successes

    if not pending or interrupted():
        return results
    # Probe a real small batch before creating concurrent API work.
    probe_size = 2 if engine == "OpenAI 兼容" else 1
    probe, remaining = pending[:probe_size], pending[probe_size:]
    if _worker(probe) == 0:
        reason = errors[0] if errors else "未获得有效译文"
        _set_translation_error(f"小批试译失败：{reason}。已暂停整批请求，检查配置/网络后重试")
        return results

    chunks = []
    current = []
    characters = 0
    chunk_size = BATCH_SIZE if engine in {"OpenAI 兼容", "DeepL"} else 1
    for key in remaining:
        if current and (len(current) >= chunk_size or characters + len(key[0]) > 3500):
            chunks.append(current)
            current, characters = [], 0
        current.append(key)
        characters += len(key[0])
    if current:
        chunks.append(current)
    worker_count = ENGINE_WORKERS.get(engine, MAX_WORKERS)
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        chunk_iter = iter(chunks)
        futures = set()
        failures = 0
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
                failures = failures + 1 if future.result() == 0 else 0
                if failures >= 2:
                    stop_event.set()
                    if not get_last_translation_error():
                        _set_translation_error("连续两批无有效译文，已停止后续请求")

    if errors:
        _set_translation_error(errors[0])
    return results
