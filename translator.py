"""Machine translation integration for Minecraft Map Translation Tool.

Supports multiple engines: Google, MyMemory (free), Baidu, and
OpenAI-compatible (ChatGPT, DeepSeek, 通义千问, etc.).
"""

from typing import Optional
import threading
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
    "MyMemory": {
        "label": "MyMemory",
        "hint": "免费在线翻译，国内可用，无需配置",
        "has_batch": True,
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
# Bing auth token cache
_bing_token: Optional[str] = None
_bing_token_expires: float = 0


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

    if engine == "MyMemory":
        from deep_translator import MyMemoryTranslator
        lang_map = {"en": "english", "zh-CN": "chinese simplified", "auto": "auto"}
        return MyMemoryTranslator(
            source=lang_map.get(source, source),
            target=lang_map.get(target, target),
        )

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


def _google_translate(text: str, source='en', target='zh-CN') -> Optional[str]:
    """Translate via Google Translate using direct HTTP requests with timeout."""
    import urllib.parse
    try:
        resp = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": source,
                "tl": target,
                "dt": "t",
                "q": text,
            },
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        # Parse Google's response format: [[["translation","original",...]],...]
        parts = []
        for item in data[0]:
            if item[0]:
                parts.append(item[0])
        return " ".join(parts) if parts else None
    except Exception:
        return None


def _bing_translate(text: str, source='en', target='zh') -> Optional[str]:
    """Translate via Microsoft Edge / Bing free API — no key needed, works in China."""
    global _bing_token, _bing_token_expires
    try:
        # Step 1: cached auth token (5 min expiry)
        import time
        if not _bing_token or time.time() > _bing_token_expires:
            auth = requests.get(
                "https://edge.microsoft.com/translate/auth",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                timeout=5,
            )
            auth.raise_for_status()
            _bing_token = auth.text.strip()
            _bing_token_expires = time.time() + 240  # refresh every 4 min

        # Step 2: translate
        lang_map = {"zh-CN": "zh-Hans", "en": "en", "auto": "auto"}
        tgt = lang_map.get(target, target)
        src = lang_map.get(source, source)
        resp = requests.post(
            "https://api-edge.cognitive.microsofttranslator.com/translate",
            params={"from": src, "to": tgt, "api-version": "3.0"},
            headers={
                "Authorization": f"Bearer {_bing_token}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            },
            json=[{"Text": text}],
            timeout=5,
        )
        if resp.status_code == 429:
            # Rate limited — clear token and return None
            _bing_token = None
            return None
        resp.raise_for_status()
        result = resp.json()
        return result[0]["translations"][0]["text"]
    except Exception:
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
        return _openai_translate(text, source, target)
    if engine == "Google":
        return _google_translate(text, source, target)
    if engine == "Bing":
        return _bing_translate(text, source, target)

    translator = _get_translator(engine, source, target)
    if translator:
        try:
            return translator.translate(text)
        except Exception:
            pass
    return None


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
                t = _openai_translate(text, source, target)
                result_chunk.append(t)
        else:
            try:
                translator = _get_translator(engine, source, target)
                if translator and ENGINES.get(engine, {}).get("has_batch"):
                    batch_results = translator.translate_batch(chunk)
                    if batch_results is None or len(batch_results) != len(chunk):
                        raise ValueError("translate_batch returned unexpected results")
                    result_chunk = batch_results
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
