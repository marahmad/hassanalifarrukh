import hmac
import json
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import requests
from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from groq import Groq

from src.admin_auth import (
    generate_admin_session_token,
    is_admin_authenticated,
    render_admin_login_html,
)
from src.alerts import (
    answer_telegram_callback,
    edit_telegram_message,
    is_telegram_alerts_enabled,
    notify_consultation_lead,
    notify_new_signup,
    notify_payment_submitted,
    notify_paywall_hit,
    send_telegram_alert,
)
from src.chat_frontend import render_chat_html
from src.config import (
    ACCOUNT_TITLE,
    ADMIN_PASSWORD,
    ADMIN_PHONE,
    ALLIED_BANK,
    ALLIED_BANK_ACCOUNT,
    CHAT_HISTORY_CONTEXT_MESSAGES,
    CHAT_HISTORY_UI_LIMIT,
    EASYPAISA,
    EASYPAISA_NUMBER,
    FREE_TRIAL_QUESTIONS,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    GROQ_API_KEY,
    JAZZCASH,
    MONTHLY_PRICE_PKR,
    PENDING_TRX_GRACE_QUESTIONS,
    RAAST_ID,
    RAAST_ID_NUMBER,
    SIGNUP_REFERRAL_BONUS_QUESTIONS,
    STARTER_DAYS,
    STARTER_PRICE_PKR,
    TELEGRAM_CHAT_ID,
    TELEGRAM_WEBHOOK_SECRET,
    VERIFY_TOKEN,
    WHATSAPP_PHONE_NUMBER_ID,
    WHATSAPP_TOKEN,
)
from src.dashboard import render_dashboard_html
from src.database import (
    PKT_TZ,
    activate_user,
    apply_referral_code,
    can_user_chat,
    complete_chat_turn,
    create_conversation,
    delete_conversation,
    delete_user_completely,
    evaluate_user_access,
    get_chat_conversations,
    get_feedback_summary,
    get_or_create_google_user,
    get_or_create_user,
    get_payment_by_trx,
    get_recent_chat_history,
    get_referral_stats,
    get_subscriber_phones,
    get_system_metrics,
    get_user_by_identifier,
    get_user_conversation,
    get_user_streak,
    get_user_trial_limit,
    grant_bonus_messages,
    grant_pending_trx_grace,
    import_guest_preview_turn,
    init_db,
    link_phone_to_user,
    list_user_conversations,
    mark_welcome_sent,
    record_chat_feedback,
    record_coaching_lead,
    record_user_query,
    reject_payment_by_trx,
    save_chat_message,
    submit_trx_id,
    update_conversation,
    update_user_memory_summary,
)
from src.emailer import (
    is_email_notifications_enabled,
    notify_user_activated_email,
    notify_user_bonus_email,
)
from src.knowledge_base import build_rag_search_query, search_knowledge
from src.persona import _detect_single_text_language, build_hassan_chat_messages, build_hassan_prompt
from src.phone_utils import (
    format_pk_phone_display,
    is_canonical_pk_phone,
    is_synthetic_user_id,
    is_valid_email,
    normalize_email,
    normalize_pk_phone,
    normalize_pk_phone_or_none,
)
from src.user_auth import (
    OAUTH_STATE_COOKIE,
    clear_user_session_cookie,
    generate_oauth_state,
    get_authenticated_user_id,
    has_used_guest_preview,
    is_https_request,
    is_valid_bridge_request,
    set_guest_preview_cookie,
    set_oauth_state_cookie,
    set_user_session_cookie,
    verify_google_id_token,
    verify_oauth_state,
)
from src.whatsapp_client import send_whatsapp_text

app = FastAPI(title="Hassan Ali Farrukh AI Assistant")
init_db()

# Initialize Groq Client with explicit timeout so no hung upstream call can stall a worker
groq_client = Groq(api_key=GROQ_API_KEY, timeout=25.0, max_retries=1) if GROQ_API_KEY else None

PENDING_REF_COOKIE = "pending_ref"


GROQ_FALLBACK_MODELS = [
    ("openai/gpt-oss-120b", True),
    ("qwen/qwen3.8-27b", False),
    ("openai/gpt-oss-20b", True),
]

GROQ_WHISPER_MODELS = [
    "whisper-large-v3-turbo",
    "whisper-large-v3",
]

# Active fast non-reasoning model first so memory cards succeed on 1st attempt without dead-model failover
GROQ_MEMORY_MODELS = [
    ("qwen/qwen3.8-27b", False),
    ("openai/gpt-oss-20b", True),
]

_RATE_LIMIT_LOCK = threading.Lock()
_GUEST_PREVIEW_HITS: dict[str, list[float]] = {}
_TRANSCRIBE_HITS: dict[str, list[float]] = {}
GUEST_PREVIEW_MAX_PER_IP_24H = 2
TRANSCRIBE_MAX_PER_IP_1H = 20
MAX_AUDIO_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB (~3+ min compressed mobile voice)


def _client_ip(request: Request) -> str:
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    if fwd:
        return fwd
    return request.client.host if request.client else "unknown"


def _allow_rate_limited(bucket: dict[str, list[float]], key: str, max_hits: int, window_sec: int) -> bool:
    now = time.time()
    cutoff = now - window_sec
    with _RATE_LIMIT_LOCK:
        # Keep memory bounded if scanned by many IPs
        if len(bucket) > 2000:
            stale = [k for k, ts_list in bucket.items() if not ts_list or ts_list[-1] < cutoff]
            for k in stale:
                bucket.pop(k, None)
        hits = [t for t in bucket.get(key, []) if t >= cutoff]
        if len(hits) >= max_hits:
            bucket[key] = hits
            return False
        hits.append(now)
        bucket[key] = hits
        return True


_MEMORY_LOCKS_GUARD = threading.Lock()
_USER_MEMORY_LOCKS: dict[str, threading.Lock] = {}

_MEMORY_CUE_RE = re.compile(
    r"\b("
    r"remember|yaad\s*rakh|forget|bhool\s*ja|mat\s*yaad|delete\s+my\s+memory|clear\s+my\s+memory|"
    r"my\s+name|mera\s+naam|my\s+age|saal\s+ka|years?\s+old|yo\b|"
    r"i\s+live|rehta|rehti|city|karachi|lahore|islamabad|rawalpindi|pindi|multan|faisalabad|peshawar|quetta|"
    r"saudi|dubai|uae|uk|usa|canada|australia|"
    r"i\s+work|job|salary|business|startup|agency|freelanc|student|studying|graduate|degree|exam|acca|css|mdcat|fsc|o\s*level|a\s*level|"
    r"married|unmarried|wife|husband|shaadi|parents|mother|father|brothers?|family|gym|weight|goal|plan"
    r")\b",
    re.IGNORECASE,
)


def _get_user_memory_lock(user_id: str) -> threading.Lock:
    with _MEMORY_LOCKS_GUARD:
        if len(_USER_MEMORY_LOCKS) > 2000:
            _USER_MEMORY_LOCKS.clear()
        lock = _USER_MEMORY_LOCKS.get(user_id)
        if lock is None:
            lock = threading.Lock()
            _USER_MEMORY_LOCKS[user_id] = lock
        return lock


def _should_refresh_memory(total_queries: int, user_text: str = "") -> bool:
    """
    ChatGPT-style memory refresh trigger (always async, 0ms latency):
    - Triggers immediately on turns 1, 2, 4, and every 3rd turn thereafter (7, 10, 13...).
    - Also triggers immediately on ANY turn (including 3, 5, 6, 8...) with explicit remember/forget
      cues or substantive non-boilerplate text (>= 18 chars) so personal facts are never missed.
    """
    if total_queries <= 0:
        return False
    txt = (user_text or "").strip()
    if txt and _MEMORY_CUE_RE.search(txt):
        return True
    if txt:
        low = txt.lower()
        if low.startswith("daily check-in"):
            return False
        if len(txt) >= 18 and not _is_pure_greeting(txt) and not _is_meta_or_ack_turn(txt):
            return True
    if total_queries in (1, 2, 4):
        return True
    return total_queries >= 7 and (total_queries - 4) % 3 == 0


def _schedule_memory_update(
    user_id: str,
    existing_memory: str,
    history: list[dict],
    user_text: str,
    ai_reply: str,
    total_queries: int,
) -> None:
    """
    Refreshes a user's cross-chat long-term memory card asynchronously on a daemon thread
    with a per-user lock and fresh DB read (prevents quick-reply overwrite races) — 0ms latency.
    Captures verified personal facts, constraints, goals, AND explicit remember/forget updates.
    """
    if not groq_client or not user_id:
        return
    if not _should_refresh_memory(total_queries, user_text):
        return

    recent_snippet_lines = []
    for turn in (history or [])[-8:]:
        r = "User" if turn.get("role") == "user" else "Assistant"
        recent_snippet_lines.append(f"{r}: {(turn.get('content') or '')[:260]}")
    recent_snippet_lines.append(f"User: {(user_text or '')[:400]}")
    recent_snippet_lines.append(f"Assistant: {(ai_reply or '')[:300]}")
    transcript_block = "\n".join(recent_snippet_lines)

    def _worker():
        lock = _get_user_memory_lock(user_id)
        with lock:
            latest_mem = existing_memory or ""
            try:
                fresh_u = get_user_by_identifier(user_id)
                if fresh_u is not None:
                    latest_mem = (fresh_u.get("memory_summary") or "").strip()
            except Exception:
                pass

            prompt = (
                "Update this user's cross-chat long-term profile memory card based ONLY on verified facts they shared.\n"
                "Rules:\n"
                "- Output 2 to 8 concise plain-text bullet facts starting with '- ' (max 850 characters total, NO markdown bolding or headers).\n"
                "- Capture concrete personal facts: gender (if clear), age, city/living setup, job/business/studies/exams, skills, core struggles/goals, hard constraints (e.g. lives with mother, cannot relocate), preferences, and active commitments.\n"
                "- Preserve still-valid facts from Existing Memory, merge/update any changed facts, and add newly revealed facts. Never guess or invent facts.\n"
                "- If the user explicitly asked to forget or correct a specific fact, remove or update it cleanly.\n"
                "- If the user explicitly asked to clear/forget ALL memory about them, output exactly: CLEAR\n"
                "- If Existing Memory is empty and the user has NOT shared ANY concrete personal fact or struggle yet (e.g. only said 'Hi' or 'What is life'), output exactly: NONE\n\n"
                f"Existing Memory:\n{latest_mem or '(none yet)'}\n\n"
                f"Recent Conversation:\n{transcript_block}\n\n"
                "Updated Memory Card:"
            )
            for model_id, supports_effort in GROQ_MEMORY_MODELS:
                try:
                    kwargs = {
                        "model": model_id,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.2,
                        "max_completion_tokens": 550 if supports_effort else 320,
                    }
                    if supports_effort:
                        kwargs["reasoning_effort"] = "low"
                    try:
                        resp = groq_client.chat.completions.create(**kwargs)
                    except TypeError:
                        kwargs.pop("reasoning_effort", None)
                        kwargs["max_tokens"] = kwargs.pop("max_completion_tokens")
                        resp = groq_client.chat.completions.create(**kwargs)

                    summary = _sanitize_ai_reply((resp.choices[0].message.content or "").strip(), strip_lists=False)
                    low = summary.lower().strip(".! ")
                    if low == "clear":
                        update_user_memory_summary(user_id, "", allow_empty=True)
                        return
                    if low in ("", "none", "n/a", "(none yet)", "no personal facts", "no facts yet"):
                        return
                    if len(summary) >= 12:
                        update_user_memory_summary(user_id, summary[:950])
                        return
                except Exception as e:
                    print(f"[Memory Summary Warning] {model_id} failed for {user_id}: {e}")
                    continue

    threading.Thread(target=_worker, daemon=True).start()


def _schedule_conversation_title(user_id: str, conversation_id: str, user_text: str, ai_reply: str) -> None:
    """Refines a brand-new conversation's title asynchronously into a crisp 3–5 word ChatGPT-style title."""
    if not groq_client or not user_id or not conversation_id:
        return
    u_clean = (user_text or "").strip()
    if len(u_clean) < 12:
        return

    def _worker():
        prompt = (
            "Write a crisp 2 to 5 word sidebar title for this conversation (like ChatGPT).\n"
            "Rules:\n"
            "- Plain text only, NO quotes, NO emojis, NO punctuation at the end, max 42 characters.\n"
            "- Capture the core topic (e.g. 'ACCA Exam Prep', 'Gym & Routine Plan', 'Setting Friend Boundaries').\n\n"
            f"User: {u_clean[:280]}\n"
            f"Assistant: {(ai_reply or '')[:220]}\n\n"
            "Title:"
        )
        for model_id, supports_effort in GROQ_MEMORY_MODELS:
            try:
                kwargs = {
                    "model": model_id,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.3,
                    "max_completion_tokens": 80 if supports_effort else 32,
                }
                if supports_effort:
                    kwargs["reasoning_effort"] = "low"
                try:
                    resp = groq_client.chat.completions.create(**kwargs)
                except TypeError:
                    kwargs.pop("reasoning_effort", None)
                    kwargs["max_tokens"] = kwargs.pop("max_completion_tokens")
                    resp = groq_client.chat.completions.create(**kwargs)

                raw = (resp.choices[0].message.content or "").strip()
                first_line = raw.splitlines()[0] if raw else ""
                clean = re.sub(r"^[\-\*\d\.\s\"'`]+|[\"'`\.!?:;]+$", "", first_line).strip()
                clean = re.sub(r"\s+", " ", clean)[:48]
                if 3 <= len(clean) <= 48 and clean.lower() not in ("title", "new chat", "none"):
                    update_conversation(user_id, conversation_id, title=clean)
                    return
            except Exception as e:
                print(f"[Title Gen Warning] {model_id} failed for {conversation_id}: {e}")
                continue

    threading.Thread(target=_worker, daemon=True).start()


def _stream_ai_reply(messages: list[dict], status: str):
    """
    Yields visible text deltas from Groq with multi-model failover before the first token.
    Falls back seamlessly across GROQ_FALLBACK_MODELS if a model hits 429 before emitting tokens.
    """
    max_completion = 1000 if status == "subscribed" else 750
    last_err = None

    for model_id, supports_effort in GROQ_FALLBACK_MODELS:
        emitted_any = False
        try:
            kwargs = {
                "messages": messages,
                "model": model_id,
                "temperature": 0.75,
                "max_completion_tokens": max_completion,
                "stream": True,
            }
            if supports_effort:
                kwargs["reasoning_effort"] = "low"
            try:
                stream = groq_client.chat.completions.create(**kwargs)
            except TypeError:
                kwargs.pop("reasoning_effort", None)
                kwargs["max_tokens"] = kwargs.pop("max_completion_tokens")
                stream = groq_client.chat.completions.create(**kwargs)

            think_buf = ""
            checking_think = True
            in_think = False
            for chunk in stream:
                if not getattr(chunk, "choices", None):
                    continue
                delta = getattr(chunk.choices[0].delta, "content", None)
                if not delta:
                    continue
                if checking_think:
                    think_buf += delta
                    stripped_buf = think_buf.lstrip()
                    if not stripped_buf:
                        continue
                    if "<think>".startswith(stripped_buf.lower()) and len(stripped_buf) < 7:
                        continue
                    if stripped_buf.lower().startswith("<think>"):
                        checking_think = False
                        in_think = True
                    else:
                        checking_think = False
                        emitted_any = True
                        yield think_buf
                        think_buf = ""
                        continue
                if in_think:
                    if delta not in think_buf:
                        think_buf += delta
                    end_idx = think_buf.lower().find("</think>")
                    if end_idx != -1:
                        in_think = False
                        after = think_buf[end_idx + 8:].lstrip()
                        think_buf = ""
                        if after:
                            emitted_any = True
                            yield after
                    continue
                emitted_any = True
                yield delta
            if emitted_any:
                return
        except Exception as e:
            last_err = e
            print(f"[AI Stream Failover] Model {model_id} failed ({type(e).__name__}): {e}")
            if emitted_any:
                return
            continue

    if last_err is not None:
        raise last_err


