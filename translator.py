"""Machine translation integration for Minecraft Map Translation Tool.

Supports multiple engines: Google, Bing, Baidu, and
OpenAI-compatible (ChatGPT, DeepSeek, 通义千问, etc.).
"""

from typing import Optional
import threading
import re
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

# Per-engine configuration (persistent per session)
_engine_configs: dict[str, dict] = {}
# Bing translator session cache (ttranslatev3 endpoint)
_bing_session = None        # requests.Session with translator page cookies
_bing_key = ""              # from params_AbusePreventionHelper[0]
_bing_token = ""            # from params_AbusePreventionHelper[1]
_bing_ig = ""               # IG:"..." from page
_bing_iid = ""              # data-iid from <div id="rich_tta">
_bing_count = 0             # per-request counter for IID
_bing_expires: float = 0
_bing_lock = threading.Lock()


def get_engine_config(engine: str) -> dict:
    return _engine_configs.get(engine, {})


def set_engine_config(engine: str, config: dict):
    _engine_configs[engine] = config


def is_engine_configured(engine: str) -> bool:
    info = ENGINES.get(engine)
    if not info:
        return False
    if not info.get("needs_config"):
        return True
    cfg = _engine_configs.get(engine, {})
    for field in info.get("config_fields", []):
        if not cfg.get(field["key"]):
            return False
    return True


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
            return BaiduTranslator(source=source, target=target,
                                   appid=cfg["appid"], appkey=cfg["appkey"])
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
    lang_map = {"zh-CN": "zh-Hans", "en": "en", "auto": "auto-detect"}
    tgt = lang_map.get(target, target)
    src = lang_map.get(source, source)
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
    cfg = _engine_configs.get("OpenAI 兼容", {})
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
