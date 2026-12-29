import asyncio
import json
import logging
import urllib.error
import urllib.request
from pathlib import Path

from core.collector import BaseCollector, Threshold

log = logging.getLogger(__name__)

_EMPTY = {
    "state":               None,   # see StrataMonitor
    "model":               None,
    "tokens_per_s":        None,   # while writing
    "prompt_tokens_per_s": None,   # while reading
    "prompt_read":         None,
    "prompt_total":        None,
    "queued":              0,
    "vram_hit_pct":        None,   # last finished request
    "last_tokens_per_s":   None,   # last finished request
    "experts_in_vram":     None,
    "experts_total":       None,
    "requests_total":      0,
}


def _read_key(path: str | None, wanted: str) -> str | None:
    """A key from an env file. Read on every poll, so a new key needs no restart."""
    if not path:
        return None
    try:
        for line in Path(path).expanduser().read_text().splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() == wanted:
                return value.strip().strip("\"'") or None
    except OSError as exc:
        log.debug("strata key file: %s", exc)
    return None


def _refused(exc: Exception) -> bool:
    return isinstance(getattr(exc, "reason", exc), ConnectionRefusedError)


class StrataMonitor(BaseCollector):
    """Strata's GET /metrics (JSON; field names as of 0.2.44).

    state: not_running (nothing listens: normal), unauthorized, error, or the
    server's own word: idle, reading, generating, unloaded.

    With strata.llama_swap_url set, llama-swap runs the engines, Strata among
    them. state is then also no_model, or starting, ready, stopping for an
    engine without figures of its own. Strata's figures come from its own port,
    which /running names: a request through llama-swap would load the model or
    keep it from being unloaded.

    Only numbers and the model name are passed on: this dashboard has no login.
    """
    name = "strata_monitor"
    interval = 2

    def __init__(self, config: dict) -> None:
        cfg = config.get("strata", {})
        self._url = cfg.get("base_url", "http://127.0.0.1:8080").rstrip("/") + "/metrics"
        self._swap = (cfg.get("llama_swap_url") or "").rstrip("/")
        self._key_file = cfg.get("key_file")
        self._key_name = cfg.get("key_name") or "STRATA_API_KEY"

    def _get(self, url: str, with_key: bool = True) -> dict:
        headers = {"Accept": "application/json"}
        key = _read_key(self._key_file, self._key_name) if with_key else None
        if key:
            headers["Authorization"] = f"Bearer {key}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=1.5) as resp:
            return json.loads(resp.read())

    def _fetch(self) -> dict:
        if not self._swap:
            return self._summary(self._get(self._url))
        running = self._get(f"{self._swap}/running")["running"]
        if not running:
            return {**_EMPTY, "state": "no_model"}
        engine = running[0]                              # one GPU model at a time
        if engine["state"] == "ready":
            try:
                raw = self._get(f"{engine['proxy']}/metrics", with_key=False)
                if raw.get("live"):
                    return {**self._summary(raw), "model": engine["model"]}
            except (OSError, ValueError, AttributeError):
                pass                                     # not Strata: no such figures
        return {**_EMPTY, "state": engine["state"], "model": engine["model"]}

    async def collect(self) -> dict:
        try:
            return await asyncio.get_running_loop().run_in_executor(None, self._fetch)
        except urllib.error.HTTPError as exc:
            return {**_EMPTY, "state": "unauthorized" if exc.code in (401, 403) else "error"}
        except Exception as exc:
            if _refused(exc):
                return {**_EMPTY, "state": "not_running"}
            log.debug("strata fetch %s: %s", self._url, exc)
            return {**_EMPTY, "state": "error"}

    @staticmethod
    def _summary(raw: dict) -> dict:
        engine = raw.get("engine") or {}
        live = raw.get("live") or {}
        last = (raw.get("requests") or [{}])[0]          # newest first
        hit = last.get("hit_rate")
        return {
            "state":               live.get("state") or "error",
            "model":               engine.get("model"),
            "tokens_per_s":        live.get("tok_s"),
            "prompt_tokens_per_s": live.get("prefill_tok_s_mean"),
            "prompt_read":         live.get("prompt_read"),
            "prompt_total":        live.get("prompt_total"),
            "queued":              live.get("queued") or 0,
            "vram_hit_pct":        None if hit is None else round(hit * 100, 1),
            "last_tokens_per_s":   last.get("decode_tok_s"),
            "experts_in_vram":     engine.get("expert_slots"),
            "experts_total":       engine.get("experts"),
            "requests_total":      (raw.get("totals") or {}).get("requests") or 0,
        }

    def thresholds(self) -> list[Threshold]:
        return []
