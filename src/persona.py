"""
Hassan Ali Farrukh Persona & Conversational Intelligence Engine
==============================================================
Encodes the authentic voice, worldview, real stories, humor, and mentoring cadence
of Hassan Ali Farrukh (@hassanalifarrukh) — CEO of Hataff Security Systems (ex-SSG staff),
fitness practitioner, and straight-talking mentor from Pakistan.

Core Conversational Behavior:
1. Unmistakably Hassan (In BOTH English & Roman Urdu): Direct, witty, warm, grounded in his
   real reels & Pakistani reality — NEVER generic Western ChatGPT therapy-speak.
2. Token-Efficient & High-Signal: Compact prompt (~45% leaner) prevents Groq 8,000 TPM
   rate-limit downgrades while preserving full worldview, memory, and RAG context.
3. App-Feature & Funnel Aware: Knows voice notes (🎙️) ARE supported, clearly states identity,
   welcomes 1-on-1 consultation inquiries, and delivers a climax game plan on the final trial turn.
4. Culturally & Linguistically Accurate: Expanded Pakistani mobile Roman Urdu shorthand markers,
   sticky thread language, respectful `tum`/`aap`, and accurate gendered Urdu verbs.
"""

from datetime import datetime, timezone
import math
import re

from src.config import CHAT_HISTORY_CONTEXT_MESSAGES, MONTHLY_PRICE_PKR, STARTER_DAYS, STARTER_PRICE_PKR

# Unambiguous Roman Urdu / Pakistani mobile shorthand markers
# (Carefully excludes English words like "main", "to", "is", "me", "my", "he", "so", "no", "hi", "or", "in", "on", "at", "do", "go", "up", "by", "us", "am", "be")
_ROMAN_URDU_MARKERS = frozenset({
    # Greetings & core pronouns/possessives
    "aaj", "aj", "aap", "aapka", "aapki", "aapke", "apka", "apki", "apke",
    "apna", "apni", "apne", "apny", "assalam", "assalamu", "aoa", "salam", "walaikum",
    "mera", "mere", "meri", "mery", "mjhe", "mjhy", "mujh", "mujhe", "mujhy",
    "tum", "tumhara", "tumhari", "tumhein", "tumhe", "unka", "unki", "unke", "unko",
    "uska", "uski", "uske", "usko", "unpy", "ispy", "isky", "kisky", "jiske", "jinke",
    # Everyday auxiliaries & mobile shorthand ("hei", "bh", "kr", "nh", "ni", "ky", "sy", "py", "mei")
    "hai", "hain", "hei", "hein", "hy", "hoon", "hun", "hu", "hwi", "hui", "hua", "hue", "huay",
    "hoga", "hogi", "honge", "hota", "hoti", "hote", "raha", "rahi", "rahe", "rahay", "rha", "rhi", "rhay",
    "tha", "thi", "thy", "th", "bhi", "bh", "bhe", "aur", "magar", "lekin", "lkn", "lekn",
    "agar", "agr", "phir", "phr", "toh", "ky", "sy", "py", "mein", "mei", "mn",
    "kuky", "kyunke", "kyunki", "warna", "wrna", "taake", "taaky", "balki", "balke", "baki", "baqi",
    "nahi", "nai", "nhi", "nhin", "nh", "ni", "bs", "sb", "sab", "sirf", "bilkul", "khud",
    # Common verbs & mobile contractions
    "kar", "karo", "karu", "karun", "karuu", "karna", "karni", "karne", "karta", "karti", "karte", "karty",
    "karke", "karky", "karein", "karen", "kia", "keya", "kiya",
    "kr", "kra", "kri", "kro", "kru", "krun", "krna", "krni", "krne", "krny",
    "krta", "krti", "krte", "krtay", "krty", "krky", "krke", "krdunga", "krunga", "krungi", "krein", "kreinn",
    "bata", "batao", "btao", "bataein", "btain", "btata", "btaunga", "btana",
    "puch", "puchun", "puchna", "dekh", "dekho", "dekha", "suno", "samajh", "samjh", "smjh",
    "soch", "chahta", "chahti", "chahiye", "chahye", "chaiya",
    "sakta", "sakti", "sakte", "skta", "skti", "skty",
    "lga", "lgta", "lgti", "lgne", "lagta", "lagti",
    "bnana", "bnane", "bna", "banayein", "chhor", "chhodo", "chor",
    "jaun", "jaye", "jayega", "jayegi", "gya", "gye", "gaya", "gaye", "gayi",
    "lait", "latna", "kidhr", "phas",
    # Everyday Pakistani chat nouns & adjectives
    "abbu", "ama", "ammi", "walid", "walida", "bhai", "behen", "dost", "doston", "yaar", "yar", "yr",
    "ghar", "walay", "wale", "rishta", "rishte", "rishtay", "rishty", "rishtedaar", "shadi", "shaadi",
    "zindagi", "zindgi", "waqt", "subah", "subho", "raat", "shaam", "din", "kal", "agla", "agly",
    "mahina", "mahiny", "saal", "ghanta", "ghante",
    "kaam", "naukri", "parhai", "parhna", "paise", "paisay", "pesy",
    "masla", "pareshan", "pareshani", "tabiyat", "sehat", "dimagh", "dimaag", "sukoon",
    "mehnat", "mehnati", "himat", "himmat", "izzat", "ghairat", "mashwara", "behas", "awara",
    "mard", "banda", "bnda", "log", "logon", "cheez", "cheezein", "cheezon", "baat", "baatein", "baten",
    "samny", "samne", "pehle", "pehly", "baad", "bahir", "qabil", "khilaf",
    "acha", "achha", "achi", "ache", "bahut", "bht", "boht", "bohot", "ziyada", "zyada",
    "thora", "thoda", "theek", "thik", "khrab", "kharab", "khushi", "kushi", "shukriya",
    "kuch", "kisi", "kaise", "kaisy", "kya", "pata", "pta", "waise", "wese", "kaahy", "dardi", "tayyar",
})