def _sse_event(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _call_groq_model(messages: list[dict], model_id: str, max_completion: int, use_reasoning_effort: bool, temperature: float):
    kwargs = {
        "messages": messages,
        "model": model_id,
        "temperature": temperature,
        "max_completion_tokens": max_completion,
    }
    if use_reasoning_effort:
        kwargs["reasoning_effort"] = "low"
    try:
        return groq_client.chat.completions.create(**kwargs)
    except TypeError:
        return groq_client.chat.completions.create(
            messages=messages,
            model=model_id,
            temperature=temperature,
            max_tokens=max_completion,
        )


def _format_pkt_ymd(dt: datetime) -> str:
    """Formats a naive-UTC or aware datetime as YYYY-MM-DD in Pakistan Standard Time (PKT)."""
    aware = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(PKT_TZ).strftime("%Y-%m-%d")


_ROMAN_URDU_FIXUPS = (
    (re.compile(r"\btere\s+ko\b", re.IGNORECASE), "tumhein"),
    (re.compile(r"\btujhpe\b", re.IGNORECASE), "tum pe"),
    (re.compile(r"\btujhe\b", re.IGNORECASE), "tumhein"),
    (re.compile(r"\btere\b", re.IGNORECASE), "tumhare"),
    (re.compile(r"\bteri\b", re.IGNORECASE), "tumhari"),
    (re.compile(r"\btera\b", re.IGNORECASE), "tumhara"),
    (re.compile(r"\btu\b", re.IGNORECASE), "tum"),
    (re.compile(r"\bkar\s+le\b", re.IGNORECASE), "kar lo"),
    (re.compile(r"\bdekh\s+le\b", re.IGNORECASE), "dekh lo"),
    (re.compile(r"\bsamajh\s+le\b", re.IGNORECASE), "samajh lo"),
    (re.compile(r"\bpuch\s+le\b", re.IGNORECASE), "puch lo"),
    (re.compile(r"\brakh\s+le\b", re.IGNORECASE), "rakh lo"),
    (re.compile(r"\blikh\s+le\b", re.IGNORECASE), "likh lo"),
    (re.compile(r"\bsoch\s+le\b", re.IGNORECASE), "soch lo"),
    (re.compile(r"\bsun\s+le\b", re.IGNORECASE), "sun lo"),
    (re.compile(r"\bbana\s+lega\b", re.IGNORECASE), "bana loge"),
    (re.compile(r"\bkar\s+lega\b", re.IGNORECASE), "kar loge"),
    (re.compile(r"\bchahega\b", re.IGNORECASE), "chahoge"),
    (re.compile(r"\bkarega\b", re.IGNORECASE), "karoge"),
    (re.compile(r"\bse\s+dekh\b", re.IGNORECASE), "se dekho"),
    (re.compile(r"\bbhej\s+de\b", re.IGNORECASE), "bhej do"),
    (re.compile(r"\bpriority\s+de\b", re.IGNORECASE), "priority do"),
    (re.compile(r"\bkhayal\s+rakh\b", re.IGNORECASE), "khayal rakho"),
    (re.compile(r"\byaad\s+rakh\b", re.IGNORECASE), "yaad rakho"),
    (re.compile(r"\bna\s+kar\b", re.IGNORECASE), "na karo"),
    (re.compile(r"\bmat\s+kar\b", re.IGNORECASE), "mat karo"),
    (re.compile(r"\bab\s+bata\b", re.IGNORECASE), "ab batao"),
    (re.compile(r"\bbigad\b", re.IGNORECASE), "bigar"),
    (re.compile(r"\bpadhai\b", re.IGNORECASE), "parhai"),
    (re.compile(r"\bpadhna\b", re.IGNORECASE), "parhna"),
    (re.compile(r"\bpadhne\b", re.IGNORECASE), "parhne"),
    (re.compile(r"\bpadho\b", re.IGNORECASE), "parho"),
    (re.compile(r"\bpadh\b", re.IGNORECASE), "parh"),
    (re.compile(r"\bdikkat\b", re.IGNORECASE), "masla"),
    (re.compile(r"\bturant\b", re.IGNORECASE), "foran"),
    (re.compile(r"\bdhyan\b", re.IGNORECASE), "khayal"),
    (re.compile(r"\bsadharan\b", re.IGNORECASE), "seedha"),
    (re.compile(r"\bnishchit\b", re.IGNORECASE), "pakka"),
    (re.compile(r"\bbada\b", re.IGNORECASE), "bara"),
    (re.compile(r"\bbadi\b", re.IGNORECASE), "bari"),
    (re.compile(r"\bbade\b", re.IGNORECASE), "baray"),
    (re.compile(r"\bchhoda\b", re.IGNORECASE), "chhora"),
    (re.compile(r"\bchhodna\b", re.IGNORECASE), "chhorna"),
    (re.compile(r"\bchhod\b", re.IGNORECASE), "chhor"),
)


def _match_case_replace(match: re.Match, replacement: str) -> str:
    src = match.group(0)
    if src and src[0].isupper():
        return replacement[0].upper() + replacement[1:]
    return replacement


def _heading_to_bold(match: re.Match) -> str:
    inner = match.group(1).strip()
    if not inner:
        return ""
    if inner.startswith("**") and inner.endswith("**"):
        return inner
    return f"**{inner}**"


def _format_for_whatsapp(text: str) -> str:
    """Converts standard markdown bold (**x**) and dash bullets (- x) into native WhatsApp formatting."""
    if not text:
        return text
    out = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    out = re.sub(r"(?m)^\s*-\s+", "• ", out)
    return out


def _sanitize_ai_reply(text: str, strip_lists: bool = False) -> str:
    """
    Strips accidental <think> blocks and raw markdown `#` headers (converting headers cleanly to
    standalone bold lines), preserves intentional **bold** and clean bullet/numbered lists for
    scannable replies, and normalizes leaked rough 'tu/tera' pronouns & Hindi spellings in Roman Urdu.
    """
    if not text:
        return text
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"<think>[\s\S]*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^\s*(?:Hassan(?:\s+Ali\s+Farrukh)?(?:\s+AI)?|Assistant)\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?m)^\s{0,3}#{1,6}\s+(.+?)\s*#*$", _heading_to_bold, cleaned)
    if strip_lists:
        cleaned = re.sub(r"(?m)^\s*[-*•]\s+", "", cleaned)
        cleaned = re.sub(r"(?m)^\s*\d+[.)]\s+", "", cleaned)
    else:
        cleaned = re.sub(r"(?m)^\s*[•*]\s+", "- ", cleaned)
    if _detect_single_text_language(cleaned) == "roman_urdu":
        for pat, repl in _ROMAN_URDU_FIXUPS:
            cleaned = pat.sub(lambda m, r=repl: _match_case_replace(m, r), cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _generate_ai_reply(messages: list[dict], status: str) -> str:
    """
    Generates a complete Hassan AI reply via Groq without mid-sentence truncation or 429 crashes.
    - Uses `reasoning_effort="low"` with balanced `max_completion_tokens` (750 trial / 1000 subscribed)
      so Groq's 8,000 TPM free-tier bucket stretches further while leaving ~700-950 visible tokens.
    - Retries with +600 tokens if `finish_reason == "length"` or output is empty.
    - Automatically fails over across Groq models (`gpt-oss-120b` -> `gpt-oss-20b` -> `qwen3.8-27b`)
      if a model hits 429 TPM rate limits during traffic spikes.
    """
    max_completion = 1000 if status == "subscribed" else 750
    last_err = None

    for model_id, supports_effort in GROQ_FALLBACK_MODELS:
        try:
            chat = _call_groq_model(messages, model_id, max_completion, supports_effort, temperature=0.75)
            choice = chat.choices[0]
            content = (choice.message.content or "").strip()
            if not content or getattr(choice, "finish_reason", None) == "length":
                try:
                    retry_chat = _call_groq_model(
                        messages,
                        model_id,
                        max_completion + 600,
                        supports_effort,
                        temperature=0.7,
                    )
                    retry_content = (retry_chat.choices[0].message.content or "").strip()
                    if retry_content:
                        content = retry_content
                except Exception:
                    pass
            if content:
                return _sanitize_ai_reply(content)
        except Exception as e:
            last_err = e
            print(f"[AI Failover] Model {model_id} failed ({type(e).__name__}): {e}")
            continue

    if last_err is not None:
        raise last_err
    return "Yar thoda technical glitch aa gaya tha — apna message dobara bhej dein, seedhi baat karte hain."


def _public_user_payload(user: dict, streak: dict | None = None) -> dict:
    contact_phone = user.get("contact_phone") or (
        user["phone_number"] if is_canonical_pk_phone(user.get("phone_number")) else ""
    )
    is_sub = bool(user.get("is_subscribed", False))
    st = streak if isinstance(streak, dict) else {}
    return {
        "id": user.get("phone_number", ""),
        "name": user.get("name") or "User",
        "email": user.get("email") or "",
        "avatar_url": user.get("avatar_url") or "",
        "auth_provider": user.get("auth_provider") or "google",
        "contact_phone": contact_phone,
        "display_phone": format_pk_phone_display(contact_phone) if contact_phone else "",
        "tier": ("starter" if str(user.get("tier") or "").strip().lower() == "starter" else "pro") if is_sub else "trial",
        "is_subscribed": is_sub,
        "starter_price_pkr": STARTER_PRICE_PKR,
        "starter_days": STARTER_DAYS,
        "monthly_price_pkr": MONTHLY_PRICE_PKR,
        "subscription_expiry": user.get("subscription_expiry"),
        "trial_questions_used": user.get("trial_questions_used") or 0,
        "bonus_trial_questions": int(user.get("bonus_trial_questions") or 0),
        "max_free_trial": get_user_trial_limit(user),
        "limit_reached": (not is_sub) and ((user.get("trial_questions_used") or 0) >= get_user_trial_limit(user)),
        "memory_summary": (user.get("memory_summary") or "").strip()[:240],
        "referral_code": user.get("referral_code") or "",
        "referral_count": user.get("referral_count") or 0,
        "current_streak": int(st.get("current_streak") or 0),
        "longest_streak": int(st.get("longest_streak") or 0),
        "checked_in_today": bool(st.get("checked_in_today", False)),
    }


def _transcribe_audio_bytes(audio_bytes: bytes, raw_ct: str = "audio/webm") -> tuple[str | None, str | None, int]:
    """
    Shared Groq Whisper voice-to-text helper used by Web Chat mic, Baileys bridge, and Meta WhatsApp Cloud API.
    Returns (transcribed_text_or_None, error_message_or_None, http_status).
    """
    if not groq_client:
        return None, "Voice transcription is not configured on this server.", 503
    if not audio_bytes or len(audio_bytes) < 200:
        return None, "Voice clip was too short or silent. Hold or tap to speak clearly.", 400
    if len(audio_bytes) > MAX_AUDIO_UPLOAD_BYTES:
        return None, "Voice clip is too long (max 5 MB). Keep voice notes under 2 minutes.", 413

    clean_ct = (raw_ct or "audio/webm").split(";")[0].strip().lower()
    ext_map = {
        "audio/webm": ("voice.webm", "audio/webm"),
        "audio/mp4": ("voice.m4a", "audio/mp4"),
        "audio/x-m4a": ("voice.m4a", "audio/mp4"),
        "audio/m4a": ("voice.m4a", "audio/mp4"),
        "audio/aac": ("voice.m4a", "audio/mp4"),
        "audio/ogg": ("voice.ogg", "audio/ogg"),
        "audio/opus": ("voice.ogg", "audio/ogg"),
        "audio/wav": ("voice.wav", "audio/wav"),
        "audio/mpeg": ("voice.mp3", "audio/mpeg"),
    }
    filename, clean_mime = ext_map.get(clean_ct, ("voice.webm", "audio/webm"))

    whisper_prompt = (
        "Pakistani Urdu, Roman Urdu, and English personal mentorship question about "
        "career, discipline, mindset, gym, fitness, family, business, shadi, paisa."
    )
    last_err = None
    for model_id in GROQ_WHISPER_MODELS:
        try:
            tr = groq_client.audio.transcriptions.create(
                file=(filename, audio_bytes, clean_mime),
                model=model_id,
                prompt=whisper_prompt,
                response_format="json",
                temperature=0.0,
            )
            text = (getattr(tr, "text", None) or (tr.get("text") if isinstance(tr, dict) else "") or "").strip()
            if text:
                return text, None, 200
        except Exception as e:
            last_err = e
            print(f"[Voice Transcribe Warning] {model_id} failed ({type(e).__name__}): {e}")
            continue

    if last_err is not None:
        return None, "Could not transcribe voice note right now. Please try again or type your message.", 503
    return None, "No clear speech detected in the recording. Please speak closer to the mic.", 400


def _download_whatsapp_media(media_id: str) -> tuple[bytes | None, str]:
    """Downloads a WhatsApp Cloud API media object (e.g. OGG voice note) using WHATSAPP_TOKEN."""
    if not WHATSAPP_TOKEN or not media_id:
        return None, ""
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    try:
        meta_resp = requests.get(f"https://graph.facebook.com/v19.0/{media_id}", headers=headers, timeout=10)
        if meta_resp.status_code != 200:
            return None, ""
        meta = meta_resp.json()
        media_url = meta.get("url")
        mime_type = meta.get("mime_type") or "audio/ogg"
        if not media_url:
            return None, ""
        bin_resp = requests.get(media_url, headers=headers, timeout=15)
        if bin_resp.status_code != 200:
            return None, ""
        return bin_resp.content, mime_type
    except Exception as e:
        print(f"[WhatsApp Media Warning] Failed downloading media {media_id}: {e}")
        return None, ""


def _is_google_oauth_enabled() -> bool:
    return bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)


PAYWALL_TEXT = f"You've reached your free limit. Get yours at {STARTER_PRICE_PKR:,} Rs today."


def build_welcome_message(tier: str, referral_code: str) -> str:
    """Builds the first-time paid welcome message tailored to 7-Day Starter vs 30-Day Full Access."""
    if str(tier or "").strip().lower() == "starter":
        return f"""You're in! ⚡

Your {STARTER_DAYS}-Day Starter Pass is active — agle {STARTER_DAYS} din koi limit nahi, jab dil kare text ya voice note bhej do. Anytime you want a full month of daily accountability, you can upgrade to the 30-Day Full Access Pass (PKR {MONTHLY_PRICE_PKR:,}/mo).

━━━━━━━━━━━━━━━━
🎁 Your invite code: {referral_code}
Share it with 3 friends — jab woh Full Access subscribe karein ge, tumhe 1 month FREE mil jayega."""

    return f"""You're in! 🎉

Your Full Access pass is active — koi limit nahi, jab dil kare seedha message kar do.

━━━━━━━━━━━━━━━━
🎁 Your invite code: {referral_code}
Share it with 3 friends — jab woh subscribe karein ge, tumhe 1 month FREE mil jayega."""


