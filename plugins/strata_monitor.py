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


def _read_key(path: str | None) -> str | None:
    """STRATA_API_KEY from an env file. Read on every poll, so a new key needs no restart."""
    if not path:
        return None
    try:
        for line in Path(path).expanduser().read_text().splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() == "STRATA_API_KEY":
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
    Only numbers and the model name are passed on: this dashboard has no login.
    """
    name = "strata_monitor"
    interval = 2

    def __init__(self, config: dict) -> None:
        cfg = config.get("strata", {})
        self._url = cfg.get("base_url", "http://127.0.0.1:8080").rstrip("/") + "/metrics"
        self._key_file = cfg.get("key_file")

    def _fetch(self) -> dict:
        headers = {"Accept": "application/json"}
        key = _read_key(self._key_file)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        with urllib.request.urlopen(urllib.request.Request(self._url, headers=headers), timeout=1.5) as resp:
            return json.loads(resp.read())

    async def collect(self) -> dict:
        try:
            raw = await asyncio.get_running_loop().run_in_executor(None, self._fetch)
            return self._summary(raw)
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