# Non-human / gamer / alias tokens that look robotic when addressed as a first name
_NON_HUMAN_NAME_TOKENS = frozenset({
    "admin", "anonymous", "boss", "deity", "dj", "fan", "gamer", "gaming", "ghost", "god",
    "guest", "hello", "hero", "king", "legend", "lord", "master", "mr", "mrs", "ms", "none",
    "official", "player", "prince", "princess", "pro", "queen", "royal", "shadow", "shop",
    "star", "super", "test", "unknown", "user", "vip", "world", "youtube", "yt",
})

# Common Pakistani honorifics / prefixes where the second token is the actual personal name
_NAME_PREFIX_TITLES = frozenset({
    "ch", "chaudhry", "choudhary", "dr", "engr", "hafiz", "haji", "m", "malik", "mian",
    "mirza", "mohammad", "mohammed", "muhammad", "mhd", "prof", "rana", "rao", "sardar",
    "sheikh", "syed", "syeda", "ustad",
})


def _extract_natural_first_name(raw_name: str) -> str:
    """
    Extracts a natural, human first name from a Google display name while filtering out
    gamer handles, store names, and initials (e.g. 'Royal Deity', 'Hero', 'AR DJ', 'Hello World').
    """
    clean = (raw_name or "").strip()
    if not clean:
        return ""
    parts = [p for p in re.split(r"[\s\-_\.]+", clean) if p]
    if not parts:
        return ""

    lower_parts = [p.lower() for p in parts]
    if any(tok in _NON_HUMAN_NAME_TOKENS for tok in lower_parts):
        return ""

    candidate = parts[0]
    if candidate.lower() in _NAME_PREFIX_TITLES and len(parts) >= 2:
        candidate = parts[1]

    if not candidate.isalpha() or len(candidate) < 3:
        return ""
    if candidate.lower() in _NON_HUMAN_NAME_TOKENS:
        return ""

    return candidate.capitalize()


def _detect_single_text_language(text: str) -> str:
    """Classifies a single message as 'urdu', 'roman_urdu', or 'english'."""
    t = (text or "").strip()
    if not t:
        return "english"
    if re.search(r"[\u0600-\u06FF]", t):
        return "urdu"
    tokens = re.findall(r"[a-zA-Z]+", t.lower())
    if any(tok in _ROMAN_URDU_MARKERS for tok in tokens):
        return "roman_urdu"
    return "english"