def format_stats_summary(metrics: dict) -> str:
    """Formats executive analytics for WhatsApp and admin chat commands."""
    return (
        f"📊 *Hassan AI Live Business & Conversion Stats*\n\n"
        f"👥 *Audience Reach:*\n"
        f"• Total Inbound Users: {metrics['total_users']}\n"
        f"• Total Queries Handled: {metrics['total_queries']}\n\n"
        f"💳 *Subscribers & Conversion:*\n"
        f"• Active Paid Members: {metrics['active_subscribers']} "
        f"(Monthly PKR {MONTHLY_PRICE_PKR:,}: {metrics.get('monthly_subscribers', 0)} | "
        f"{STARTER_DAYS}D Starter PKR {STARTER_PRICE_PKR:,}: {metrics.get('starter_subscribers', 0)})\n"
        f"• Conversion Rate: {metrics['conversion_rate']}%\n"
        f"• Estimated MRR: PKR {metrics['estimated_mrr_pkr']:,} / month\n\n"
        f"🆓 *Trial Funnel:*\n"
        f"• Active Free Trials: {metrics['active_trials']}\n"
        f"• Paywall Reached: {metrics['paywalled_trials']}\n\n"
        f"🔗 *Viral Loop:*\n"
        f"• Total Referrals Generated: {metrics['total_referrals']}\n\n"
        f"⏳ *Pending Payments:* {metrics['pending_payments']}\n\n"
        f"🌐 Web Dashboard: https://hassanalifarrukh.store/admin/dashboard"
    )


def parse_activate_args(parts: list[str]) -> tuple[str | None, str, int, str]:
    """
    Parses `/activate <phone_or_email_or_id> [starter|pro] [days]`.
    Accepts any Pakistani mobile format (normalized to 923XXXXXXXXX), an email address,
    or an internal user ID (u_.../google_...).
    Returns: (target_identifier_or_None, tier, days, error_message)
    """
    raw_target = parts[1].strip()
    explicit_tier = ""
    days = None
    for p in parts[2:]:
        p_clean = p.strip().lower()
        if p_clean.isdigit():
            days = int(p_clean)
        elif p_clean in ("starter", "weekly", "7d", "week"):
            explicit_tier = "starter"
        elif p_clean in ("pro", "monthly", "full", "30d", "month"):
            explicit_tier = "pro"

    if days is None:
        days = STARTER_DAYS if explicit_tier == "starter" else 30

    if explicit_tier:
        tier = explicit_tier
    else:
        tier = "starter" if days <= STARTER_DAYS else "pro"

    if "@" in raw_target:
        if not is_valid_email(raw_target):
            return None, tier, days, "Invalid email address provided for activation."
        return normalize_email(raw_target), tier, days, ""

    if is_synthetic_user_id(raw_target):
        return raw_target, tier, days, ""

    ok, canon, err = normalize_pk_phone(raw_target)
    if not ok:
        return None, tier, days, f"Invalid target '{raw_target}'. {err} Or pass the user's email address."
    return canon, tier, days, ""


def parse_trx_text(text: str) -> tuple[str, str, str]:
    """
    Extracts TRX ID, selected plan ('starter' for 7-day PKR 300 pass, 'pro' for 30-day PKR 1,000 pass),
    and optional friend referral code (e.g. HASSAN-XXXX).
    """
    cleaned = text.replace("TRX ID:", " ").replace("TRX:", " ").replace("TRX", " ")
    tokens = cleaned.split()
    trx_id = tokens[0] if tokens else ""
    plan = "pro"
    referral_code = ""

    for tok in tokens[1:]:
        t_clean = tok.strip()
        t_upper = t_clean.upper()
        if t_upper in ["STARTER", "WEEKLY", "7D"]:
            plan = "starter"
        elif t_upper in ["BASIC", "PRO", "FULL", "MONTHLY", "30D"]:
            plan = "pro"
        elif t_upper.startswith("REF:") or t_upper.startswith("CODE:"):
            referral_code = t_upper.split(":")[-1].strip()
        elif t_upper.startswith("HASSAN-"):
            referral_code = t_upper

    return trx_id, plan, referral_code


_VALID_TRX_SECOND_TOKENS = frozenset({"BASIC", "PRO", "FULL", "MONTHLY", "STARTER", "WEEKLY", "7D", "30D"})
_YEAR_RANGE_RE = re.compile(r"^(?:19|20)\d{2}\s*[-/–]\s*(?:19|20)\d{2}$")

_CONSULTATION_RE = re.compile(
    r"\b(?:1\s*(?:to|on|-)\s*1|one\s*(?:to|on|-)\s*one|private\s+(?:session|call|meeting)|"
    r"personal\s+(?:session|call|consultation)|(?:want|need|book)\s+(?:a\s+)?consultation)\b",
    re.IGNORECASE,
)

_META_CAPABILITY_RE = re.compile(
    r"\b(?:voice\s*notes?|voice\s*msg|send\s+audio|kisky\s+ai|kiska\s+ai|kis\s+ka\s+ai|"
    r"who\s+are\s+you|are\s+you\s+(?:an?\s+)?ai)\b",
    re.IGNORECASE,
)

_SHORT_ACK_PHRASES = frozenset({
    "ok", "okay", "oky", "okk", "acha", "achha", "theek", "theek hai", "thik hai",
    "thanks", "thank you", "shukriya", "kaisy ho", "kaise ho", "how are you", "ap kaisy ho",
})

_GREETING_TOKENS = frozenset({
    "hi", "hii", "hiii", "hey", "heyy", "hello", "helo", "yo", "sup",
    "salam", "salaam", "slam", "aoa", "assalam", "assalamu", "asalam", "asalamu",
    "assalamo", "assalamualikum", "assalamualaikum", "asalamualaikum", "alaikum",
    "alikum", "walekum", "walaikum", "o", "u", "ji",
    "hassan", "hasan", "bhai", "bro", "sir", "janab", "ali", "farrukh",
})


def _is_consultation_inquiry(text: str) -> bool:
    return bool(_CONSULTATION_RE.search(text or ""))


def _maybe_capture_consultation_lead(user: dict | None, sender_id: str, user_text: str) -> None:
    """Auto-logs 1-on-1 consultation inquiries into coaching_leads and pings admin on Telegram."""
    if not sender_id or not _is_consultation_inquiry(user_text):
        return
    try:
        is_new, _ = record_coaching_lead(sender_id)
        if is_new:
            notify_consultation_lead(user or get_user_by_identifier(sender_id) or {}, user_text)
    except Exception as e:
        print(f"[Consultation Lead Warning] {e}")


def _is_pure_greeting(text: str) -> bool:
    """
    Returns True ONLY for short, pure greetings with no actual question attached
    (e.g. 'Hi', 'Salam', 'Aoa Hassan bhai', 'Assalamu Alaikum sir').
    """
    raw = (text or "").strip()
    if not raw or "?" in raw or len(raw) > 42:
        return False
    tokens = re.findall(r"[a-zA-Z]+", raw.lower())
    if not tokens or len(tokens) > 5:
        return False
    core_greetings = {
        "hi", "hii", "hiii", "hey", "heyy", "hello", "helo", "yo", "sup",
        "salam", "salaam", "slam", "aoa", "assalam", "assalamu", "asalam",
        "asalamu", "assalamo", "assalamualikum", "assalamualaikum", "asalamualaikum",
    }
    if not any(tok in core_greetings for tok in tokens):
        return False
    return all(tok in _GREETING_TOKENS for tok in tokens)


def _is_meta_or_ack_turn(text: str) -> bool:
    """
    Detects short app-capability / identity / 1-word acknowledgment turns (e.g. 'Can i send voice notes?',
    'ap kisky ai ho?', 'Kaisy ho', 'oky') so users don't burn precious free-trial credits on meta questions.
    """
    raw = (text or "").strip()
    if not raw or len(raw) > 85:
        return False
    norm = re.sub(r"[?.!,]+$", "", raw.lower()).strip()
    if norm in _SHORT_ACK_PHRASES:
        return True
    if _META_CAPABILITY_RE.search(raw) or _is_consultation_inquiry(raw):
        return True
    return False


def _should_deduct_trial(status: str, user: dict, user_text: str) -> bool:
    """
    Avoids burning free-trial credits on an opening greeting ('Hi'/'Salam') or up to 2 short
    meta/capability turns ('Can I send voice notes?', 'Kisky AI ho?', 'oky').
    Strictly capped (`non_deducted < 2`) so free turns can never be farmed for unlimited chatting.
    """
    if status != "free_trial" or not user:
        return True
    used = int(user.get("trial_questions_used") or 0)
    total = int(user.get("total_queries") or 0)
    non_deducted_so_far = max(0, total - used)
    if non_deducted_so_far >= 2:
        return True
    if used == 0 and total < 2 and _is_pure_greeting(user_text):
        return False
    if _is_meta_or_ack_turn(user_text):
        return False
    return True


def _format_plan_summary(plan_chosen: str) -> tuple[str, int]:
    """Returns (human_plan_label, default_days) for 'starter' vs 'pro'."""
    if str(plan_chosen or "").strip().lower() == "starter":
        return f"{STARTER_DAYS}-Day Starter Pass (PKR {STARTER_PRICE_PKR:,})", STARTER_DAYS
    return f"Full Access (PKR {MONTHLY_PRICE_PKR:,}/mo)", 30


def is_trx_message(text: str, user_status: str = "free_trial") -> bool:
    """
    Checks if a message is a payment Transaction ID submission,
    either explicitly formatted (TRX: ...) or a genuine raw bank/EasyPaisa TRX ID.
    Avoids false-positives on normal user answers like '100000 salary', '2024-2026', '22saal',
    '75percent', or standalone Pakistani phone numbers during active free-trial chats.
    """
    t = (text or "").strip()
    if not t:
        return False
    u = t.upper()
    if u.startswith("TRX:") or u.startswith("TRX ID:") or u.startswith("TRX ") or u == "TRX":
        return True

    if user_status == "subscribed":
        return False

    if _YEAR_RANGE_RE.match(t):
        return False

    tokens = t.split()
    if not (1 <= len(tokens) <= 2):
        return False

    # If a 2nd token is present, it MUST be a known plan or referral token (never 'salary', 'pkr', 'saal', etc.)
    if len(tokens) == 2:
        t2 = tokens[1].strip().upper()
        if not (
            t2 in _VALID_TRX_SECOND_TOKENS
            or t2.startswith(("HASSAN-", "REF:", "CODE:"))
        ):
            return False

    candidate = tokens[0].replace("-", "").replace("_", "")
    if not candidate.isalnum():
        return False

    # Don't confuse a raw Pakistani mobile number with a TRX ID while user is still chatting
    if user_status != "paywall_required" and normalize_pk_phone_or_none(tokens[0]):
        return False

    digit_count = sum(1 for c in candidate if c.isdigit())
    min_len = 6 if user_status == "paywall_required" else 8
    min_digits = 5 if user_status == "paywall_required" else 6
    if min_len <= len(candidate) <= 32 and digit_count >= min_digits:
        return True

    return False


# ── User Authentication Endpoints (Google Sign-In Only) ────────────────────

@app.get("/api/auth/me")
async def api_auth_me(request: Request):
    """Returns server-verified session state and Google Sign-In status."""
    auth_config = {
        "google_enabled": _is_google_oauth_enabled(),
        "guest_preview_used": has_used_guest_preview(request),
    }
    user_id = get_authenticated_user_id(request)
    if not user_id:
        return {"authenticated": False, "user": None, **auth_config}

    user = get_user_by_identifier(user_id)
    if not user:
        resp = JSONResponse({"authenticated": False, "user": None, **auth_config})
        clear_user_session_cookie(resp)
        return resp

    return {
        "authenticated": True,
        "user": _public_user_payload(user, streak=get_user_streak(user["phone_number"])),
        **auth_config,
    }


@app.post("/api/auth/logout")
async def api_auth_logout():
    """Clears the signed user_session HttpOnly cookie."""
    resp = JSONResponse({"status": "ok", "message": "Signed out"})
    clear_user_session_cookie(resp)
    return resp


@app.get("/api/auth/google/login")
async def google_login(request: Request, ref: str = Query(None)):
    """Redirects user to Google's official OAuth 2.0 screen with CSRF state protection."""
    if not _is_google_oauth_enabled():
        return RedirectResponse(url="/?auth_error=google_not_configured")

    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost:8080"
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    redirect_uri = f"{proto}://{host}/api/auth/google/callback"
    state = generate_oauth_state()

    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "online",
        "prompt": "select_account",
        "state": state,
    }
    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)
    resp = RedirectResponse(url=auth_url)
    set_oauth_state_cookie(resp, state, request)
    if ref and ref.strip():
        resp.set_cookie(
            key=PENDING_REF_COOKIE,
            value=ref.strip().upper()[:32],
            max_age=600,
            httponly=True,
            samesite="lax",
            secure=is_https_request(request),
            path="/",
        )
    return resp


@app.get("/api/auth/google/callback")
async def google_callback(
    request: Request,
    code: str = Query(None),
    state: str = Query(None),
    error: str = Query(None),
):
    """Validates OAuth state, exchanges authorization code, verifies Google identity, sets HttpOnly cookie."""
    if error or not code:
        return RedirectResponse(url=f"/?auth_error={urllib.parse.quote(error or 'cancelled')}")

    if not _is_google_oauth_enabled():
        return RedirectResponse(url="/?auth_error=google_not_configured")

    if not verify_oauth_state(request, state):
        return RedirectResponse(url="/?auth_error=invalid_state")

    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost:8080"
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    redirect_uri = f"{proto}://{host}/api/auth/google/callback"

    token_url = "https://oauth2.googleapis.com/token"
    payload = {
        "code": code,
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }

    try:
        token_resp = requests.post(token_url, data=payload, timeout=10)
        if token_resp.status_code != 200:
            return RedirectResponse(url="/?auth_error=exchange_failed")

        token_data = token_resp.json()
        id_token_str = token_data.get("id_token")
        claims = verify_google_id_token(id_token_str) if id_token_str else None

        if not claims:
            access_token = token_data.get("access_token")
            if access_token:
                u_resp = requests.get(
                    "https://www.googleapis.com/oauth2/v3/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=10,
                )
                if u_resp.status_code == 200:
                    u_json = u_resp.json()
                    if u_json.get("email") and u_json.get("email_verified", False):
                        claims = {
                            "sub": u_json.get("sub", ""),
                            "email": normalize_email(u_json.get("email")),
                            "name": u_json.get("name") or u_json.get("email", "User").split("@")[0],
                            "picture": u_json.get("picture", ""),
                        }

        if not claims or not claims.get("email"):
            return RedirectResponse(url="/?auth_error=verification_failed")

        user = get_or_create_google_user(
            google_id=claims["sub"],
            email=claims["email"],
            name=claims["name"],
            avatar_url=claims["picture"],
        )

        pending_ref = (request.cookies.get(PENDING_REF_COOKIE) or "").strip().upper()
        if pending_ref:
            apply_referral_code(user["phone_number"], pending_ref)

        if user.get("_is_new_user"):
            notify_new_signup(user, ref_code_used=pending_ref)

        resp = RedirectResponse(url="/?signed_in=google")
        resp.delete_cookie(key=OAUTH_STATE_COOKIE, path="/")
        resp.delete_cookie(key=PENDING_REF_COOKIE, path="/")
        set_user_session_cookie(resp, user["phone_number"], request)
        return resp

    except Exception as e:
        print(f"Error in Google OAuth callback: {e}")
        return RedirectResponse(url="/?auth_error=exception")


