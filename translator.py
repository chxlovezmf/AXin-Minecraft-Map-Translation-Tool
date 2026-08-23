"""Machine translation integration for Minecraft Map Translation Tool.

Supports Google, Bing, Baidu, DeepL, and OpenAI-compatible engines
(ChatGPT, DeepSeek, 通义千问, etc.).
"""

from typing import Optional
import threading
import re
import os
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests


BATCH_SIZE = 10
MAX_WORKERS = 8
# Short timeout for blocked regions — fail fast instead of waiting 30s
HTTP_TIMEOUT = 10

# ── Engine registry ──
ENGINES = {
    "Google": {
        "label": "Google 翻译",
        "hint": "需借助梯子访问 google.com",
        "has_batch": False,
    },
    "Bing": {
        "label": "必应翻译 (Bing)",
        "hint": "免费，国内可用，无需配置",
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
        "label": "大模型翻译 (OpenAI 兼容)",
        "hint": "支持 OpenAI / DeepSeek / 通义千问 / 硅基流动等",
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

# Bing translator session cache (ttranslatev3 endpoint)
_bing_session = None        # requests.Session with translator page cookies
_bing_key = ""              # from params_AbusePreventionHelper[0]
_bing_token = ""            # from params_AbusePreventionHelper[1]
_bing_ig = ""               # IG:"..." from page
_bing_iid = ""              # data-iid from <div id="rich_tta">
_bing_count = 0             # per-request counter for IID
_bing_expires: float = 0
_bing_lock = threading.Lock()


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


def _sanitize_translation(result: Optional[str]) -> Optional[str]:
    """Clean translation output before it's written into the map.

    Engines occasionally return junk — MyMemory leaks HTML tags
    (e.g. '<g id="1">') into the translated text, and rate-limit warnings can
    arrive as a "successful" response body. Strip tags, collapse whitespace,
    and treat rate-limit spam as a failure (None).
    """
    if not result:
        return result
    cleaned = _HTML_TAG_RE.sub('', result)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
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
    import urllib.parse
    try:
        resp = requests.get(
            "https://translate.google.com/m",
            params={"sl": source, "tl": target, "q": text},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code == 429:
            return None
        resp.raise_for_status()
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        el = (soup.find("div", {"class": "result-container"})
              or soup.find("div", {"class": "t0"}))
        return el.get_text().strip() if el else None
    except Exception:
        return None


def _init_bing_session():
    """Fetch bing.com/translator and scrape the ttranslatev3 anti-abuse params."""
    global _bing_session, _bing_key, _bing_token, _bing_ig, _bing_iid, _bing_count, _bing_expires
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
        return False
    text = resp.text
    m = re.search(r'var params_AbusePreventionHelper = \[(.*?)\];', text)
    if not m:
        return False
    abuse = m.group(1).replace('"', '').split(',')
    if len(abuse) < 2:
        return False
    ig_m = re.search(r'IG:"(.*?)",', text)
    if not ig_m:
        return False
    soup = BeautifulSoup(text, "html.parser")
    iid_div = soup.find("div", {"id": "rich_tta"})
    iid = iid_div["data-iid"] if iid_div and iid_div.has_attr("data-iid") else ""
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
                    return None
                _bing_count += 1
                url = f"https://www.bing.com/ttranslatev3?isVertical=1&&IG={_bing_ig}&IID={_bing_iid}.{_bing_count}"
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
                    "Referer": "https://www.bing.com/translator",
                    "Origin": "https://www.bing.com",
                }
                resp = _bing_session.post(url, data=data, headers=headers, timeout=8)
                if resp.status_code == 429:
                    _bing_session = None
                    _bing_expires = 0
                    return None
                resp.raise_for_status()
                result = resp.json()
                # Business-level error response: {"statusCode":400,"errorMessage":""}
                if not isinstance(result, list) or not result:
                    _bing_session = None
                    _bing_expires = 0
                    continue
                return result[0]["translations"][0]["text"]
            except Exception:
                return None
    return None


def _openai_translate(text: str, source='en', target='zh-CN') -> Optional[str]:
    """Translate one text via OpenAI-compatible API using requests."""
    cfg = get_active_openai()
    api_key = cfg.get("api_key", "")
    base_url = cfg.get("base_url", "https://api.openai.com/v1").rstrip("/")
    model = cfg.get("model", "gpt-4o-mini")
    if not api_key:
        return None

    prompt = (
        f"Translate the following text from {source} to {target}. "
        f"Return ONLY the translated text, no explanations.\n\n"
        f"Text: {text}"
    )
    try:
        resp = requests.post(
            f"{base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"].strip()
    except Exception:
        return None


# ── Single text translate ──

def translate_text(text: str, source='en', target='zh-CN', engine='Google') -> Optional[str]:
    if not text or not text.strip():
        return text

    if engine == "OpenAI 兼容":
        result = _openai_translate(text, source, target)
    elif engine == "Google":
        result = _google_translate(text, source, target)
    elif engine == "Bing":
        result = _bing_translate(text, source, target)
    else:
        translator = _get_translator(engine, source, target)
        if translator:
            try:
                result = translator.translate(text)
            except Exception:
                result = None
        else:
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

    # Deduplicate identical texts
    unique = {}
    for idx, t in enumerate(texts):
        if t not in unique:
            unique[t] = []
        unique[t].append(idx)

    deduped_texts = list(unique.keys())
    deduped_count = len(deduped_texts)

    results: list[Optional[str]] = [None] * total
    results_lock = threading.Lock()
    done = 0
    done_lock = threading.Lock()

    chunks: list[tuple[list[str], int]] = []
    for start in range(0, deduped_count, BATCH_SIZE):
        chunk = deduped_texts[start:start + BATCH_SIZE]
        chunks.append((chunk, start))

    def _worker(chunk: list[str], offset: int) -> int:
        nonlocal done
        result_chunk: list[Optional[str]] = []

        if engine == "OpenAI 兼容":
            for text in chunk:
                if cancel_event and cancel_event.is_set():
                    return 0
                t = _sanitize_translation(_openai_translate(text, source, target))
                result_chunk.append(t)
        else:
            try:
                translator = _get_translator(engine, source, target)
                if translator and ENGINES.get(engine, {}).get("has_batch"):
                    batch_results = translator.translate_batch(chunk)
                    if batch_results is None or len(batch_results) != len(chunk):
                        raise ValueError("translate_batch returned unexpected results")
                    result_chunk = [_sanitize_translation(t) for t in batch_results]
                else:
                    for text in chunk:
                        if cancel_event and cancel_event.is_set():
                            return 0
                        t = translate_text(text, source, target, engine)
                        result_chunk.append(t)
            except Exception:
                result_chunk = []
                for text in chunk:
                    if cancel_event and cancel_event.is_set():
                        return 0
                    t = translate_text(text, source, target, engine)
                    result_chunk.append(t)

        with results_lock:
            for i, t in enumerate(result_chunk):
                original_text = chunk[i]
                for idx in unique[original_text]:
                    results[idx] = t

        for i in range(len(chunk)):
            if cancel_event and cancel_event.is_set():
                return i
            with done_lock:
                done += 1
                curr = done
            if progress_callback:
                real_pos = min(curr * total // deduped_count if deduped_count else 0, total)
                progress_callback(real_pos, total, chunk[i][:30])

        return len(chunk)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(_worker, chunk, offset): (offset, chunk)
            for chunk, offset in chunks
        }
        for future in as_completed(futures):
            try:
                future.result()
            except Exception:
                pass
        if cancel_event:
            for future in futures:
                future.cancel()

    return results
