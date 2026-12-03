"""Three-tier Gemini/Gemma fallback router for deterministic GO Transit advisory interpretation."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import ClientSession, ClientTimeout

from config import GEMINI_API_KEY, GEMINI_MODEL_CHAIN
from db import hash_advisory_text

GEMINI_ENDPOINT_TMPL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")

VALID_CATEGORIES = frozenset(
    {
        "service_suspension",
        "bus_replacement",
        "stop_relocation",
        "accessibility",
        "station_access",
        "service_adjustment",
        "unrelated_corridor",
        "boilerplate",
    }
)
VALID_SEVERITIES = frozenset({"critical", "warning", "info", "ignore"})

_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "index": {"type": "INTEGER"},
                    "category": {
                        "type": "STRING",
                        "enum": sorted(VALID_CATEGORIES),
                    },
                    "severity": {
                        "type": "STRING",
                        "enum": sorted(VALID_SEVERITIES),
                    },
                    "affected_corridors": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                    },
                    "affected_stations": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                    },
                    "suspended_stations": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                    },
                    "summary": {"type": "STRING"},
                    "action_needed": {"type": "STRING"},
                },
                "required": [
                    "index",
                    "category",
                    "severity",
                    "affected_corridors",
                    "affected_stations",
                    "suspended_stations",
                    "summary",
                    "action_needed",
                ],
            },
        }
    },
    "required": ["items"],
}

_SYSTEM_PROMPT = (
    "You classify GO Transit station advisories into deterministic structured JSON.\n"
    "Rules:\n"
    "- Use only provided corridor codes and station codes.\n"
    "- category: 'service_suspension' (station/line closed or no train service), "
    "'bus_replacement' (trains replaced by shuttle/GO buses or TTC connections), "
    "'stop_relocation' (ONLY when a bus stop, bus loop, or boarding bay is moved to another location), "
    "'accessibility' (elevator/ramp/accessible access out of service), "
    "'station_access' (tunnel/entrance/walkway/parking closure, narrowed platform, building hours, or station construction), "
    "'service_adjustment' (schedule/weekend adjustments), "
    "'boilerplate' (ONLY generic standing safety reminders with no specific construction, closure, or schedule change).\n"
    "- severity: 'critical' (no service / suspension / station skipped), "
    "'warning' (bus replacement / stop moved / elevator out / active disruption), "
    "'info' (advance or minor schedule notice), 'ignore' (generic safety/filler).\n"
    "- affected_corridors: list all mentioned line codes (empty [] if network-wide/unspecified). "
    "If a notice describes a multi-station routing change on a line (e.g., Old Elm to Unionville = ST), include that corridor code.\n"
    "- affected_stations: list all explicitly mentioned station codes.\n"
    "- suspended_stations: ONLY station codes explicitly stated as having NO train or GO Transit service "
    "(e.g. 'no GO Transit service at Milliken, Agincourt and Kennedy' -> ['MK','AG','KE']). "
    "Do NOT add 'UN' when a message only says 'no GO train service to Union Station' from an unnamed origin.\n"
    "- summary: concise, factual 1-sentence commuter takeaway (<= 155 chars), no emojis. "
    "Always preserve any suspended/skipped station names; for 'no GO train service to Union Station' without a named origin, write 'No GO train service from this station to Union Station today...'.\n"
    "- action_needed: short phrase like 'Use TTC / GO Bus', 'Use north elevator', or '' if none."
)


def pick_corridor_anchors(catalog: dict[str, Any] | None) -> dict[str, str]:
    """Select one actively serviced non-Union station per corridor for line-level notices."""
    anchors: dict[str, str] = {}
    for corr in (catalog or {}).get("corridors") or []:
        c_code = str(corr.get("code") or "").strip().upper()
        if not c_code:
            continue
        active = [
            str(s.get("code") or "").strip().upper()
            for s in (corr.get("stops") or [])
            if s.get("code") and str(s.get("code")).upper() != "UN" and not s.get("historical")
        ]
        if len(active) >= 2:
            anchors[c_code] = active[1]
        elif active:
            anchors[c_code] = active[0]
    return anchors


def is_safety_boilerplate(msg: str) -> bool:
    """Detect short standalone safety disclaimers locally without spending LLM quota."""
    text = " ".join(str(msg or "").split())
    if len(text) > 180:
        return False
    low = text.lower()
    return (
        low.startswith("for your safety")
        or low.startswith("if you ever feel unsafe")
        or ("yellow line" in low and "construction" not in low and "platform " not in low)
        or "text help to 77777" in low
    )


def _seconds_until_pacific_midnight() -> float:
    now_pt = datetime.now(PACIFIC_TZ)
    next_reset = (now_pt + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    return max(60.0, min(86400.0, (next_reset - now_pt).total_seconds()))


def _strip_json_fences(text: str) -> str:
    s = (text or "").strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", s, flags=re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else s


def _extract_response_text(payload: dict[str, Any]) -> str:
    candidates = payload.get("candidates") or []
    if not candidates:
        return ""
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    chunks: list[str] = []
    for p in parts:
        if p.get("thought"):
            continue
        if isinstance(p.get("text"), str):
            chunks.append(p["text"])
    return "\n".join(chunks).strip()


def _clean_suspended_stations(susp: list[str], raw_text: str) -> list[str]:
    """Never treat 'to Union Station' from an outer station notice as Union Station being closed."""
    cleaned = list(susp or [])
    if "UN" in cleaned:
        low = str(raw_text or "")
        if re.search(r"\bto\s+union\b", low, re.I) and not re.search(r"\b(?:at|from)\s+union\b", low, re.I):
            cleaned = [s for s in cleaned if s != "UN"]
    return cleaned


def _sanitize_item(
    raw_item: dict[str, Any],
    raw_text: str,
    valid_corridors: set[str],
    valid_stations: set[str],
    model_used: str,
) -> dict[str, Any]:
    cat = str(raw_item.get("category") or "service_adjustment").strip().lower()
    if cat not in VALID_CATEGORIES:
        cat = "service_adjustment"
    sev = str(raw_item.get("severity") or "info").strip().lower()
    if sev not in VALID_SEVERITIES:
        sev = "info"

    corrs: list[str] = []
    for c in raw_item.get("affected_corridors") or []:
        cu = str(c or "").strip().upper()
        if cu and (not valid_corridors or cu in valid_corridors) and cu not in corrs:
            corrs.append(cu)

    stats: list[str] = []
    for s in raw_item.get("affected_stations") or []:
        su = str(s or "").strip().upper()
        if su and (not valid_stations or su in valid_stations) and su not in stats:
            stats.append(su)

    susp: list[str] = []
    for s in raw_item.get("suspended_stations") or []:
        su = str(s or "").strip().upper()
        if su and (not valid_stations or su in valid_stations) and su not in susp:
            susp.append(su)
            if su not in stats:
                stats.append(su)
    susp = _clean_suspended_stations(susp, raw_text)

    summary = " ".join(str(raw_item.get("summary") or "").split())[:165] or raw_text[:165]
    action = " ".join(str(raw_item.get("action_needed") or "").split())[:100]

    return {
        "msg_hash": hash_advisory_text(raw_text),
        "raw_text": raw_text,
        "category": cat,
        "severity": sev,
        "affected_corridors": corrs,
        "affected_stations": stats,
        "suspended_stations": susp,
        "summary": summary,
        "action_needed": action,
        "model_used": model_used,
    }


def build_structured_advisories(
    raw_messages: list[str],
    cached_by_hash: dict[str, dict[str, Any]],
    corridors: str | set[str] | list[str] | tuple[str, ...],
    stations: str | set[str] | list[str] | tuple[str, ...],
    anchor_messages: list[str] | None = None,
    station_messages: list[str] | None = None,
    station_name: str = "",
) -> list[dict[str, Any]]:
    """Combine station-origin, site, and corridor-anchor notices with route-aware severity escalation."""
    corr_set = (
        {corridors.strip().upper()}
        if isinstance(corridors, str)
        else {str(c).strip().upper() for c in (corridors or []) if c}
    )
    stat_set = (
        {stations.strip().upper()}
        if isinstance(stations, str)
        else {str(s).strip().upper() for s in (stations or []) if s}
    )
    out: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()

    def _resolve(text: str) -> dict[str, Any]:
        mhash = hash_advisory_text(text)
        cached = cached_by_hash.get(mhash)
        if cached:
            item = dict(cached)
            item["suspended_stations"] = _clean_suspended_stations(item.get("suspended_stations") or [], text)
            return item
        if is_safety_boilerplate(text):
            return {
                "msg_hash": mhash,
                "raw_text": text,
                "category": "boilerplate",
                "severity": "ignore",
                "affected_corridors": [],
                "affected_stations": [],
                "suspended_stations": [],
                "summary": text,
                "action_needed": "",
                "model_used": "local_filter",
            }
        return {
            "msg_hash": mhash,
            "raw_text": text,
            "category": "service_adjustment",
            "severity": "info",
            "affected_corridors": [],
            "affected_stations": [],
            "suspended_stations": [],
            "summary": text,
            "action_needed": "",
            "model_used": "raw",
        }

    def _apply_route_context(item: dict[str, Any], from_station_board: bool = False) -> None:
        aff_s = {s.upper() for s in (item.get("affected_stations") or [])}
        susp_s = {s.upper() for s in _clean_suspended_stations(item.get("suspended_stations") or [], item.get("raw_text", ""))}
        if from_station_board and station_name and item.get("summary"):
            item["summary"] = re.sub(r"\bthis station\b", station_name, item["summary"], flags=re.I)
        hit_suspended = bool(stat_set & susp_s) or (
            from_station_board and item.get("category") == "service_suspension"
        )
        if hit_suspended:
            item["severity"] = "critical"
            item["category"] = "service_suspension"
            item["station_impact"] = "suspended"
            if not item.get("action_needed"):
                item["action_needed"] = "No GO service"
        else:
            item["station_impact"] = ""
        item["station_match"] = from_station_board or bool(stat_set & (aff_s | susp_s))

    # 1. Direct station-sign messages (origin station is guaranteed to be user's endpoint)
    for raw in station_messages or []:
        text = str(raw or "").strip()
        if not text:
            continue
        mhash = hash_advisory_text(text)
        if mhash in seen_hashes:
            continue
        seen_hashes.add(mhash)

        item = _resolve(text)
        aff_c = {c.upper() for c in (item.get("affected_corridors") or [])}
        if item["category"] == "boilerplate" or item["severity"] == "ignore":
            relevant = False
        elif aff_c and not (corr_set & aff_c):
            relevant = False
        else:
            relevant = True
        item["is_relevant"] = relevant
        _apply_route_context(item, from_station_board=relevant)
        out.append(item)

    # 2. Additional direct notices (site_notices / legacy raw_messages)
    for raw in raw_messages or []:
        text = str(raw or "").strip()
        if not text:
            continue
        mhash = hash_advisory_text(text)
        if mhash in seen_hashes:
            continue
        seen_hashes.add(mhash)

        item = _resolve(text)
        aff_c = {c.upper() for c in (item.get("affected_corridors") or [])}
        aff_s = {s.upper() for s in (item.get("affected_stations") or [])}
        if item["category"] == "boilerplate" or item["severity"] == "ignore":
            relevant = False
        elif not aff_c and not aff_s:
            relevant = True
        else:
            relevant = bool(corr_set & aff_c) or bool(stat_set & aff_s)
        item["is_relevant"] = relevant
        _apply_route_context(item, from_station_board=False)
        out.append(item)

    # 3. Corridor-anchor notices (only surface if tied to user's corridor or stations)
    for raw in anchor_messages or []:
        text = str(raw or "").strip()
        if not text:
            continue
        mhash = hash_advisory_text(text)
        if mhash in seen_hashes:
            continue
        seen_hashes.add(mhash)

        item = _resolve(text)
        if item["category"] == "boilerplate" or item["severity"] == "ignore":
            continue
        aff_c = {c.upper() for c in (item.get("affected_corridors") or [])}
        aff_s = {s.upper() for s in (item.get("affected_stations") or [])}
        susp_s = {s.upper() for s in (item.get("suspended_stations") or [])}
        if not (bool(corr_set & aff_c) or bool(stat_set & (aff_s | susp_s))):
            continue
        item["is_relevant"] = True
        _apply_route_context(item, from_station_board=False)
        out.append(item)

    return out


class AdvisoryInterpreter:
    """Content-hashed batch advisory interpreter with 3-tier Gemini/Gemma fallback."""

    def __init__(
        self,
        session: ClientSession,
        api_key: str | None = None,
        model_chain: tuple[str, ...] | None = None,
    ) -> None:
        self.session = session
        self.api_key = (GEMINI_API_KEY if api_key is None else api_key).strip()
        self.model_chain = model_chain or GEMINI_MODEL_CHAIN
        self._cooldown_until: dict[str, float] = {}
        self.last_model_used: str | None = None
        self.last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _is_in_cooldown(self, model: str, now_m: float) -> bool:
        return now_m < self._cooldown_until.get(model, 0.0)

    def _set_cooldown(self, model: str, seconds: float) -> None:
        self._cooldown_until[model] = time.monotonic() + seconds

    def _build_prompt_context(
        self,
        batch: list[str],
        catalog: dict[str, Any] | None,
    ) -> tuple[str, set[str], set[str]]:
        corridors = (catalog or {}).get("corridors") or []
        stations = (catalog or {}).get("stations") or {}
        corr_lines = [f"{c['code']}={c['name']}" for c in corridors if c.get("code") and c.get("name")]
        stat_lines = [f"{k}={v.get('name', k)}" for k, v in sorted(stations.items())]
        valid_corridors = {c["code"].upper() for c in corridors if c.get("code")}
        valid_stations = {k.upper() for k in stations.keys()}

        numbered = [{"index": i, "text": msg} for i, msg in enumerate(batch)]
        user_prompt = (
            f"Corridors: {', '.join(corr_lines)}\n"
            f"Stations: {', '.join(stat_lines)}\n"
            f"Classify each advisory below:\n{json.dumps(numbered, ensure_ascii=False)}"
        )
        return user_prompt, valid_corridors, valid_stations

    def _build_request_body(
        self,
        model: str,
        user_prompt: str,
        include_thinking: bool = True,
    ) -> dict[str, Any]:
        is_gemma = model.lower().startswith("gemma-")
        if is_gemma:
            gemma_prompt = (
                f"{_SYSTEM_PROMPT}\n\n"
                'Respond ONLY with raw JSON matching {"items": [{"index": 0, "category": "...", '
                '"severity": "...", "affected_corridors": [], "affected_stations": [], '
                '"suspended_stations": [], "summary": "...", "action_needed": "..."}]}.\n\n'
                f"{user_prompt}"
            )
            return {
                "contents": [{"role": "user", "parts": [{"text": gemma_prompt}]}],
                "generationConfig": {"temperature": 0.0, "maxOutputTokens": 1200},
            }

        gen_cfg: dict[str, Any] = {
            "temperature": 0.0,
            "responseMimeType": "application/json",
            "responseSchema": _RESPONSE_SCHEMA,
        }
        if include_thinking and (model.startswith("gemini-4") or model.startswith("gemini-3")):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "low"}

        return {
            "systemInstruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_cfg,
        }

    async def _call_model(
        self,
        model: str,
        batch: list[str],
        catalog: dict[str, Any] | None,
    ) -> list[dict[str, Any]] | None:
        user_prompt, valid_corridors, valid_stations = self._build_prompt_context(batch, catalog)
        url = GEMINI_ENDPOINT_TMPL.format(model=model)
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

        for include_thinking in (True, False):
            body = self._build_request_body(model, user_prompt, include_thinking=include_thinking)
            try:
                async with self.session.post(
                    url,
                    headers=headers,
                    json=body,
                    timeout=ClientTimeout(total=18.0),
                ) as resp:
                    raw_resp = await resp.text()
                    if resp.status in (401, 403):
                        self.last_error = f"Auth failed ({resp.status})"
                        # Invalid API key applies to all tiers; cool down all models briefly
                        for m in self.model_chain:
                            self._set_cooldown(m, 900.0)
                        return None
                    if resp.status == 429:
                        low = raw_resp.lower()
                        if "perday" in low or "per_day" in low or "requests per day" in low:
                            self._set_cooldown(model, _seconds_until_pacific_midnight())
                        else:
                            self._set_cooldown(model, 65.0)
                        self.last_error = f"{model} rate-limited (429)"
                        return None
                    if resp.status == 400 and include_thinking and "thinking" in raw_resp.lower():
                        continue
                    if resp.status == 404 or resp.status == 400:
                        self._set_cooldown(model, 3600.0)
                        self.last_error = f"{model} rejected request ({resp.status})"
                        return None
                    if resp.status >= 500:
                        self._set_cooldown(model, 120.0)
                        self.last_error = f"{model} upstream error ({resp.status})"
                        return None
                    resp.raise_for_status()
                    data = json.loads(raw_resp)
            except Exception as exc:
                self._set_cooldown(model, 120.0)
                self.last_error = f"{model} error: {exc}"
                return None

            text = _strip_json_fences(_extract_response_text(data))
            if not text:
                self.last_error = f"{model} returned empty text"
                return None
            try:
                parsed = json.loads(text)
            except Exception as exc:
                self.last_error = f"{model} invalid JSON: {exc}"
                return None

            items_raw = parsed.get("items") if isinstance(parsed, dict) else parsed
            if not isinstance(items_raw, list):
                self.last_error = f"{model} unexpected JSON shape"
                return None

            by_idx: dict[int, dict[str, Any]] = {}
            for pos, it in enumerate(items_raw):
                if not isinstance(it, dict):
                    continue
                idx = it.get("index", pos)
                try:
                    idx_i = int(idx)
                except Exception:
                    idx_i = pos
                if 0 <= idx_i < len(batch):
                    by_idx[idx_i] = _sanitize_item(it, batch[idx_i], valid_corridors, valid_stations, model)

            if not by_idx:
                self.last_error = f"{model} returned no usable items"
                return None

            self.last_model_used = model
            self.last_error = None
            return [by_idx[i] for i in sorted(by_idx)]

        return None

    async def interpret_messages(
        self,
        messages: list[str],
        catalog: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Interpret unseen messages locally (boilerplate) or via the 3-tier fallback router."""
        out: list[dict[str, Any]] = []
        to_classify: list[str] = []
        seen_norm: set[str] = set()

        for raw in messages:
            text = str(raw or "").strip()
            if not text:
                continue
            mhash = hash_advisory_text(text)
            if mhash in seen_norm:
                continue
            seen_norm.add(mhash)

            if is_safety_boilerplate(text):
                out.append(
                    {
                        "msg_hash": mhash,
                        "raw_text": text,
                        "category": "boilerplate",
                        "severity": "ignore",
                        "affected_corridors": [],
                        "affected_stations": [],
                        "summary": text,
                        "action_needed": "",
                        "model_used": "local_filter",
                    }
                )
            else:
                to_classify.append(text)

        if not to_classify or not self.enabled:
            return out

        # Batch up to 10 items per call for Gemini; split to <= 5 if falling back to Gemma (16K TPM cap)
        for i in range(0, len(to_classify), 10):
            chunk = to_classify[i : i + 10]
            now_m = time.monotonic()
            for model in self.model_chain:
                if self._is_in_cooldown(model, now_m):
                    continue
                if model.lower().startswith("gemma-") and len(chunk) > 5:
                    sub_results: list[dict[str, Any]] = []
                    ok = True
                    for j in range(0, len(chunk), 5):
                        sub = await self._call_model(model, chunk[j : j + 5], catalog)
                        if not sub:
                            ok = False
                            break
                        sub_results.extend(sub)
                    if ok and sub_results:
                        out.extend(sub_results)
                        break
                else:
                    res = await self._call_model(model, chunk, catalog)
                    if res:
                        out.extend(res)
                        break

        return out