@app.post("/api/auth/google")
async def api_auth_google(request: Request):
    """Authenticates user via cryptographically verified Google One-Tap ID token."""
    if not GOOGLE_CLIENT_ID:
        return JSONResponse(
            {"status": "error", "message": "Google Sign-In is not configured on the server."},
            status_code=503,
        )

    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid request payload."}, status_code=400)

    credential = str(data.get("credential") or "").strip()
    ref_code = str(data.get("referral_code") or "").strip().upper()
    if not credential:
        return JSONResponse(
            {"status": "error", "message": "Missing verified Google ID token credential."},
            status_code=401,
        )

    claims = verify_google_id_token(credential)
    if not claims:
        return JSONResponse(
            {"status": "error", "message": "Google credential verification failed."},
            status_code=401,
        )

    user = get_or_create_google_user(
        google_id=claims["sub"],
        email=claims["email"],
        name=claims["name"],
        avatar_url=claims["picture"],
    )
    is_new_google_user = bool(user.get("_is_new_user"))
    if ref_code:
        apply_referral_code(user["phone_number"], ref_code)
        user = get_user_by_identifier(user["phone_number"]) or user

    if is_new_google_user:
        notify_new_signup(user, ref_code_used=ref_code)

    resp = JSONResponse({"status": "ok", "user": _public_user_payload(user)})
    set_user_session_cookie(resp, user["phone_number"], request)
    return resp


@app.post("/api/auth/link-phone")
async def api_link_phone(request: Request):
    """Links and normalizes a Pakistani mobile number (923XXXXXXXXX) to the signed-in user."""
    user_id = get_authenticated_user_id(request)
    if not user_id:
        return JSONResponse(
            {"status": "error", "message": "Please sign in first to save your mobile number."},
            status_code=401,
        )

    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid request payload."}, status_code=400)

    raw_phone = str(data.get("phone") or "").strip()
    ok, canon, msg = link_phone_to_user(user_id, raw_phone)
    if not ok:
        status_code = 409 if "already linked" in msg.lower() else 400
        return JSONResponse({"status": "error", "message": msg}, status_code=status_code)

    updated = get_user_by_identifier(user_id)
    return {
        "status": "ok",
        "contact_phone": canon,
        "display_phone": format_pk_phone_display(canon),
        "user": _public_user_payload(updated) if updated else None,
    }


# ── Admin Endpoints ────────────────────────────────────────────────────────

@app.get("/api/admin/metrics")
async def get_metrics(request: Request):
    """Returns JSON metrics of users, revenue, trials, and conversion rate. Requires passkey."""
    if not is_admin_authenticated(request):
        return JSONResponse(
            {"status": "error", "message": "Unauthorized. Executive passkey required."},
            status_code=401,
        )
    return get_system_metrics()


@app.get("/api/admin/conversations")
async def get_admin_conversations(request: Request):
    """Returns logged user conversations from chat_history for the Executive Dashboard."""
    if not is_admin_authenticated(request):
        return JSONResponse(
            {"status": "error", "message": "Unauthorized. Executive passkey required."},
            status_code=401,
        )
    conversations = get_chat_conversations(limit_users=100, messages_per_user=100)
    return JSONResponse({"status": "ok", "conversations": conversations}, headers=NO_CACHE_HEADERS)


@app.post("/api/admin/login")
async def api_admin_login(request: Request):
    """Validates the Executive Passkey and sets a 7-day signed session cookie."""
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid request payload"}, status_code=400)

    passkey = str(data.get("passkey") or "").strip()
    if ADMIN_PASSWORD and hmac.compare_digest(passkey, ADMIN_PASSWORD):
        token = generate_admin_session_token()
        resp = JSONResponse({"status": "ok", "message": "Access granted"})
        resp.set_cookie(
            key="admin_session",
            value=token,
            max_age=7 * 24 * 3600,
            httponly=True,
            samesite="lax",
            secure=is_https_request(request),
            path="/",
        )
        return resp
    return JSONResponse({"status": "error", "message": "Incorrect Executive Passkey"}, status_code=401)


@app.post("/api/admin/logout")
async def api_admin_logout():
    """Logs out executive admin by clearing the admin_session cookie."""
    resp = JSONResponse({"status": "ok", "message": "Logged out"})
    resp.delete_cookie(key="admin_session", path="/")
    return resp


NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
}

PAGE_CACHE_HEADERS = {
    "Cache-Control": "private, no-cache, must-revalidate",
    "Vary": "Cookie",
}

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
ALLOWED_STATIC_FILES = {
    "demo_preview.mp4": "video/mp4",
    "demo_poster.jpg": "image/jpeg",
    "hassan_avatar.jpg": "image/jpeg",
    "apple-touch-icon.png": "image/png",
    "favicon.png": "image/png",
    "favicon.ico": "image/x-icon",
}

ROBOTS_TXT = "User-agent: *\nAllow: /\nDisallow: /admin/\nDisallow: /api/\n"

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="16" fill="#0b0b0d"/>'
    '<rect x="4" y="4" width="56" height="56" rx="13" fill="#ffffff"/>'
    '<text x="32" y="42" text-anchor="middle" font-family="-apple-system,BlinkMacSystemFont,sans-serif" '
    'font-size="28" font-weight="800" fill="#0b0b0d">HF</text></svg>'
)