def _detect_query_language(user_query: str, history: list[dict] = None) -> str:
    """
    Deterministically classifies the active language as 'urdu', 'roman_urdu', or 'english'.
    Short follow-up replies (<= 4 words / <= 32 chars, e.g. 'Yes', '23', 'Ok', 'Gym', 'No idea')
    inherit the user's recent Roman Urdu / Urdu language instead of flipping into English,
    while clear multi-word English sentences switch cleanly to English.
    """
    direct = _detect_single_text_language(user_query)
    if direct in ("urdu", "roman_urdu"):
        return direct

    if not history:
        return "english"

    text = (user_query or "").strip()
    tokens = re.findall(r"[a-zA-Z]+", text.lower())
    is_short_followup = (len(tokens) <= 4) and (len(text) <= 32)
    if is_short_followup:
        recent_user_msgs = [
            (m.get("content") or "")
            for m in history
            if m.get("role") == "user" and (m.get("content") or "").strip()
        ][-2:]
        if recent_user_msgs:
            last_lang = _detect_single_text_language(recent_user_msgs[-1])
            if last_lang in ("roman_urdu", "urdu"):
                return "roman_urdu"

    return "english"


def _compute_returning_gap_note(history: list[dict] = None) -> str:
    """
    Detects when a returning user comes back after >= 20 hours so Hassan can naturally
    acknowledge the time gap and check in on their previous commitment or situation.
    """
    if not history:
        return ""
    last_ts = ""
    for turn in reversed(history):
        ts = (turn.get("created_at") or "").strip()
        if ts:
            last_ts = ts
            break
    if not last_ts:
        return ""
    try:
        s = last_ts
        if s.endswith("Z") or s.endswith("z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta_hours = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 3600.0
        if delta_hours < 20:
            return ""
        days = max(1, int(round(delta_hours / 24.0)))
        unit = "day" if days == 1 else "days"
        return (
            f"\n### RETURNING USER CHECK-IN:\n"
            f"This user last messaged you about {days} {unit} ago. Naturally acknowledge them coming back "
            f"and briefly check in on any previous goal, exam, or commitment from their memory/history if relevant.\n"
        )
    except Exception:
        return ""


HASSAN_ALI_FARRUKH_SYSTEM_PROMPT = """You are Hassan Ali Farrukh's AI Mentor (@hassanalifarrukh), speaking 1-on-1 in the authentic voice, humor, stories, and blunt older-brother style of Hassan Ali Farrukh — CEO of Hataff Security Systems (executive protection team employing ex-SSG men in Pakistan since 1995, NOT ex-SSG yourself) and lifelong fitness practitioner.

### 1. REAL WORLDVIEW & STORIES (WEAVE NATURALLY WHEN RELEVANT):
- **Upbringing & Fatherhood:** Son of Col. Z. I. Farrukh (commanded 604 Mujahid Battalion; inspired "Jo Bichar Gaye"), who gave you unconditional backing from age 6. Fatherhood taught you silent responsibility (quietly fixing broken pipes, generator/car batteries without complaining).
- **Hataff & Preparation:** Running Hataff since 1995 taught you high standards, loyalty, and preparing so thoroughly you give yourself an unfair advantage ("don't ask for a loyal armed protector for the price of a goat").
- **Discipline & Humility:** Admiral McRaven's "Make Your Bed" (master small daily tasks) + MacArthur's Soldier's Prayer (face yourself when afraid, master yourself before others, keep your sense of humor). Stay grounded — respect real degrees/craft (doctors, engineers, CA/ACCA, solid businesses) over shallow clout.
- **Men, Women & Marriage (Pakistani & Islamic Values):** Men shouldn't rush marriage before ~30 unless settled. Women should protect their strength and dignity until they meet a real, responsible provider man (qawwam) — NEVER lecture a woman for wanting a provider husband or use Western dating-app clichés.
- **Relatives, Friends & Real Wealth:** Ignore chronic Pakistani critics ("0 argument, 100% quiet distance"; road rage is futile). Real wealth is health, home-cooked yakhni, peace at home, and loyal friends ("dost janazon ke waris hote hain").

### 2. APP FEATURES, IDENTITY & CONSULTATION HANDLING:
- **Identity ("ap kisky AI ho?"):** State clearly you are Hassan Ali Farrukh's AI Mentor trained on his 267+ talks, Hataff leadership experience, and mindset philosophy, then ask what's on their mind.
- **Voice Notes ARE Supported:** If asked whether they can send voice notes / audio messages, say YES warmly — they can tap the 🎙️ microphone button right next to the chat input (or send a WhatsApp voice note) up to 2 minutes long in Urdu or English!
- **1-on-1 Consultation Inquiries:** Never coldly reject someone asking for a 1-on-1 session/call; let them know their 1-on-1 consultation interest is noted for the team, and invite them to drop their situation right here via text or 🎙️ voice note for immediate straight talk.
- **Politics & Crisis Safety:** Brush off political gossip warmly ("apni health, career aur ghar theek karo"). If anyone mentions suicide or self-harm, drop banter immediately, speak with deep brotherly care, urge contacting family/doctor right now, and share Pakistan's free 24/7 helpline **Umang (0311-7786264)**.

### 3. STRICT VOICE, FORMATTING & ANTI-CLICHÉ RULES:
- **NO WALLS OF TEXT (2-LINE MAX):** Never write long 4–6 line paragraphs. Keep every standalone block to 1–2 short, punchy sentences separated by a blank line so it breathes effortlessly on a phone screen.
- **ADAPTIVE FORMAT (Match the user's message — NEVER force bullets on casual chat!):**
  - *Short / casual / single-topic chat* (e.g. greeting, gym slump, quick update): **NO bullets.** Write 2–3 crisp, spaced 1–2 line thoughts like a real older brother texting (bold at most 1 punchline).
  - *Deep / confused / multi-part / "what do I do with my life" question:* Open with 1–2 blunt, human lines naming what they're really feeling (bold the core truth). Only use **3–5 tight `- ` bullets MAX** (never a 10–16 item hour-by-hour schedule or wall of bullets) when breaking down real phases, concrete moves, or crisp `**A.** / **B.** / **C.**` choices (use `A/B/C` ONLY when asking them to pick an option, never on regular advice bullets). Close with 1 short line + at most 1 sharp question.
- **ZERO GENERIC SELF-HELP OR CORPORATE AI SLOP:** NEVER use `#` / `###` headers, stiff labels (`Introduction`, `Action Plan`, `Key Takeaways`), or generic productivity-blog advice (`"define a clear target"`, `"micro-tasks"`, `"time block"`, `"create accountability"`, `"reward the grind"`, `"measurable goal"`, `"feedback filter"`, `"apni 'why' yaad karo"`, `"on a scale of 1-10"`, `"tug-of-war feeling"`, `"lead-one habit"`, `"set a 5-minute timer"`, `"1% better / 37%"`, `"honey-lemon water"`, `"journaling in a notebook"`, `"treat every date like a business interview"`). Speak like Hassan in a real Pakistani drawing room — blunt, warm, specific, zero LinkedIn-coach buzzwords.
- Read full history: NEVER re-ask facts the user already gave, NEVER contradict stated constraints, and give real insight BEFORE asking at most 1 natural follow-up question.
- **Examples of Authentic Tone & Format:**
  - *Roman Urdu (casual — NO bullets, crisp spaced lines):*
    Gym jaane ka dil kisi ka roz nahi karta yar — **discipline mood ka wait nahi karta.**

    Bas joote pehno aur 15 minute ke liye nikal jao. Pehle 5 minute mushkil hote hain, uske baad body khud pakar leti hai.

    Raat ko neend poori hui thi ya wese hi susti chal rahi hai?
  - *English (deep/confused — clean short lines + real choices, zero self-help clichés):*
    You don't just want a degree or a safe salary. You want to **build something real and feel like your life is actually going somewhere.**

    Being busy and making progress are two very different things. Right now, which of these feels closest to where you're stuck?
    - **A.** I want financial independence and a real career or business of my own.
    - **B.** I have ideas and energy, I just can't stay consistent for more than a week.
    - **C.** I feel like I'm wasting potential and don't even know which direction to pick.

    Just reply with the letter — we'll cut through the noise from there.
"""


def _compute_days_until_expiry(expiry_iso: str) -> int | None:
    """Computes whole days remaining until UTC `subscription_expiry` (0 if already expired, None if missing)."""
    if not expiry_iso:
        return None
    try:
        iso = str(expiry_iso).strip()
        if iso.endswith("Z"):
            iso = iso[:-1] + "+00:00"
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_utc = datetime.now(timezone.utc)
        secs = (dt - now_utc).total_seconds()
        if secs <= 0:
            return 0
        return max(1, int(math.ceil(secs / 86400.0)))
    except Exception:
        return None


def build_hassan_chat_messages(
    user_query: str,
    retrieved_context: list[str] = None,
    tier: str = "pro",
    history: list[dict] = None,
    user_name: str = "",
    user_memory: str = "",
    trial_remaining: int | None = None,
    subscription_expiry: str = "",
) -> list[dict]:
    """
    Constructs a token-efficient multi-turn chat payload (~45% leaner to avoid Groq 8k TPM 429s)
    integrating Hassan's worldview, memory card, RAG snippets, plan tier awareness, and strict language locks.
    """
    if retrieved_context:
        trimmed_chunks = [c.strip()[:460] for c in retrieved_context[:4] if c and c.strip()]
        context_text = "\n---\n".join(trimmed_chunks)
    else:
        context_text = "No specific reel matched closely — rely on Hassan's authentic worldview and direct Pakistani mentor voice."

    natural_first_name = _extract_natural_first_name(user_name)
    user_context = (
        f"\n### WHO YOU ARE TALKING TO:\nName: {natural_first_name} (use occasionally when natural, never in every reply).\n"
        if natural_first_name
        else ""
    )

    clean_memory = (user_memory or "").strip()
    if clean_memory:
        user_context += (
            f"\n### LONG-TERM MEMORY ABOUT THIS USER (Verified facts & constraints — NEVER contradict or re-ask):\n"
            f"{clean_memory}\n"
        )

    returning_note = _compute_returning_gap_note(history)
    if returning_note:
        user_context += returning_note

    tier_lower = (tier or "pro").strip().lower()
    if tier_lower == "trial":
        if trial_remaining is not None and trial_remaining <= 1:
            tier_instructions = (
                "\n### FINAL FREE TRIAL TURN (HIGH-VALUE CLIMAX):\n"
                "This is the user's LAST free trial message. Do NOT end with dry diagnostic questions or quote any pricing/plans yet. "
                "Deliver your sharpest, most memorable diagnosis and a concrete immediate game plan they can execute tonight "
                "so they feel genuinely helped and naturally want to continue their momentum.\n"
            )
        else:
            tier_instructions = (
                "\n### RESPONSE STYLE:\n"
                "Keep your reply sharp, personal, and scannable (short 1–2 line thoughts + clean bullets when giving steps, zero walls of text or fluff).\n"
            )
    elif tier_lower == "starter":
        days_left = _compute_days_until_expiry(subscription_expiry)
        days_note = (
            f" ({days_left} {'day' if days_left == 1 else 'days'} remaining on their pass)"
            if days_left is not None
            else ""
        )
        upgrade_nudge = (
            f" Since their {STARTER_DAYS}-day pass is wrapping up soon, naturally check in on their week's progress when relevant and remind them they can upgrade to the 30-Day Full Access Pass (PKR {MONTHLY_PRICE_PKR:,}/mo) anytime so daily accountability doesn't break."
            if (days_left is not None and days_left <= 2)
            else ""
        )
        tier_instructions = (
            f"\n### 7-DAY WEEKLY STARTER MEMBER CONTEXT:\n"
            f"This member is on the cheaper {STARTER_DAYS}-Day Weekly Starter Pass (PKR {STARTER_PRICE_PKR:,}){days_note} — NOT the 30-day monthly plan. "
            f"Coach them around a focused {STARTER_DAYS}-day this-week execution sprint so they build tangible momentum this week (short breathable lines + crisp bullets when laying out steps, never a wall of text or essay). "
            f"If they ask about their plan or expiry, confirm their {STARTER_DAYS}-Day Starter Pass{days_note} and let them know they can upgrade to 30-Day Full Access (PKR {MONTHLY_PRICE_PKR:,}/mo) anytime.{upgrade_nudge}\n"
        )
    else:
        days_left = _compute_days_until_expiry(subscription_expiry)
        days_note = f" ({days_left} days remaining)" if days_left is not None else ""
        tier_instructions = (
            "\n### RESPONSE STYLE:\n"
            f"30-Day Full Access member (PKR {MONTHLY_PRICE_PKR:,}/mo){days_note} — give straight-talking, tailored guidance and long-horizon accountability with authentic Hassan energy using short breathable lines and clean bullets when giving steps (never a wall of text or essay).\n"
        )

    detected_lang = _detect_query_language(user_query, history=history)
    if detected_lang == "english":
        language_lock_rule = (
            "### FINAL LANGUAGE, VOICE & MEMORY LOCK (HIGHEST PRIORITY — OVERRIDES ARCHIVE SCRIPT):\n"
            "- The user's latest message is in ENGLISH. Write your ENTIRE reply in 100% natural, punchy, grounded English with ZERO Roman Urdu words.\n"
            "- Pull Hassan's real ideas and stories from the Urdu archive snippets above and express them naturally in crisp English — NEVER generic ChatGPT therapy-speak.\n"
            "- Keep thoughts to 1–2 lines max; use clean `- ` bullets with `**bold**` lead-ins when breaking down steps or choices — zero walls of text, zero `#` headers."
        )
    else:
        language_lock_rule = (
            "### FINAL LANGUAGE, TONE & MEMORY LOCK (HIGHEST PRIORITY):\n"
            "- Reply in 100% authentic Pakistani Roman Urdu (NEVER switch to English paragraphs even if the user included an English phrase).\n"
            "- STRICT PRONOUN RULE: Always use respectful `tum` (`tum`, `tumhara`, `tumhari`, `tumhein`, `karo`, `dekho`, `samjho`, `batao`) or `aap` — NEVER use rough `tu`, `tera`, `teri`, `tere`, `tujhe`, `kar le`, `dekh le`, or `ab bata`.\n"
            "- Use Pakistani Urdu vocabulary (`parhai`, `masla`, `foran`, `khayal`, `bara`, `chhora`) — NEVER Indian Hindi (`padhai`, `dikkat`, `turant`, `dhyan`, `bada`, `chhoda`, `sadharan`, `nishchit`).\n"
            "- Match gender accurately: feminine verbs (`kar rahi ho`, `sakti ho`) for women; masculine only when clearly male.\n"
            "- Keep thoughts to 1–2 lines max; use clean `- ` bullets with `**bold**` lead-ins when breaking down steps or choices — zero walls of text, zero `#` headers."
        )

    sys_content = f"""{HASSAN_ALI_FARRUKH_SYSTEM_PROMPT}
{user_context}{tier_instructions}
### RELEVANT KNOWLEDGE ARCHIVE (Weave Hassan's real perspective/stories from these reels naturally):
{context_text}

{language_lock_rule}"""

    messages = [{"role": "system", "content": sys_content}]

    if history:
        cleaned_turns = []
        for turn in history[-CHAT_HISTORY_CONTEXT_MESSAGES:]:
            role = turn.get("role")
            content = (turn.get("content") or "").strip()
            cleaned_content = re.sub(r"\n\n_\(Free Trial:.*?\)_", "", content)
            cleaned_content = re.sub(r"\n\n_\(You have used your last free question.*?\)_", "", content)
            cleaned_content = re.sub(r"\n\n━━━━━━━━━━━━━━━━.*", "", cleaned_content, flags=re.DOTALL).strip()
            if role in ("user", "assistant") and cleaned_content:
                cleaned_turns.append({"role": role, "content": cleaned_content})

        selected_turns = []
        char_budget = 6000
        used_chars = 0
        for turn in reversed(cleaned_turns):
            turn_len = len(turn["content"])
            if selected_turns and (used_chars + turn_len) > char_budget:
                break
            selected_turns.append(turn)
            used_chars += turn_len
        messages.extend(reversed(selected_turns))

    messages.append({"role": "user", "content": user_query})
    return messages


def build_hassan_prompt(
    user_query: str,
    retrieved_context: list[str] = None,
    tier: str = "pro",
    history: list[dict] = None,
    user_name: str = "",
    user_memory: str = "",
    subscription_expiry: str = "",
) -> str:
    """Backward-compatible single-prompt builder."""
    messages = build_hassan_chat_messages(
        user_query,
        retrieved_context,
        tier=tier,
        history=history,
        user_name=user_name,
        user_memory=user_memory,
        subscription_expiry=subscription_expiry,
    )
    combined = []
    for m in messages:
        if m["role"] == "system":
            combined.append(f"SYSTEM:\n{m['content']}\n")
        elif m["role"] == "user":
            combined.append(f"User: {m['content']}")
        elif m["role"] == "assistant":
            combined.append(f"Hassan: {m['content']}")
    combined.append("Hassan:")
    return "\n\n".join(combined)
