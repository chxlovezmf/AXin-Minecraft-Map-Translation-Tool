"""Thread-safe, provider-reported usage and per-position diagnostics."""

from collections import Counter
import threading
import time


def usage_tokens(usage):
    """Normalize provider usage once; absent/invalid fields stay unknown."""
    usage = usage if isinstance(usage, dict) else {}
    prompt_details = usage.get("prompt_tokens_details")
    output_details = usage.get("completion_tokens_details")
    fields = {"input_tokens": usage.get("prompt_tokens"),
              "output_tokens": usage.get("completion_tokens"),
              "server_cached_tokens": usage.get("prompt_cache_hit_tokens",
                  prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else None),
              "reasoning_tokens": output_details.get("reasoning_tokens") if isinstance(output_details, dict) else None}
    return {key: value if type(value) is int and value >= 0 else None for key, value in fields.items()}


class TranslationStats:
    def __init__(self, positions, engine=None):
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.data = dict(positions=positions, unique=0, local_cache_positions=0,
                         requests=0, retries=0, prompt_characters=0, review_items=0,
                         input_tokens=None, output_tokens=None, server_cached_tokens=None,
                         reasoning_tokens=None, usage_responses=0)
        self.field_responses = Counter()
        self.failures = {}
        self.requests = []
        if engine is not None:
            self.data["engine"] = engine
        if engine == "DeepL":
            self.data.update(billed_characters=0, billed_character_responses=0)

    def add(self, **values):
        with self.lock:
            for key, value in values.items():
                self.data[key] = (self.data.get(key) or 0) + value

    def response(self, data):
        usage = data.get("usage")
        if not isinstance(usage, dict):
            return
        values = {}
        fields = usage_tokens(usage)
        for key, value in fields.items():
            if type(value) is int and value >= 0:
                values[key] = value
        with self.lock:
            self.field_responses.update(values.keys())
        self.add(usage_responses=1, **values)

    def deepl_response(self, billed_characters):
        if type(billed_characters) is int and billed_characters >= 0:
            self.add(billed_characters=billed_characters, billed_character_responses=1)

    def snapshot(self):
        with self.lock:
            result = dict(self.data, elapsed_seconds=round(time.monotonic() - self.started, 3),
                        usage_complete=self.data["usage_responses"] == self.data["requests"],
                        failure_counts=dict(Counter(self.failures.values())),
                        failures=dict(self.failures), request_log=list(self.requests),
                        usage_field_responses=dict(self.field_responses))
            if self.data.get("engine") == "DeepL":
                reported = self.data["billed_character_responses"]
                result.update(token_metrics_applicable=False, usage_complete=None,
                              billed_characters_complete=reported == self.data["requests"])
                if self.data["requests"] and not reported:
                    result["billed_characters"] = None
            return result


def failure_kind(message):
    if any(word in message for word in ("占位符", "格式码", "ID", "JSON", "响应格式", "content")):
        return "format"
    if any(word in message for word in ("HTTP", "网络", "请求失败", "超时")):
        return "request"
    return "unknown"