@app.get("/favicon.ico")
async def favicon():
    """Serves Hassan's circular portrait multi-size ICO favicon (falls back to PNG/SVG)."""
    ico_path = STATIC_DIR / "favicon.ico"
    if ico_path.is_file():
        return FileResponse(
            path=str(ico_path),
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    png_path = STATIC_DIR / "favicon.png"
    if png_path.is_file():
        return FileResponse(
            path=str(png_path),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    return Response(
        content=FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/favicon.png")
async def favicon_png():
    """Serves Hassan's 64x64 circular PNG favicon for modern desktop & mobile browsers."""
    png_path = STATIC_DIR / "favicon.png"
    if png_path.is_file():
        return FileResponse(
            path=str(png_path),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    icon_path = STATIC_DIR / "apple-touch-icon.png"
    if icon_path.is_file():
        return FileResponse(
            path=str(icon_path),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    return Response(
        content=FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
async def apple_touch_icon():
    """Serves 180x180 PNG touch icon for iOS Safari home screen & link previews."""
    icon_path = STATIC_DIR / "apple-touch-icon.png"
    if icon_path.is_file():
        return FileResponse(
            path=str(icon_path),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=604800"},
        )
    return Response(
        content=FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/manifest.json")
async def pwa_manifest():
    """Serves PWA Web App Manifest so Android & iOS visitors can install Hassan AI to their Home Screen."""
    manifest = {
        "name": "Hassan AI — Digital Mentor",
        "short_name": "Hassan AI",
        "description": "Direct mindset, career, discipline & life mentor trained on Hassan Ali Farrukh's real reels.",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#ffffff",
        "orientation": "portrait",
        "icons": [
            {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png", "purpose": "any maskable"},
            {"src": "/favicon.png", "sizes": "64x64", "type": "image/png", "purpose": "any"},
        ],
    }
    return JSONResponse(
        manifest,
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/robots.txt")
async def robots_txt():
    """Serves robots.txt allowing home indexing while keeping /admin and /api clean."""
    return Response(
        content=ROBOTS_TXT,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.head("/")
async def customer_chat_head():
    """Supports HEAD / for uptime monitors and social link preview crawlers (no 405s)."""
    return Response(status_code=200, headers=PAGE_CACHE_HEADERS)


@app.get("/api/chat/history")
async def api_chat_history(request: Request):
    """Returns the signed-in user's saved chat history (scoped to conversation_id or latest thread) and conversations list."""
    user_id = get_authenticated_user_id(request)
    if not user_id:
        return JSONResponse(
            {"status": "error", "code": "unauthenticated", "message": "Please sign in first."},
            status_code=401,
        )
    user = get_user_by_identifier(user_id)
    if not user:
        resp = JSONResponse(
            {"status": "error", "code": "unauthenticated", "message": "Session expired."},
            status_code=401,
        )
        clear_user_session_cookie(resp)
        return resp
    uid = user["phone_number"]
    conversations = list_user_conversations(uid, limit=60)
    req_cid = str(request.query_params.get("conversation_id") or "").strip() or None
    if req_cid:
        if not get_user_conversation(uid, req_cid):
            return JSONResponse({"status": "error", "message": "Conversation not found."}, status_code=404)
        active_cid = req_cid
    else:
        active_cid = conversations[0]["id"] if conversations else ""
    history = get_recent_chat_history(uid, limit=CHAT_HISTORY_UI_LIMIT, conversation_id=active_cid or None)
    streak = get_user_streak(uid)
    return JSONResponse(
        {
            "status": "ok",
            "messages": history,
            "conversations": conversations,
            "active_conversation_id": active_cid,
            "user": _public_user_payload(user, streak=streak),
        },
        headers=NO_CACHE_HEADERS,
    )


# ── Multi-Conversation CRUD & Cross-Chat Memory Management (ChatGPT-Style) ─

def _require_authenticated_user(request: Request):
    user_id = get_authenticated_user_id(request)
    if not user_id:
        return None, JSONResponse(
            {"status": "error", "code": "unauthenticated", "message": "Please sign in first."},
            status_code=401,
        )
    user = get_user_by_identifier(user_id)
    if not user:
        resp = JSONResponse(
            {"status": "error", "code": "unauthenticated", "message": "Session expired."},
            status_code=401,
        )
        clear_user_session_cookie(resp)
        return None, resp
    return user, None


@app.get("/api/conversations")
async def api_list_conversations(request: Request):
    user, err = _require_authenticated_user(request)
    if err:
        return err
    convs = list_user_conversations(user["phone_number"], limit=60)
    return JSONResponse({"status": "ok", "conversations": convs}, headers=NO_CACHE_HEADERS)


@app.post("/api/conversations")
async def api_create_conversation(request: Request):
    user, err = _require_authenticated_user(request)
    if err:
        return err
    title = "New chat"
    try:
        data = await request.json()
        if isinstance(data, dict) and data.get("title"):
            title = str(data.get("title")).strip() or "New chat"
    except Exception:
        pass
    conv = create_conversation(user["phone_number"], title=title)
    if not conv:
        return JSONResponse({"status": "error", "message": "Could not create conversation."}, status_code=500)
    return JSONResponse(
        {
            "status": "ok",
            "conversation": conv,
            "conversations": list_user_conversations(user["phone_number"], limit=60),
        },
        headers=NO_CACHE_HEADERS,
    )


@app.get("/api/conversations/{conversation_id}/messages")
async def api_get_conversation_messages(conversation_id: str, request: Request):
    user, err = _require_authenticated_user(request)
    if err:
        return err
    uid = user["phone_number"]
    conv = get_user_conversation(uid, conversation_id)
    if not conv:
        return JSONResponse({"status": "error", "message": "Conversation not found."}, status_code=404)
    msgs = get_recent_chat_history(uid, limit=CHAT_HISTORY_UI_LIMIT, conversation_id=conversation_id)
    return JSONResponse(
        {"status": "ok", "conversation": conv, "messages": msgs},
        headers=NO_CACHE_HEADERS,
    )


@app.patch("/api/conversations/{conversation_id}")
async def api_update_conversation(conversation_id: str, request: Request):
    user, err = _require_authenticated_user(request)
    if err:
        return err
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid request payload."}, status_code=400)
    title = data.get("title") if "title" in data else None
    is_pinned = data.get("is_pinned") if "is_pinned" in data else None
    updated = update_conversation(user["phone_number"], conversation_id, title=title, is_pinned=is_pinned)
    if not updated:
        return JSONResponse({"status": "error", "message": "Conversation not found."}, status_code=404)
    return JSONResponse(
        {
            "status": "ok",
            "conversation": updated,
            "conversations": list_user_conversations(user["phone_number"], limit=60),
        },
        headers=NO_CACHE_HEADERS,
    )


@app.delete("/api/conversations/{conversation_id}")
async def api_delete_conversation(conversation_id: str, request: Request):
    user, err = _require_authenticated_user(request)
    if err:
        return err
    deleted = delete_conversation(user["phone_number"], conversation_id)
    if not deleted:
        return JSONResponse({"status": "error", "message": "Conversation not found."}, status_code=404)
    convs = list_user_conversations(user["phone_number"], limit=60)
    return JSONResponse(
        {"status": "ok", "deleted": True, "conversations": convs},
        headers=NO_CACHE_HEADERS,
    )


@app.get("/api/user/memory")
async def api_get_user_memory(request: Request):
    user, err = _require_authenticated_user(request)
    if err:
        return err
    return JSONResponse(
        {"status": "ok", "memory_summary": (user.get("memory_summary") or "").strip()},
        headers=NO_CACHE_HEADERS,
    )


@app.put("/api/user/memory")
async def api_update_user_memory(request: Request):
    user, err = _require_authenticated_user(request)
    if err:
        return err
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid request payload."}, status_code=400)
    raw_mem = str(data.get("memory_summary") or "").strip()[:950]
    ok = update_user_memory_summary(user["phone_number"], raw_mem, allow_empty=True)
    if not ok:
        return JSONResponse({"status": "error", "message": "Could not update memory."}, status_code=500)
    return JSONResponse({"status": "ok", "memory_summary": raw_mem}, headers=NO_CACHE_HEADERS)


@app.delete("/api/user/memory")
async def api_delete_user_memory(request: Request):
    user, err = _require_authenticated_user(request)
    if err:
        return err
    ok = update_user_memory_summary(user["phone_number"], "", allow_empty=True)
    if not ok:
        return JSONResponse({"status": "error", "message": "Could not clear memory."}, status_code=500)
    return JSONResponse({"status": "ok", "memory_summary": ""}, headers=NO_CACHE_HEADERS)


@app.post("/api/chat/feedback")
async def api_chat_feedback(request: Request):
    """Records a user's 👍 ('up') or 👎 ('down') rating on an AI reply."""
    user_id = get_authenticated_user_id(request)
    if not user_id:
        return JSONResponse({"status": "error", "message": "Please sign in to rate replies."}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid request payload."}, status_code=400)

    rating = str(data.get("rating") or "").strip().lower()
    if rating not in ("up", "down"):
        return JSONResponse({"status": "error", "message": "Rating must be 'up' or 'down'."}, status_code=400)

    msg_id_raw = data.get("message_id")
    msg_id = int(msg_id_raw) if isinstance(msg_id_raw, int) or (isinstance(msg_id_raw, str) and msg_id_raw.isdigit()) else None
    snippet = str(data.get("snippet") or "")[:300]

    ok = record_chat_feedback(user_id, rating=rating, message_id=msg_id, snippet=snippet)
    return JSONResponse({"status": "ok" if ok else "error", "rating": rating}, headers=NO_CACHE_HEADERS)


@app.get("/static/{filename}")
async def serve_static_asset(filename: str):
    """Fallback static asset handler for web demo media (served directly by Nginx in production)."""
    media_type = ALLOWED_STATIC_FILES.get(filename)
    if not media_type:
        return Response(status_code=404)
    file_path = STATIC_DIR / filename
    if not file_path.is_file():
        return Response(status_code=404)
    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/", response_class=HTMLResponse)
async def customer_chat(request: Request):
    """Customer-facing mobile chat UI — server-hydrates auth, streak, conversations & active chat history on first paint."""
    auth_config = {
        "google_enabled": _is_google_oauth_enabled(),
        "guest_preview_used": has_used_guest_preview(request),
    }
    user_id = get_authenticated_user_id(request)
    clear_stale = False
    initial_history: list[dict] = []
    initial_conversations: list[dict] = []
    active_conv_id = ""
    if user_id:
        user = get_user_by_identifier(user_id)
        if user:
            uid = user["phone_number"]
            streak = get_user_streak(uid)
            initial_auth = {"authenticated": True, "user": _public_user_payload(user, streak=streak), **auth_config}
            initial_conversations = list_user_conversations(uid, limit=60)
            if initial_conversations:
                active_conv_id = initial_conversations[0]["id"]
                initial_history = get_recent_chat_history(uid, limit=CHAT_HISTORY_UI_LIMIT, conversation_id=active_conv_id)
        else:
            initial_auth = {"authenticated": False, "user": None, **auth_config}
            clear_stale = True
    else:
        initial_auth = {"authenticated": False, "user": None, **auth_config}

    resp = HTMLResponse(
        content=render_chat_html(
            initial_auth=initial_auth,
            initial_history=initial_history,
            initial_conversations=initial_conversations,
            active_conversation_id=active_conv_id,
        ),
        status_code=200,
        headers=PAGE_CACHE_HEADERS,
    )
    if clear_stale:
        clear_user_session_cookie(resp)
    return resp


@app.get("/admin/dashboard", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    """Live web analytics dashboard protected by Executive Passkey gate."""
    if not is_admin_authenticated(request):
        return HTMLResponse(content=render_admin_login_html(), status_code=200, headers=NO_CACHE_HEADERS)
    m = get_system_metrics()
    convs = get_chat_conversations(limit_users=100, messages_per_user=100)
    return HTMLResponse(content=render_dashboard_html(m, conversations=convs), status_code=200, headers=NO_CACHE_HEADERS)


@app.post("/api/admin/activate")
async def api_admin_activate(request: Request):
    """Activates or extends a user subscription by Pakistani phone (any format), email, or ID."""
    if not is_admin_authenticated(request):
        return JSONResponse(
            {"status": "error", "message": "Unauthorized. Executive passkey required."},
            status_code=401,
        )
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid request payload."}, status_code=400)

    raw_target = str(data.get("identifier") or data.get("phone") or "").strip()
    raw_tier_hint = str(data.get("tier") or "").strip().lower()
    days_raw = data.get("days", STARTER_DAYS if raw_tier_hint in ("starter", "weekly", "7d") else 30)
    try:
        days = max(1, int(days_raw))
    except Exception:
        days = 30

    if not raw_target:
        return JSONResponse({"status": "error", "message": "Please enter a phone number or email."}, status_code=400)

    cmd_parts = ["/activate", raw_target]
    if raw_tier_hint in ("starter", "weekly", "7d", "pro", "monthly"):
        cmd_parts.append(raw_tier_hint)
    cmd_parts.append(str(days))
    target_id, tier_parsed, days_parsed, err = parse_activate_args(cmd_parts)
    if not target_id:
        return JSONResponse({"status": "error", "message": err}, status_code=400)

    new_exp, tier_activated, ref_code, referrer_reward = activate_user(target_id, days=days_parsed, tier=tier_parsed)
    expiry_fmt = _format_pkt_ymd(new_exp)
    activated_user = get_user_by_identifier(target_id)
    email_sent = False
    if activated_user:
        email_sent = notify_user_activated_email(
            activated_user,
            days=days_parsed,
            expiry_str=expiry_fmt,
            referral_code=ref_code,
            tier=tier_activated,
        )

    return {
        "status": "ok",
        "target": target_id,
        "tier": tier_activated,
        "expiry": expiry_fmt,
        "referral_code": ref_code,
        "email_notified": email_sent,
        "referrer_reward": {
            "referrer_phone": referrer_reward["referrer_phone"],
            "new_expiry": _format_pkt_ymd(referrer_reward["new_expiry"]),
        } if referrer_reward else None,
    }


@app.post("/api/admin/bonus")
async def api_admin_bonus(request: Request):
    """Gifts (or adjusts) bonus free trial messages for a user and notifies them by email if positive."""
    if not is_admin_authenticated(request):
        return JSONResponse(
            {"status": "error", "message": "Unauthorized. Executive passkey required."},
            status_code=401,
        )
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid request payload."}, status_code=400)

    raw_target = str(data.get("identifier") or data.get("user_id") or data.get("phone") or "").strip()
    if not raw_target:
        return JSONResponse(
            {"status": "error", "message": "Please enter a user phone number, email, or ID."},
            status_code=400,
        )

    try:
        bonus_delta = int(data.get("bonus"))
    except Exception:
        return JSONResponse(
            {"status": "error", "message": "Please enter a valid whole number of bonus messages."},
            status_code=400,
        )

    if bonus_delta == 0 or bonus_delta < -50 or bonus_delta > 100:
        return JSONResponse(
            {"status": "error", "message": "Bonus message adjustment must be between -50 and +100 (non-zero)."},
            status_code=400,
        )

    ok, result = grant_bonus_messages(raw_target, bonus_delta)
    if not ok:
        return JSONResponse({"status": "error", "message": str(result)}, status_code=404)

    email_sent = False
    if bonus_delta > 0:
        email_sent = notify_user_bonus_email(result["user"], bonus_delta, result["max_free_trial"])

    return JSONResponse(
        {
            "status": "ok",
            "user_id": result["user_id"],
            "name": result["name"],
            "email": result["email"],
            "bonus_delta": result["bonus_delta"],
            "bonus_trial_questions": result["bonus_trial_questions"],
            "max_free_trial": result["max_free_trial"],
            "trial_questions_used": result["trial_questions_used"],
            "email_notified": email_sent,
            "user": _public_user_payload(result["user"]),
        },
        headers=NO_CACHE_HEADERS,
    )


@app.post("/api/admin/delete-user")
async def api_admin_delete_user(request: Request):
    """Permanently deletes a user and all associated chats, payments, and leads. Requires passkey."""
    if not is_admin_authenticated(request):
        return JSONResponse(
            {"status": "error", "message": "Unauthorized. Executive passkey required."},
            status_code=401,
        )
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid request payload."}, status_code=400)

    raw_target = str(data.get("identifier") or data.get("user_id") or data.get("phone") or "").strip()
    if not raw_target:
        return JSONResponse(
            {"status": "error", "message": "Please specify a user phone number, email, or ID to delete."},
            status_code=400,
        )

    ok, result = delete_user_completely(raw_target)
    if not ok:
        return JSONResponse({"status": "error", "message": str(result)}, status_code=404)

    return JSONResponse({"status": "ok", "deleted": result}, headers=NO_CACHE_HEADERS)


@app.post("/api/admin/insights")
async def api_admin_insights(request: Request):
    """
    Generates an executive AI digest of recent real user conversations:
      - Top recurring user struggles
      - Drop-off & conversion friction
      - 3 ready-to-film TikTok / Instagram Reel promo hooks based on real questions
    """
    if not is_admin_authenticated(request):
        return JSONResponse(
            {"status": "error", "message": "Unauthorized. Executive passkey required."},
            status_code=401,
        )

    convs = get_chat_conversations(limit_users=50, messages_per_user=12)
    fb = get_feedback_summary(limit_recent=15)
    user_samples = []
    for c in convs:
        u_msgs = [m["content"].strip()[:200] for m in (c.get("messages") or []) if m.get("role") == "user" and (m.get("content") or "").strip()]
        if not u_msgs:
            continue
        used_q = int(c.get("trial_questions_used") or 0)
        max_q = int(c.get("max_free_trial") or FREE_TRIAL_QUESTIONS)
        if c.get("is_subscribed"):
            status_tag = "7D-STARTER" if c.get("tier") == "starter" else "MONTHLY-PRO"
        elif used_q >= max_q:
            status_tag = f"LIMIT-REACHED({used_q}/{max_q})"
        else:
            status_tag = f"TRIAL({used_q}/{max_q})"
        user_samples.append(f"- [{status_tag}] " + " | ".join(u_msgs[-4:]))

    if not user_samples:
        return JSONResponse(
            {
                "status": "ok",
                "insights": "No user conversations recorded yet. Once visitors chat, tap Analyze again for live struggle clusters and TikTok hooks.",
                "feedback": fb,
                "threads_analyzed": 0,
            },
            headers=NO_CACHE_HEADERS,
        )

    if not groq_client:
        fallback = (
            f"Analyzed {len(user_samples)} active conversation thread(s) "
            f"(👍 {fb['up']} / 👎 {fb['down']}). Configure GROQ_API_KEY for full AI struggle clustering & TikTok hook ideas."
        )
        return JSONResponse(
            {"status": "ok", "insights": fallback, "feedback": fb, "threads_analyzed": len(user_samples)},
            headers=NO_CACHE_HEADERS,
        )

    neg_snippets = [f"- {r['snippet'][:140]}" for r in fb.get("recent", []) if r.get("rating") == "down"][:5]
    neg_block = "\n".join(neg_snippets) if neg_snippets else "(none)"
    prompt = (
        "You are a sharp growth strategist analyzing anonymized user chats from Hassan Ali Farrukh's AI Mentor app (Pakistan).\n"
        "Return a crisp, scannable executive brief with EXACTLY these 3 plain-text sections (no markdown **bold**):\n\n"
        "1. TOP 3 USER STRUGGLES:\n(3 concise bullets summarizing what real people are actually asking about)\n\n"
        "2. DROP-OFF & CONVERSION SIGNALS:\n(2-3 sharp observations on why trial users stopped early, how 7D-STARTER users behave vs MONTHLY-PRO, or what would convert more users to PKR 300/7d or PKR 1,000/mo)\n\n"
        "3. 3 VIRAL TIKTOK / REEL HOOKS TO FILM NEXT:\n(3 punchy Roman Urdu/English opening lines directly inspired by real user pain points below)\n\n"
        f"Feedback Score: 👍 {fb['up']} / 👎 {fb['down']} ({fb['satisfaction_pct']}%)\n"
        f"Recent Disliked Replies:\n{neg_block}\n\n"
        f"Recent User Threads ({len(user_samples)} users):\n" + "\n".join(user_samples[:30])
    )

    for model_id, supports_effort in GROQ_MEMORY_MODELS:
        try:
            kwargs = {
                "model": model_id,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.4,
                "max_completion_tokens": 700 if supports_effort else 550,
            }
            if supports_effort:
                kwargs["reasoning_effort"] = "low"
            resp = groq_client.chat.completions.create(**kwargs)
            txt = _sanitize_ai_reply((resp.choices[0].message.content or "").strip(), strip_lists=False)
            if txt:
                return JSONResponse(
                    {
                        "status": "ok",
                        "insights": txt,
                        "feedback": fb,
                        "threads_analyzed": len(user_samples),
                    },
                    headers=NO_CACHE_HEADERS,
                )
        except Exception as e:
            print(f"[Insights Warning] {model_id} failed: {e}")
            continue

    return JSONResponse(
        {"status": "error", "message": "Could not generate AI insights right now. Please try again shortly."},
        status_code=503,
    )


@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request):
    """
    Handles 1-tap inline Telegram approval buttons (`approve:<trx_id>` / `reject:<trx_id>`).
    Secured by Telegram's `X-Telegram-Bot-Api-Secret-Token` header AND strict `TELEGRAM_CHAT_ID` check.
    """
    if not TELEGRAM_WEBHOOK_SECRET or not TELEGRAM_CHAT_ID:
        return JSONResponse({"status": "error", "message": "Telegram webhook not configured."}, status_code=503)

    supplied_secret = (request.headers.get("x-telegram-bot-api-secret-token") or "").strip()
    if not supplied_secret or not hmac.compare_digest(supplied_secret, TELEGRAM_WEBHOOK_SECRET):
        return JSONResponse({"status": "error", "message": "Forbidden"}, status_code=403)

    try:
        update = await request.json()
    except Exception:
        return {"ok": True}

    cb = update.get("callback_query")
    if not isinstance(cb, dict):
        return {"ok": True}

    cb_id = str(cb.get("id") or "")
    cb_data = str(cb.get("data") or "").strip()
    msg_obj = cb.get("message") or {}
    chat_id = str((msg_obj.get("chat") or {}).get("id") or "")
    msg_id = msg_obj.get("message_id")

    if not chat_id or chat_id != str(TELEGRAM_CHAT_ID).strip():
        answer_telegram_callback(cb_id, "Unauthorized chat.", show_alert=True)
        return JSONResponse({"status": "error", "message": "Unauthorized chat"}, status_code=403)

    if cb_data.startswith(("approve:", "approve7:")):
        is_7d = cb_data.startswith("approve7:")
        trx_id = cb_data.split(":", 1)[1].strip()
        pay = get_payment_by_trx(trx_id)
        if not pay:
            answer_telegram_callback(cb_id, f"TRX {trx_id} not found.", show_alert=True)
            return {"ok": True, "action": "not_found"}

        uid = pay["phone_number"]
        is_starter_plan = is_7d or (str(pay.get("plan_selected") or "").lower() == "starter")
        act_days = STARTER_DAYS if is_starter_plan else 30
        act_tier = "starter" if is_starter_plan else "pro"
        new_exp, tier_act, ref_code, _ = activate_user(uid, days=act_days, tier=act_tier)
        expiry_fmt = _format_pkt_ymd(new_exp)
        user_obj = get_user_by_identifier(uid) or {}
        notify_user_activated_email(user_obj, days=act_days, expiry_str=expiry_fmt, referral_code=ref_code, tier=tier_act)

        wa_target = user_obj.get("contact_phone") or (uid if is_canonical_pk_phone(uid) else "")
        if wa_target and WHATSAPP_TOKEN and WHATSAPP_PHONE_NUMBER_ID:
            send_whatsapp_text(wa_target, build_welcome_message(tier_act, ref_code))
            mark_welcome_sent(uid)

        who_label = user_obj.get("name") or user_obj.get("email") or uid
        pass_title = f"Starter Pass Active ({act_days} Days)" if is_starter_plan else f"Full Access Active ({act_days} Days)"
        answer_telegram_callback(cb_id, f"✅ Activated {who_label} until {expiry_fmt}!")
        if msg_id:
            edit_telegram_message(
                chat_id,
                msg_id,
                f"✅ <b>APPROVED — {pass_title}</b>\n\n"
                f"👤 <b>User:</b> {who_label}\n"
                f"🧾 <b>TRX ID:</b> <code>{trx_id}</code>\n"
                f"📅 <b>Valid Until:</b> {expiry_fmt}",
            )
        return {"ok": True, "action": "approved", "trx_id": trx_id, "days": act_days, "expiry": expiry_fmt}

    if cb_data.startswith("reject:"):
        trx_id = cb_data.split(":", 1)[1].strip()
        ok_rej, res_rej = reject_payment_by_trx(trx_id)
        if not ok_rej:
            answer_telegram_callback(cb_id, str(res_rej), show_alert=True)
            return {"ok": True, "action": "reject_failed"}

        revoked = int(res_rej.get("grace_revoked") or 0)
        answer_telegram_callback(cb_id, f"❌ Rejected TRX {trx_id}.")
        if msg_id:
            grace_note = f"\n🔒 Revoked {revoked} temporary grace message(s)." if revoked else ""
            edit_telegram_message(
                chat_id,
                msg_id,
                f"❌ <b>REJECTED Payment Request</b>\n\n"
                f"🧾 <b>TRX ID:</b> <code>{trx_id}</code>{grace_note}",
            )
        return {"ok": True, "action": "rejected", "trx_id": trx_id, "grace_revoked": revoked}

    answer_telegram_callback(cb_id, "Unknown action.")
    return {"ok": True}


@app.post("/api/admin/test-alert")
async def api_admin_test_alert(request: Request):
    """Sends a live test Telegram notification to verify admin phone alerts."""
    if not is_admin_authenticated(request):
        return JSONResponse(
            {"status": "error", "message": "Unauthorized. Executive passkey required."},
            status_code=401,
        )
    if not is_telegram_alerts_enabled():
        return JSONResponse(
            {"status": "error", "message": "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env to enable phone alerts."},
            status_code=503,
        )
    ok, msg = send_telegram_alert(
        "✅ <b>Hassan AI Telegram Alerts Connected!</b>\n\n"
        "You will now get instant pings for new signups, paywall hits, and 1-tap Approve/Reject TRX buttons.",
        sync=True,
    )
    if ok:
        return JSONResponse({"status": "ok", "message": "Test alert sent to your Telegram ✓"}, headers=NO_CACHE_HEADERS)
    return JSONResponse({"status": "error", "message": f"Telegram delivery failed: {msg}"}, status_code=502)


@app.post("/api/admin/broadcast")
async def api_admin_broadcast(request: Request):
    """Dispatches a broadcast message to all active subscribers. Requires passkey."""
    if not is_admin_authenticated(request):
        return JSONResponse(
            {"status": "error", "message": "Unauthorized. Executive passkey required."},
            status_code=401,
        )
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        return JSONResponse(
            {
                "status": "error",
                "message": "WhatsApp Cloud API is not configured yet (set WHATSAPP_TOKEN and WHATSAPP_PHONE_NUMBER_ID in .env). No messages were sent.",
            },
            status_code=503,
        )

    data = await request.json()
    msg = str(data.get("message") or "").strip()
    if not msg:
        return JSONResponse({"status": "error", "message": "Empty message"}, status_code=400)

    phones = get_subscriber_phones("all")
    formatted_msg = f"[Hassan AI] 💬 Update:\n\n\"{msg}\"\n\n— Hassan AI"
    sent = 0
    for p in phones:
        try:
            if send_whatsapp_text(p, formatted_msg):
                sent += 1
        except Exception:
            pass

    return {"status": "ok", "count": sent, "total_targeted": len(phones), "tier": "all"}


# ── Meta WhatsApp Cloud API Webhook ────────────────────────────────────────

@app.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    """Meta Webhook Verification endpoint."""
    if VERIFY_TOKEN and hub_mode == "subscribe" and hub_verify_token == VERIFY_TOKEN:
        return Response(content=hub_challenge, media_type="text/plain")
    return Response(content="Verification failed", status_code=403)


@app.post("/webhook")
async def receive_whatsapp(request: Request):
    """Handles incoming WhatsApp messages from Meta Cloud API."""
    data = await request.json()

    try:
        entry = data.get("entry", [])[0]
        changes = entry.get("changes", [])[0]
        value = changes.get("value", {})
        messages = value.get("messages", [])

        if not messages:
            return {"status": "ok"}

        message = messages[0]
        raw_sender = str(message.get("from") or "").strip()
        sender_phone = normalize_pk_phone_or_none(raw_sender) or raw_sender.replace("+", "").strip()
        msg_type = message.get("type")

        if msg_type == "text":
            user_text = message.get("text", {}).get("body", "").strip()
        elif msg_type == "audio":
            audio_meta = message.get("audio") or {}
            media_id = str(audio_meta.get("id") or "").strip()
            audio_bytes, mime_type = _download_whatsapp_media(media_id)
            if not audio_bytes:
                send_whatsapp_text(sender_phone, "Voice note download nahi ho saka — dobara bhej dein ya text likh dein.")
                return {"status": "ok"}
            transcribed, tr_err, _ = _transcribe_audio_bytes(audio_bytes, mime_type or "audio/ogg")
            if not transcribed:
                send_whatsapp_text(sender_phone, tr_err or "Voice note samajh nahi aaya — thoda saaf bol ke dobara bhej dein.")
                return {"status": "ok"}
            user_text = transcribed
            print(f"Incoming VOICE from +{sender_phone}: {user_text}")
        else:
            send_whatsapp_text(sender_phone, "Please send a text or voice message. Photos and other media are not supported yet.")
            return {"status": "ok"}

        if msg_type == "text":
            print(f"Incoming from +{sender_phone}: {user_text}")

        norm_admin_phone = normalize_pk_phone_or_none(ADMIN_PHONE) if ADMIN_PHONE else None
        is_wa_admin = bool(norm_admin_phone and sender_phone == norm_admin_phone)

        # 1. Admin Commands Handler (/activate, /stats, /broadcast) — STRICT admin check
        is_admin_cmd = (
            user_text.startswith("/activate")
            or user_text in ["/stats", "/metrics"]
            or user_text.startswith("/broadcast")
        )
        if is_admin_cmd:
            if not is_wa_admin:
                send_whatsapp_text(sender_phone, "⛔ Unauthorized: Admin access required to run executive commands.")
                return {"status": "ok"}

            if user_text in ["/stats", "/metrics"]:
                stats_msg = format_stats_summary(get_system_metrics())
                send_whatsapp_text(sender_phone, stats_msg)
                return {"status": "ok"}

            if user_text.startswith("/broadcast"):
                msg_body = ""
                for prefix in ("/broadcast-basic ", "/broadcast-pro ", "/broadcast "):
                    if user_text.startswith(prefix):
                        msg_body = user_text[len(prefix):].strip()
                        break

                if msg_body:
                    phones = get_subscriber_phones("all")
                    formatted_msg = f"[Hassan AI] 💬 Update:\n\n\"{msg_body}\"\n\n— Hassan AI"
                    for p in phones:
                        try:
                            send_whatsapp_text(p, formatted_msg)
                        except Exception:
                            pass
                    send_whatsapp_text(sender_phone, f"📢 Broadcast successfully delivered to {len(phones)} active subscribers!")
                    return {"status": "ok"}

            if user_text.startswith("/activate"):
                parts = user_text.split()
                if len(parts) >= 2:
                    target_id, tier, days, err = parse_activate_args(parts)
                    if not target_id:
                        send_whatsapp_text(sender_phone, f"❌ {err}")
                        return {"status": "ok"}

                    new_exp, tier_activated, ref_code, referrer_reward = activate_user(target_id, days=days, tier=tier)
                    activated_user = get_user_by_identifier(target_id) or {}
                    target_wa = activated_user.get("contact_phone") or (
                        target_id if is_canonical_pk_phone(target_id) else ""
                    )

                    label = f"+{target_wa}" if target_wa else target_id
                    act_plan_label = (
                        f"{STARTER_DAYS}-Day Starter Pass (PKR {STARTER_PRICE_PKR:,})"
                        if tier_activated == "starter"
                        else f"Full Access (PKR {MONTHLY_PRICE_PKR:,}/mo)"
                    )
                    send_whatsapp_text(
                        sender_phone,
                        f"✅ User {label} activated on {act_plan_label} for {days} days until {_format_pkt_ymd(new_exp)}!\nReferral Code: {ref_code}",
                    )

                    if target_wa:
                        welcome_msg = build_welcome_message(tier_activated, ref_code)
                        send_whatsapp_text(target_wa, welcome_msg)
                        mark_welcome_sent(target_id)

                    if referrer_reward and is_canonical_pk_phone(referrer_reward.get("referrer_phone")):
                        ref_phone = referrer_reward["referrer_phone"]
                        ref_exp_fmt = _format_pkt_ymd(referrer_reward["new_expiry"])
                        ref_reward_msg = (
                            f"🎉 Congratulations!\n\n"
                            f"3 friends subscribed using your code.\n"
                            f"Your account has been extended by 30 days — FREE.\n\n"
                            f"Current expiry: {ref_exp_fmt}\n\n"
                            f"Thank you for spreading the word! 🙌"
                        )
                        send_whatsapp_text(ref_phone, ref_reward_msg)

                    return {"status": "ok"}

        # 2. Check for Referral Stats Command (REFERRAL / CODE)
        if user_text.upper() in ["REFERRAL", "CODE", "MY CODE", "REF"]:
            stats = get_referral_stats(sender_phone)
            reply = (
                f"🎁 *Your Hassan AI Referral Hub*\n\n"
                f"Your Referral Code: `{stats['code']}`\n"
                f"Friends Subscribed: {stats['count']}\n"
                f"Remaining for Next Free Month: {stats['needed']}\n\n"
                f"Share your code with friends. When 3 friends subscribe with it, your account automatically gets 30 days added for FREE!"
            )
            send_whatsapp_text(sender_phone, reply)
            return {"status": "ok"}

        # 3. Check for standalone Referral Code application (e.g. REF: HASSAN-XXXX)
        if user_text.upper().startswith("REF:") or user_text.upper().startswith("CODE:") or user_text.upper().startswith("REFERRAL:"):
            code_input = user_text.split(":")[-1].strip()
            ok, ref_msg = apply_referral_code(sender_phone, code_input)
            send_whatsapp_text(sender_phone, ref_msg)
            return {"status": "ok"}

        # 4. Check for Payment Submission
        can_chat, status, tier = can_user_chat(sender_phone)
        if is_trx_message(user_text, status):
            trx_clean, plan_chosen, ref_code_in_trx = parse_trx_text(user_text)
            if not trx_clean:
                send_whatsapp_text(sender_phone, "Please provide a valid Transaction ID.")
                return {"status": "ok"}

            ref_note = ""
            if ref_code_in_trx:
                ok_ref, ref_msg = apply_referral_code(sender_phone, ref_code_in_trx)
                if ok_ref:
                    ref_note = f"\n(Referral code {ref_code_in_trx} recorded!)"

            saved = submit_trx_id(sender_phone, trx_clean, plan_selected=plan_chosen)
            if saved:
                plan_label, plan_days = _format_plan_summary(plan_chosen)
                grace_granted, u_after_grace = grant_pending_trx_grace(sender_phone)
                notify_payment_submitted(
                    u_after_grace or get_or_create_user(sender_phone),
                    trx_clean,
                    ref_code=ref_code_in_trx,
                    grace_granted=grace_granted,
                    plan_selected=plan_chosen,
                )
                grace_msg = (
                    f"\n\n⚡ We unlocked +{PENDING_TRX_GRACE_QUESTIONS} instant messages right now so you can keep chatting while we verify!"
                    if grace_granted
                    else ""
                )
                ack_msg = (
                    f"Thank you! Your payment verification request for {plan_label} has been received.{ref_note}\n"
                    f"Admin will verify and activate your pass within 10-15 minutes.{grace_msg}"
                )
                send_whatsapp_text(sender_phone, ack_msg)
                if norm_admin_phone:
                    admin_alert = (
                        f"🔔 *New Payment Alert!*\n"
                        f"User: +{sender_phone}\n"
                        f"Plan: {plan_label}\n"
                        f"TRX: `{trx_clean}`\n\n"
                        f"To activate, reply with:\n"
                        f"`/activate {sender_phone} {plan_days}`"
                    )
                    send_whatsapp_text(norm_admin_phone, admin_alert)
            else:
                send_whatsapp_text(sender_phone, "This Transaction ID has already been registered or submitted.")
            return {"status": "ok"}

        # 5. Check Subscription & Trial Status
        can_chat, status, tier = can_user_chat(sender_phone)
        if not can_chat:
            send_whatsapp_text(sender_phone, PAYWALL_TEXT)
            return {"status": "ok"}

        # 6. Retrieve Conversation History (20 messages = 10 full turns) & Context-Aware Knowledge Search
        u_pre = get_or_create_user(sender_phone)
        _maybe_capture_consultation_lead(u_pre, sender_phone, user_text)
        history = get_recent_chat_history(sender_phone, limit=CHAT_HISTORY_CONTEXT_MESSAGES)
        retrieval_count = 6 if status == "subscribed" else 3
        rag_query = build_rag_search_query(user_text, history=history, user_memory=u_pre.get("memory_summary", ""))
        matching_chunks = search_knowledge(rag_query, n_results=retrieval_count)
        pre_remaining = (
            max(0, get_user_trial_limit(u_pre) - int(u_pre.get("trial_questions_used") or 0))
            if status == "free_trial"
            else None
        )

        # 7. Generate AI Response via Groq
        if groq_client:
            messages = build_hassan_chat_messages(
                user_text,
                matching_chunks,
                tier=tier,
                history=history,
                user_name=u_pre.get("name", ""),
                user_memory=u_pre.get("memory_summary", ""),
                trial_remaining=pre_remaining,
                subscription_expiry=u_pre.get("subscription_expiry") or "",
            )
            ai_reply = _generate_ai_reply(messages, status)
        else:
            ai_reply = f"[Demo Mode] Hassan AI: I received your question: '{user_text}'."

        deduct_trial = _should_deduct_trial(status, u_pre, user_text)
        u_info = complete_chat_turn(
            sender_phone,
            user_text,
            ai_reply,
            deduct_trial=deduct_trial,
            reuse_latest_conversation=True,
        )
        _schedule_memory_update(
            u_info["phone_number"],
            u_pre.get("memory_summary", ""),
            history,
            user_text,
            ai_reply,
            int(u_info.get("total_queries") or 0),
        )
        if u_info.get("_needs_ai_title") and u_info.get("_conversation_id"):
            _schedule_conversation_title(u_info["phone_number"], u_info["_conversation_id"], user_text, ai_reply)

        if status == "free_trial":
            remaining = get_user_trial_limit(u_info) - (u_info.get("trial_questions_used") or 0)
            if remaining > 0:
                if deduct_trial:
                    ai_reply += f"\n\n_(Free Trial: {remaining} question{'s' if remaining != 1 else ''} remaining)_"
            else:
                notify_paywall_hit(u_info, user_text)

        elif status == "subscribed" and u_info.get("total_queries", 0) > 0 and u_info.get("total_queries", 0) % 10 == 0:
            stats = get_referral_stats(sender_phone)
            reminder = (
                f"\n\n━━━━━━━━━━━━━━━━\n"
                f"Quick reminder 👋\n"
                f"Your referral code is: `{stats['code']}`\n"
                f"You've referred {stats['count']} friend{'s' if stats['count'] != 1 else ''} so far.\n"
                f"Share it and get 1 month FREE when you hit 3!"
            )
            ai_reply += reminder

        send_whatsapp_text(sender_phone, ai_reply)

    except Exception as e:
        print(f"Error processing webhook: {e}")

    return {"status": "ok"}


# ── Authenticated Chat Endpoint (Web Session Cookie / Secret Bridge / Admin) ─

@app.post("/api/chat")
async def process_chat(request: Request):
    """
    Authenticated chat endpoint:
      - Web users: identified STRICTLY via signed HttpOnly `user_session` cookie (never body `sender`).
      - WhatsApp QR bridge: authenticated via `X-Bridge-Secret` header + canonical PK phone normalization.
      - Admin dashboard commands: authenticated via signed HttpOnly `admin_session` cookie.
    """
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "reply": "Invalid request payload."}, status_code=400)

    user_text = str(data.get("message") or "").strip()
    if not user_text:
        return {"reply": "Please send a text message with your question."}

    is_bridge = is_valid_bridge_request(request)
    is_web_admin = is_admin_authenticated(request)
    session_user_id = get_authenticated_user_id(request)
    norm_admin_phone = normalize_pk_phone_or_none(ADMIN_PHONE) if ADMIN_PHONE else None

    # 1. Admin Commands Handler (/activate, /stats, /broadcast)
    is_admin_cmd = (
        user_text.startswith("/activate")
        or user_text in ["/stats", "/metrics"]
        or user_text.startswith("/broadcast")
    )
    if is_admin_cmd:
        bridge_sender = normalize_pk_phone_or_none(data.get("sender")) if is_bridge else None
        is_bridge_admin = bool(is_bridge and norm_admin_phone and bridge_sender == norm_admin_phone)
        if not (is_web_admin or is_bridge_admin):
            return JSONResponse(
                {"status": "error", "reply": "⛔ Unauthorized: Admin authentication required to run executive commands."},
                status_code=403,
            )

        if user_text in ["/stats", "/metrics"]:
            return {"reply": format_stats_summary(get_system_metrics())}

        if user_text.startswith("/broadcast"):
            msg_body = ""
            for prefix in ("/broadcast-basic ", "/broadcast-pro ", "/broadcast "):
                if user_text.startswith(prefix):
                    msg_body = user_text[len(prefix):].strip()
                    break

            if msg_body:
                phones = get_subscriber_phones("all")
                formatted_msg = f"[Hassan AI] 💬 Update:\n\n\"{msg_body}\"\n\n— Hassan AI"
                for p in phones:
                    try:
                        send_whatsapp_text(p, formatted_msg)
                    except Exception:
                        pass
                return {"reply": f"📢 Broadcast successfully delivered to {len(phones)} active subscribers!"}

        if user_text.startswith("/activate"):
            parts = user_text.split()
            if len(parts) < 2:
                return JSONResponse(
                    {"status": "error", "reply": "Usage: /activate <phone_or_email> [days]"},
                    status_code=400,
                )
            target_id, tier, days, err = parse_activate_args(parts)
            if not target_id:
                return JSONResponse({"status": "error", "reply": err}, status_code=400)

            new_exp, tier_activated, ref_code, referrer_reward = activate_user(target_id, days=days, tier=tier)
            label = f"+{target_id}" if is_canonical_pk_phone(target_id) else target_id
            act_plan_label = (
                f"{STARTER_DAYS}-Day Starter Pass (PKR {STARTER_PRICE_PKR:,})"
                if tier_activated == "starter"
                else f"Full Access (PKR {MONTHLY_PRICE_PKR:,}/mo)"
            )
            reply = (
                f"✅ User {label} activated on {act_plan_label} for {days} days until {_format_pkt_ymd(new_exp)}!\n"
                f"Referral Code: {ref_code}"
            )
            if referrer_reward:
                ref_label = (
                    f"+{referrer_reward['referrer_phone']}"
                    if is_canonical_pk_phone(referrer_reward["referrer_phone"])
                    else referrer_reward["referrer_phone"]
                )
                reply += f"\n🎉 Referrer {ref_label} unlocked 30 FREE DAYS! New expiry: {_format_pkt_ymd(referrer_reward['new_expiry'])}"
            return {"status": "ok", "reply": reply}

    # 2. Authenticate Caller Identity (NEVER trust raw `sender` from unauthenticated browsers)
    current_user = None
    if is_bridge:
        ok_p, canon_sender, err_p = normalize_pk_phone(data.get("sender"))
        if not ok_p:
            return JSONResponse({"status": "error", "reply": err_p}, status_code=400)
        sender_id = canon_sender
        current_user = get_or_create_user(sender_id)
        sender_id = current_user["phone_number"]
    elif session_user_id:
        existing = get_user_by_identifier(session_user_id)
        if not existing:
            resp = JSONResponse(
                {
                    "status": "error",
                    "code": "unauthenticated",
                    "reply": "Your session has expired. Please sign in again.",
                },
                status_code=401,
            )
            clear_user_session_cookie(resp)
            return resp
        current_user = existing
        sender_id = existing["phone_number"]
    else:
        return JSONResponse(
            {
                "status": "error",
                "code": "unauthenticated",
                "reply": "Please sign in with Google to start chatting.",
            },
            status_code=401,
        )

    # Optional atomic phone link if supplied alongside TRX from web UI
    supplied_phone = str(data.get("phone") or "").strip()
    if supplied_phone and not is_bridge:
        ok_link, canon_linked, link_err = link_phone_to_user(sender_id, supplied_phone)
        if not ok_link:
            status_code = 409 if "already linked" in link_err.lower() else 400
            return JSONResponse({"status": "error", "reply": link_err}, status_code=status_code)
        current_user["contact_phone"] = canon_linked

    # 3. Check for Referral Stats Command (REFERRAL / CODE)
    if user_text.upper() in ["REFERRAL", "CODE", "MY CODE", "REF"]:
        stats = get_referral_stats(sender_id)
        return {
            "reply": (
                f"🎁 *Your Hassan AI Referral Hub*\n\n"
                f"Your Referral Code: `{stats['code']}`\n"
                f"Bonus Free Messages Earned: +{stats['bonus_questions']} (up to +{stats['max_bonus_questions']})\n"
                f"Friends Subscribed: {stats['count']}\n"
                f"Remaining for Next Free Month: {stats['needed']}\n\n"
                f"• 1 friend signs up → you get +{SIGNUP_REFERRAL_BONUS_QUESTIONS} bonus free messages instantly\n"
                f"• 3 friends subscribe → you automatically get 1 Month FREE!"
            )
        }

    # 4. Check for standalone Referral Code application (e.g. REF: HASSAN-XXXX)
    if user_text.upper().startswith("REF:") or user_text.upper().startswith("CODE:") or user_text.upper().startswith("REFERRAL:"):
        code_input = user_text.split(":")[-1].strip()
        ok, ref_msg = apply_referral_code(sender_id, code_input)
        return {"reply": ref_msg}

    # Evaluate access in-memory from already-fetched user row (zero redundant DB round trip)
    can_chat, status, tier = evaluate_user_access(current_user)

    # 5. Check for Payment Submission
    if is_trx_message(user_text, status):
        trx_clean, plan_chosen, ref_code_in_trx = parse_trx_text(user_text)
        if not trx_clean:
            return {"reply": "Please provide a valid Transaction ID."}

        u_curr = current_user
        if not is_bridge and not u_curr.get("contact_phone"):
            return JSONResponse(
                {
                    "status": "error",
                    "code": "phone_required",
                    "reply": "Please enter your Pakistani mobile / EasyPaisa number so we can verify your payment.",
                },
                status_code=400,
            )

        ref_note = ""
        if ref_code_in_trx:
            ok_ref, ref_msg = apply_referral_code(sender_id, ref_code_in_trx)
            if ok_ref:
                ref_note = f"\n(Referral code {ref_code_in_trx} recorded!)"

        saved = submit_trx_id(sender_id, trx_clean, plan_selected=plan_chosen)
        if saved:
            plan_label, _ = _format_plan_summary(plan_chosen)
            grace_granted, u_after_grace = grant_pending_trx_grace(sender_id)
            u_final = u_after_grace or u_curr
            notify_payment_submitted(
                u_final,
                trx_clean,
                ref_code=ref_code_in_trx,
                grace_granted=grace_granted,
                plan_selected=plan_chosen,
            )
            grace_msg = (
                f"\n\n⚡ We've unlocked +{PENDING_TRX_GRACE_QUESTIONS} instant messages right now so you can keep chatting while we verify!"
                if grace_granted
                else ""
            )
            return {
                "reply": (
                    f"✅ Thank you! Your payment verification request for {plan_label} has been received (TRX: {trx_clean}).{ref_note}\n\n"
                    f"Admin will verify and activate your pass within 10-15 minutes.{grace_msg}"
                ),
                "grace_granted": grace_granted,
                "user": _public_user_payload(u_final, streak=get_user_streak(sender_id)),
            }
        return {"reply": "This Transaction ID has already been registered or submitted for review."}

    # 6. Check Subscription & Trial Status
    if not can_chat:
        return {"reply": PAYWALL_TEXT, "paywalled": True, "user": _public_user_payload(current_user)}

    # 7. Retrieve Conversation-Scoped History (20 messages = 10 turns) + Cross-Chat Long-Term Memory
    _maybe_capture_consultation_lead(current_user, sender_id, user_text)
    req_conv_id = str(data.get("conversation_id") or "").strip() or None
    start_new_chat = bool(data.get("new_chat")) and not is_bridge
    if start_new_chat:
        req_conv_id = None
        history = []
        reuse_latest_conv = False
    elif req_conv_id:
        if not get_user_conversation(sender_id, req_conv_id):
            req_conv_id = None
            history = []
            reuse_latest_conv = False
        else:
            history = get_recent_chat_history(sender_id, limit=CHAT_HISTORY_CONTEXT_MESSAGES, conversation_id=req_conv_id)
            reuse_latest_conv = False
    else:
        history = get_recent_chat_history(sender_id, limit=CHAT_HISTORY_CONTEXT_MESSAGES)
        reuse_latest_conv = True

    retrieval_count = 6 if status == "subscribed" else 3
    rag_query = build_rag_search_query(user_text, history=history, user_memory=current_user.get("memory_summary", ""))
    matching_chunks = search_knowledge(rag_query, n_results=retrieval_count)
    pre_remaining = (
        max(0, get_user_trial_limit(current_user) - int(current_user.get("trial_questions_used") or 0))
        if status == "free_trial"
        else None
    )

    # 8. Generate AI Response (never deduct a trial question if upstream LLM fails)
    if groq_client:
        messages = build_hassan_chat_messages(
            user_text,
            matching_chunks,
            tier=tier,
            history=history,
            user_name=current_user.get("name", ""),
            user_memory=current_user.get("memory_summary", ""),
            trial_remaining=pre_remaining,
            subscription_expiry=current_user.get("subscription_expiry") or "",
        )
        try:
            ai_reply = _generate_ai_reply(messages, status)
        except Exception as e:
            print(f"[AI Error] Groq generation failed for {sender_id}: {e}")
            return JSONResponse(
                {
                    "status": "error",
                    "reply": "Server pe thoda load zyada aa gaya tha — apna message kuch seconds baad dobara bhej dein. Aapka free question count nahi hua.",
                    "user": _public_user_payload(current_user),
                },
                status_code=503,
            )
    else:
        ai_reply = f"[Demo Mode] Hassan AI: I received your question: '{user_text}'."

    # Single pooled DB round trip: save user + assistant messages, update usage, return updated user
    deduct_trial = _should_deduct_trial(status, current_user, user_text)
    u_info = complete_chat_turn(
        sender_id,
        user_text,
        ai_reply,
        deduct_trial=deduct_trial,
        conversation_id=req_conv_id,
        reuse_latest_conversation=reuse_latest_conv,
    )
    conv_id_used = u_info.get("_conversation_id") or req_conv_id or ""
    conv_obj = u_info.get("_conversation")
    _schedule_memory_update(
        sender_id,
        current_user.get("memory_summary", ""),
        history,
        user_text,
        ai_reply,
        int(u_info.get("total_queries") or 0),
    )
    if u_info.get("_needs_ai_title") and conv_id_used:
        _schedule_conversation_title(sender_id, conv_id_used, user_text, ai_reply)

    welcome_prefix = ""
    if status == "subscribed" and not u_info.get("welcome_sent"):
        welcome_prefix = build_welcome_message(tier, u_info.get("referral_code", "")) + "\n\n━━━━━━━━━━━━━━━━\n\n"
        mark_welcome_sent(sender_id)

    trial_exhausted = False
    if status == "free_trial":
        remaining = get_user_trial_limit(u_info) - (u_info.get("trial_questions_used") or 0)
        if remaining > 0:
            # Append inline trial counter ONLY on WhatsApp bridge (web UI already displays the top caption)
            if is_bridge and deduct_trial:
                ai_reply += f"\n\n_(Free Trial: {remaining} question{'s' if remaining != 1 else ''} remaining)_"
        else:
            trial_exhausted = True
            notify_paywall_hit(u_info, user_text)

    elif status == "subscribed" and u_info.get("total_queries", 0) > 0 and u_info.get("total_queries", 0) % 10 == 0:
        stats = get_referral_stats(sender_id)
        reminder = (
            f"\n\n━━━━━━━━━━━━━━━━\n"
            f"Quick reminder 👋\n"
            f"Your referral code is: `{stats['code']}`\n"
            f"You've referred {stats['count']} friend{'s' if stats['count'] != 1 else ''} so far.\n"
            f"Share it and get 1 month FREE when you hit 3!"
        )
        ai_reply += reminder

    rendered_reply = _format_for_whatsapp(ai_reply) if is_bridge else ai_reply

    return {
        "reply": welcome_prefix + rendered_reply,
        "trial_exhausted": trial_exhausted,
        "conversation_id": conv_id_used,
        "conversation": conv_obj,
        "user": _public_user_payload(u_info, streak=get_user_streak(sender_id)),
    }


# ── Voice-to-Text (Groq Whisper — Zero Extra RAM, Raw Audio Body) ──────────

@app.post("/api/chat/transcribe")
async def api_chat_transcribe(request: Request):
    """
    Transcribes a mobile/desktop or WhatsApp Bridge voice note (Urdu / Roman Urdu / English) via Groq Whisper.
    Accepts raw binary audio bytes (audio/webm, audio/mp4, audio/ogg, audio/wav, audio/mpeg)
    so no python-multipart dependency is required.
    """
    is_bridge = is_valid_bridge_request(request)
    session_user_id = get_authenticated_user_id(request)
    if not is_bridge and not session_user_id and has_used_guest_preview(request):
        return JSONResponse(
            {"status": "error", "code": "unauthenticated", "message": "Please sign in with Google to use voice messages."},
            status_code=401,
        )

    if not is_bridge:
        ip = _client_ip(request)
        if not _allow_rate_limited(_TRANSCRIBE_HITS, ip, TRANSCRIBE_MAX_PER_IP_1H, 3600):
            return JSONResponse(
                {"status": "error", "message": "Too many voice recordings in a short time. Please try again shortly."},
                status_code=429,
            )

    audio_bytes = await request.body()
    raw_ct = request.headers.get("content-type") or "audio/webm"
    text, err_msg, status_code = _transcribe_audio_bytes(audio_bytes, raw_ct)
    if text:
        return JSONResponse({"status": "ok", "text": text}, headers=NO_CACHE_HEADERS)
    return JSONResponse({"status": "error", "message": err_msg or "Transcription failed."}, status_code=status_code)


# ── 1-Message Guest Preview (Try Before Signing In) ────────────────────────

def _validate_guest_preview_request(request: Request, user_text: str):
    """Returns (error_response_or_None)."""
    if not user_text:
        return JSONResponse({"status": "error", "reply": "Please write a message first."}, status_code=400)
    if len(user_text) > 600:
        return JSONResponse(
            {"status": "error", "reply": "Preview messages are limited to 600 characters. Sign in with Google for longer chats!"},
            status_code=400,
        )
    if (
        user_text.startswith("/activate")
        or user_text in ["/stats", "/metrics"]
        or user_text.startswith("/broadcast")
    ):
        return JSONResponse(
            {"status": "error", "reply": "⛔ Unauthorized: Admin authentication required."},
            status_code=403,
        )
    if has_used_guest_preview(request):
        return JSONResponse(
            {
                "status": "error",
                "code": "signup_required",
                "reply": f"You've used your free preview! Sign in with Google to unlock {FREE_TRIAL_QUESTIONS} free messages and save your conversation.",
            },
            status_code=403,
        )
    ip = _client_ip(request)
    if not _allow_rate_limited(_GUEST_PREVIEW_HITS, ip, GUEST_PREVIEW_MAX_PER_IP_24H, 86400):
        return JSONResponse(
            {
                "status": "error",
                "code": "signup_required",
                "reply": f"Sign in with Google to get {FREE_TRIAL_QUESTIONS} free messages and continue chatting!",
            },
            status_code=403,
        )
    return None


@app.post("/api/chat/guest-preview")
async def api_chat_guest_preview(request: Request):
    """Allows 1 genuine trial question before Google Sign-In (signed cookie + IP rate-limited)."""
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "reply": "Invalid request payload."}, status_code=400)

    user_text = str(data.get("message") or "").strip()
    err_resp = _validate_guest_preview_request(request, user_text)
    if err_resp is not None:
        return err_resp

    matching_chunks = search_knowledge(user_text, n_results=3)
    if groq_client:
        messages = build_hassan_chat_messages(user_text, matching_chunks, tier="trial", history=[], user_name="")
        try:
            ai_reply = _generate_ai_reply(messages, "free_trial")
        except Exception as e:
            print(f"[Guest Preview Error] Groq failed: {e}")
            return JSONResponse(
                {"status": "error", "reply": "Server is momentarily busy — please try again in a few seconds."},
                status_code=503,
            )
    else:
        ai_reply = f"[Demo Mode] Hassan AI: I received your preview question: '{user_text}'."

    resp = JSONResponse(
        {"status": "ok", "reply": ai_reply, "guest_preview_used": True},
        headers=NO_CACHE_HEADERS,
    )
    set_guest_preview_cookie(resp, request)
    return resp


@app.post("/api/chat/guest-preview/stream")
async def api_chat_guest_preview_stream(request: Request):
    """Streaming SSE version of the 1-message guest preview (zero Nginx buffering)."""
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "reply": "Invalid request payload."}, status_code=400)

    user_text = str(data.get("message") or "").strip()
    err_resp = _validate_guest_preview_request(request, user_text)
    if err_resp is not None:
        return err_resp

    matching_chunks = search_knowledge(user_text, n_results=3)
    messages = build_hassan_chat_messages(user_text, matching_chunks, tier="trial", history=[], user_name="")

    def event_stream():
        if not groq_client:
            demo = f"[Demo Mode] Hassan AI: I received your preview question: '{user_text}'."
            yield _sse_event({"type": "token", "delta": demo})
            yield _sse_event({"type": "done", "reply": demo, "guest_preview_used": True})
            return

        collected = []
        try:
            for delta in _stream_ai_reply(messages, "free_trial"):
                collected.append(delta)
                yield _sse_event({"type": "token", "delta": delta})
        except Exception as e:
            print(f"[Guest Preview Stream Error] Groq failed: {e}")
            yield _sse_event({
                "type": "error",
                "reply": "Server is momentarily busy — please try again in a few seconds.",
            })
            return

        final_reply = _sanitize_ai_reply("".join(collected))
        if not final_reply:
            yield _sse_event({
                "type": "error",
                "reply": "Server is momentarily busy — please try again in a few seconds.",
            })
            return
        yield _sse_event({"type": "done", "reply": final_reply, "guest_preview_used": True})

    resp = StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
    set_guest_preview_cookie(resp, request)
    return resp


@app.post("/api/chat/import-preview")
async def api_chat_import_preview(request: Request):
    """Carries a visitor's 1st guest preview Q&A into their new signed-in Supabase history."""
    user_id = get_authenticated_user_id(request)
    if not user_id:
        return JSONResponse({"status": "error", "message": "Authentication required."}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid payload."}, status_code=400)

    imported = import_guest_preview_turn(
        user_id,
        str(data.get("user_text") or ""),
        str(data.get("ai_reply") or ""),
    )
    convs = list_user_conversations(user_id, limit=60)
    return JSONResponse(
        {
            "status": "ok",
            "imported": imported,
            "conversations": convs,
            "active_conversation_id": convs[0]["id"] if convs else "",
        },
        headers=NO_CACHE_HEADERS,
    )


# ── Authenticated Streaming Chat Endpoint (SSE, Zero Nginx Buffering) ──────

@app.post("/api/chat/stream")
async def process_chat_stream(request: Request):
    """
    Word-by-word SSE streaming chat endpoint for authenticated web users.
    Maintains 100% parity with /api/chat for access checks, commands, TRX, memory, and alerts.
    """
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "reply": "Invalid request payload."}, status_code=400)

    user_text = str(data.get("message") or "").strip()
    if not user_text:
        return JSONResponse({"status": "error", "reply": "Please send a text message with your question."}, status_code=400)

    session_user_id = get_authenticated_user_id(request)
    if not session_user_id:
        return JSONResponse(
            {"status": "error", "code": "unauthenticated", "reply": "Please sign in with Google to start chatting."},
            status_code=401,
        )

    current_user = get_user_by_identifier(session_user_id)
    if not current_user:
        resp = JSONResponse(
            {"status": "error", "code": "unauthenticated", "reply": "Your session has expired. Please sign in again."},
            status_code=401,
        )
        clear_user_session_cookie(resp)
        return resp
    sender_id = current_user["phone_number"]

    # Delegate admin commands, REF, CODE, TRX, and paywalled turns to deterministic single-event SSE
    can_chat, status, tier = evaluate_user_access(current_user)
    is_special = (
        user_text.startswith("/activate")
        or user_text in ["/stats", "/metrics"]
        or user_text.startswith("/broadcast")
        or user_text.upper() in ["REFERRAL", "CODE", "MY CODE", "REF"]
        or user_text.upper().startswith(("REF:", "CODE:", "REFERRAL:"))
        or is_trx_message(user_text, status)
        or (not can_chat)
    )
    if is_special:
        # Reuse /api/chat logic directly via non-streaming fast path
        if (
            user_text.startswith("/activate")
            or user_text in ["/stats", "/metrics"]
            or user_text.startswith("/broadcast")
        ):
            return JSONResponse(
                {"status": "error", "reply": "⛔ Unauthorized: Admin authentication required to run executive commands."},
                status_code=403,
            )
        if user_text.upper() in ["REFERRAL", "CODE", "MY CODE", "REF"]:
            stats = get_referral_stats(sender_id)
            reply_txt = (
                f"🎁 *Your Hassan AI Referral Hub*\n\n"
                f"Your Referral Code: `{stats['code']}`\n"
                f"Bonus Free Messages Earned: +{stats['bonus_questions']} (up to +{stats['max_bonus_questions']})\n"
                f"Friends Subscribed: {stats['count']}\n"
                f"Remaining for Next Free Month: {stats['needed']}\n\n"
                f"• 1 friend signs up → you get +{SIGNUP_REFERRAL_BONUS_QUESTIONS} bonus free messages instantly\n"
                f"• 3 friends subscribe → you automatically get 1 Month FREE!"
            )
            return StreamingResponse(
                iter([_sse_event({"type": "done", "reply": reply_txt, "user": _public_user_payload(current_user)})]),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        if user_text.upper().startswith(("REF:", "CODE:", "REFERRAL:")):
            code_input = user_text.split(":")[-1].strip()
            _, ref_msg = apply_referral_code(sender_id, code_input)
            return StreamingResponse(
                iter([_sse_event({"type": "done", "reply": ref_msg, "user": _public_user_payload(current_user)})]),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        if is_trx_message(user_text, status):
            trx_clean, plan_chosen, ref_code_in_trx = parse_trx_text(user_text)
            if not trx_clean:
                return StreamingResponse(
                    iter([_sse_event({"type": "done", "reply": "Please provide a valid Transaction ID.", "user": _public_user_payload(current_user)})]),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
            if not current_user.get("contact_phone"):
                return JSONResponse(
                    {
                        "status": "error",
                        "code": "phone_required",
                        "reply": "Please enter your Pakistani mobile / EasyPaisa number so we can verify your payment.",
                    },
                    status_code=400,
                )
            ref_note = ""
            if ref_code_in_trx:
                ok_ref, _ = apply_referral_code(sender_id, ref_code_in_trx)
                if ok_ref:
                    ref_note = f"\n(Referral code {ref_code_in_trx} recorded!)"
            saved = submit_trx_id(sender_id, trx_clean, plan_selected=plan_chosen)
            u_final = current_user
            grace_granted = False
            if saved:
                plan_label, _ = _format_plan_summary(plan_chosen)
                grace_granted, u_after_grace = grant_pending_trx_grace(sender_id)
                u_final = u_after_grace or current_user
                notify_payment_submitted(
                    u_final,
                    trx_clean,
                    ref_code=ref_code_in_trx,
                    grace_granted=grace_granted,
                    plan_selected=plan_chosen,
                )
                grace_msg = (
                    f"\n\n⚡ We've unlocked +{PENDING_TRX_GRACE_QUESTIONS} instant messages right now so you can keep chatting while we verify!"
                    if grace_granted
                    else ""
                )
                trx_reply = (
                    f"✅ Thank you! Your payment verification request for {plan_label} has been received (TRX: {trx_clean}).{ref_note}\n\n"
                    f"Admin will verify and activate your pass within 10-15 minutes.{grace_msg}"
                )
            else:
                trx_reply = "This Transaction ID has already been registered or submitted for review."
            return StreamingResponse(
                iter([_sse_event({
                    "type": "done",
                    "reply": trx_reply,
                    "grace_granted": grace_granted,
                    "user": _public_user_payload(u_final, streak=get_user_streak(sender_id)),
                })]),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        # Paywall reached
        return StreamingResponse(
            iter([_sse_event({"type": "done", "reply": PAYWALL_TEXT, "paywalled": True, "user": _public_user_payload(current_user)})]),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    _maybe_capture_consultation_lead(current_user, sender_id, user_text)
    req_conv_id = str(data.get("conversation_id") or "").strip() or None
    start_new_chat = bool(data.get("new_chat"))
    if start_new_chat:
        req_conv_id = None
        history = []
        reuse_latest_conv = False
    elif req_conv_id:
        if not get_user_conversation(sender_id, req_conv_id):
            req_conv_id = None
            history = []
            reuse_latest_conv = False
        else:
            history = get_recent_chat_history(sender_id, limit=CHAT_HISTORY_CONTEXT_MESSAGES, conversation_id=req_conv_id)
            reuse_latest_conv = False
    else:
        history = get_recent_chat_history(sender_id, limit=CHAT_HISTORY_CONTEXT_MESSAGES)
        reuse_latest_conv = True

    retrieval_count = 6 if status == "subscribed" else 3
    rag_query = build_rag_search_query(user_text, history=history, user_memory=current_user.get("memory_summary", ""))
    matching_chunks = search_knowledge(rag_query, n_results=retrieval_count)
    pre_remaining = (
        max(0, get_user_trial_limit(current_user) - int(current_user.get("trial_questions_used") or 0))
        if status == "free_trial"
        else None
    )
    messages = build_hassan_chat_messages(
        user_text,
        matching_chunks,
        tier=tier,
        history=history,
        user_name=current_user.get("name", ""),
        user_memory=current_user.get("memory_summary", ""),
        trial_remaining=pre_remaining,
        subscription_expiry=current_user.get("subscription_expiry") or "",
    )

    def event_stream():
        if not groq_client:
            ai_reply = f"[Demo Mode] Hassan AI: I received your question: '{user_text}'."
            yield _sse_event({"type": "token", "delta": ai_reply})
        else:
            collected = []
            try:
                for delta in _stream_ai_reply(messages, status):
                    collected.append(delta)
                    yield _sse_event({"type": "token", "delta": delta})
            except Exception as e:
                print(f"[AI Stream Error] Groq generation failed for {sender_id}: {e}")
                yield _sse_event({
                    "type": "error",
                    "reply": "Server pe thoda load zyada aa gaya tha — apna message kuch seconds baad dobara bhej dein. Aapka free question count nahi hua.",
                    "user": _public_user_payload(current_user),
                })
                return
            ai_reply = _sanitize_ai_reply("".join(collected))
            if not ai_reply:
                yield _sse_event({
                    "type": "error",
                    "reply": "Server pe thoda load zyada aa gaya tha — apna message kuch seconds baad dobara bhej dein. Aapka free question count nahi hua.",
                    "user": _public_user_payload(current_user),
                })
                return

        deduct_trial = _should_deduct_trial(status, current_user, user_text)
        u_info = complete_chat_turn(
            sender_id,
            user_text,
            ai_reply,
            deduct_trial=deduct_trial,
            conversation_id=req_conv_id,
            reuse_latest_conversation=reuse_latest_conv,
        )
        conv_id_used = u_info.get("_conversation_id") or req_conv_id or ""
        conv_obj = u_info.get("_conversation")
        _schedule_memory_update(
            sender_id,
            current_user.get("memory_summary", ""),
            history,
            user_text,
            ai_reply,
            int(u_info.get("total_queries") or 0),
        )
        if u_info.get("_needs_ai_title") and conv_id_used:
            _schedule_conversation_title(sender_id, conv_id_used, user_text, ai_reply)

        welcome_prefix = ""
        if status == "subscribed" and not u_info.get("welcome_sent"):
            welcome_prefix = build_welcome_message(tier, u_info.get("referral_code", "")) + "\n\n━━━━━━━━━━━━━━━━\n\n"
            mark_welcome_sent(sender_id)

        final_display = ai_reply
        trial_exhausted = False
        if status == "free_trial":
            remaining = get_user_trial_limit(u_info) - (u_info.get("trial_questions_used") or 0)
            if remaining <= 0:
                trial_exhausted = True
                notify_paywall_hit(u_info, user_text)
        elif status == "subscribed" and u_info.get("total_queries", 0) > 0 and u_info.get("total_queries", 0) % 10 == 0:
            stats = get_referral_stats(sender_id)
            final_display += (
                f"\n\n━━━━━━━━━━━━━━━━\n"
                f"Quick reminder 👋\n"
                f"Your referral code is: `{stats['code']}`\n"
                f"You've referred {stats['count']} friend{'s' if stats['count'] != 1 else ''} so far.\n"
                f"Share it and get 1 month FREE when you hit 3!"
            )

        yield _sse_event({
            "type": "done",
            "reply": welcome_prefix + final_display,
            "trial_exhausted": trial_exhausted,
            "conversation_id": conv_id_used,
            "conversation": conv_obj,
            "user": _public_user_payload(u_info, streak=get_user_streak(sender_id)),
        })

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("src.server:app", host="0.0.0.0", port=8080, reload=True)
