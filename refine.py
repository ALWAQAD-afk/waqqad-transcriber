import os
import re
import time
import random
import difflib
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import http_pool


# ============================================================
# إعدادات المدقق
# ============================================================

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_API_KEYS = os.environ.get("GEMINI_API_KEYS", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent"
)

# مزوّد احتياطي متوافق مع واجهة OpenAI (مثل SubQ Savant أو OpenRouter أو DeepSeek)
REFINE_FALLBACK_BASE_URL = os.environ.get(
    "REFINE_FALLBACK_BASE_URL", ""
).strip()
REFINE_FALLBACK_API_KEY = os.environ.get(
    "REFINE_FALLBACK_API_KEY", ""
).strip()
REFINE_FALLBACK_MODEL = os.environ.get(
    "REFINE_FALLBACK_MODEL", ""
).strip()
REFINE_FALLBACK_REASONING_EFFORT = os.environ.get(
    "REFINE_FALLBACK_REASONING_EFFORT", "low"
).strip()

# حجم القطعة آمن للـ API، ويصغر تلقائياً إذا رفض الخادم النص.
REFINE_CHUNK_CHARS = int(os.environ.get("REFINE_CHUNK_CHARS", "8000"))
REFINE_MIN_CHUNK_CHARS = int(os.environ.get("REFINE_MIN_CHUNK_CHARS", "500"))
REFINE_TIMEOUT = int(os.environ.get("REFINE_TIMEOUT", "180"))
REFINE_MAX_RETRIES = int(os.environ.get("REFINE_MAX_RETRIES", "3"))
REFINE_REQUEST_GAP = float(os.environ.get("REFINE_REQUEST_GAP", "1.0"))
REFINE_THINKING_LEVEL = os.environ.get(
    "REFINE_THINKING_LEVEL", "minimal"
).strip() or "minimal"
REFINE_CONCURRENCY = max(
    1, int(os.environ.get("REFINE_CONCURRENCY", "3"))
)

_KEY_LOCK = threading.Lock()
_KEY_OFFSET = 0

_RE_KEY_SPLIT = re.compile(r"[,;\n]+")
_RE_SENTENCE_SPLIT = re.compile(r"(?<=[.!؟…])\s+")
_RE_PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")
_RE_TOO_LONG = re.compile(
    r"(too\s+long|token|length|size|limit|exceed|maximum|max\b|حجم|طويل)",
    re.IGNORECASE,
)
_RE_AUTH_ERR = re.compile(
    r"(api[\s_-]?key|unauthenticated|unauthorized|permission[\s_-]?denied"
    r"|credential|invalid authentication|forbidden)",
    re.IGNORECASE,
)
_RE_MODEL_ERR = re.compile(
    r"(model[^\n]*(not found|does not exist|not supported|unsupported"
    r"|invalid)|unknown model|unsupported model)",
    re.IGNORECASE,
)
_RE_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_RE_FENCE_START = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n?")
_RE_FENCE_END = re.compile(r"\n?```\s*$")
_RE_AR_PREFIX = re.compile(
    r"^(?:إليك\s+)?(?:النص\s+)?(?:المصحح|المحسن|النهائي|الناتج)\s*:\s*",
    re.IGNORECASE,
)
_RE_EN_PREFIX = re.compile(
    r"^(?:Output|Result|Corrected text)\s*:\s*",
    re.IGNORECASE,
)
_RE_MULTI_NL = re.compile(r"\n{3,}")
_RE_NUMBERS = re.compile(r"\d[\d,٬.]*")
_RE_NUM_SEP = re.compile(r"[,٬.]")
_RE_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9+.#_-]*")
_RE_WS = re.compile(r"\s+")
_PERSIAN_SET = frozenset("پچژگکی")


def _parse_key_list(raw):
    if not raw:
        return []
    seen = set()
    keys = []
    for part in _RE_KEY_SPLIT.split(str(raw)):
        key = part.strip()
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def _gemini_keys():
    keys = []
    seen = set()
    for candidate in [GEMINI_API_KEY, *_parse_key_list(GEMINI_API_KEYS)]:
        key = (candidate or "").strip()
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def _fallback_configured():
    return bool(
        (REFINE_FALLBACK_BASE_URL or "").strip()
        and (REFINE_FALLBACK_API_KEY or "").strip()
        and (REFINE_FALLBACK_MODEL or "").strip()
    )


def _ordered_gemini_keys(keys):
    if len(keys) <= 1:
        return list(keys)
    with _KEY_LOCK:
        start = _KEY_OFFSET % len(keys)
    return keys[start:] + keys[:start]


def _advance_gemini_key_offset(count):
    global _KEY_OFFSET
    if count <= 1:
        return
    with _KEY_LOCK:
        _KEY_OFFSET = (_KEY_OFFSET + 1) % count


class GeminiError(RuntimeError):
    """خطأ مؤقت في قطعة واحدة؛ نرجع النص الأصلي لها."""


class GeminiFatalError(RuntimeError):
    """خطأ يمنع التدقيق كله (مفتاح، موديل، حصة)."""


class GeminiInputTooLong(GeminiError):
    pass


class GeminiTruncated(GeminiError):
    pass


class GeminiBlocked(GeminiError):
    pass


class GeminiQuotaError(GeminiFatalError):
    pass


# ============================================================
# تقسيم النص
# ============================================================

def _hard_split(text, max_chars):
    """تقسيم اضطراري عند الكلمات أو في منتصف النص، دون فقدان حرف."""
    parts = []
    remaining = text
    while len(remaining) > max_chars:
        cut = remaining.rfind(" ", 0, max_chars + 1)
        if cut < max_chars // 2:
            cut = max_chars
        parts.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        parts.append(remaining)
    return [p for p in parts if p]


def _split_long_block(block, max_chars):
    """تقسيم فقرة طويلة عند نهايات الجمل ثم الكلمات."""
    sentences = [
        s.strip()
        for s in _RE_SENTENCE_SPLIT.split(block)
        if s.strip()
    ]

    chunks = []
    current = ""
    for sentence in sentences:
        if len(sentence) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_hard_split(sentence, max_chars))
        elif not current:
            current = sentence
        elif len(current) + 1 + len(sentence) <= max_chars:
            current = f"{current} {sentence}"
        else:
            chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)
    return chunks


def split_text_smart(text, max_chars=None):
    """يقسم النص مع احترام الفقرات والجمل دون حذف أي محتوى."""
    if max_chars is None:
        max_chars = max(REFINE_CHUNK_CHARS, REFINE_MIN_CHUNK_CHARS)
    max_chars = max(1, int(max_chars))

    text = (
        (text or "")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip()
    )
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    blocks = [b.strip() for b in _RE_PARAGRAPH_SPLIT.split(text) if b.strip()]

    chunks = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= max_chars:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(block) <= max_chars:
            current = block
        else:
            parts = _split_long_block(block, max_chars)
            if parts:
                chunks.extend(parts[:-1])
                current = parts[-1]

    if current:
        chunks.append(current)
    return chunks


def _split_in_half(text):
    """تقسيم قريب من المنتصف عند جملة أو كلمة."""
    if len(text) < 2:
        return [text]

    middle = len(text) // 2
    window = max(80, len(text) // 5)

    candidates = [
        m.end()
        for m in _RE_SENTENCE_SPLIT.finditer(text)
    ]
    nearby = [p for p in candidates if abs(p - middle) <= window]
    if nearby:
        cut = min(nearby, key=lambda p: abs(p - middle))
    else:
        space_before = text.rfind(" ", 0, middle)
        space_after = text.find(" ", middle)
        options = [p for p in (space_before, space_after) if p > 0]
        cut = (
            min(options, key=lambda p: abs(p - middle))
            if options else middle
        )

    left, right = text[:cut].strip(), text[cut:].strip()
    if not left or not right:
        cut = middle
        left, right = text[:cut].strip(), text[cut:].strip()
    if not left or not right:
        return [text]
    return [left, right]


# ============================================================
# التعليمات
# ============================================================

CONSERVATIVE_PROMPT = """أنت مدقق إملائي عربي محافظ. مهمتك الوحيدة تصحيح الأخطاء الإملائية الواضحة، دون أي إعادة صياغة.

المسموح فقط:
- تصحيح الهمزات (أ إ آ ء)، والألف المقصورة (ى)، والتاء المربوطة (ة).
- تصحيح الأخطاء الإملائية الواضحة.
- إضافة أو تعديل علامات الترقيم عند الضرورة.

الممنوع منعاً باتاً:
- تغيير أي كلمة سليمة أو استبدالها بمرادفها.
- إعادة ترتيب الجمل أو الفقرات أو دمجها أو تفريقها.
- حذف أو إضافة أي جملة أو معلومة.
- إضافة تشكيل أو شرح أو عناوين أو ترقيم قوائم.
- تغيير الأسماء أو الأرقام أو الآيات أو الأحاديث أو الشعر أو الأمثال.
- إضافة أسماء إنجليزية أو اختصارات أو أرقام أو تواريخ غير موجودة حرفياً.
- استبدال كلمة عربية بأخرى، أو ترجمة أي اسم أو مصطلح.

إذا ورد شعر أو بيت أو نص موزون: انقله كما هو، ولا تحوله إلى نثر، ولا تعيد ترتيب الشطرين، وحافظ على فواصل الأسطر.

حافظ على فواصل الأسطر والفقرات كما هي.
أعد النص المصحح فقط، دون أي مقدمة أو خاتمة أو أسوار كود.

النص:
---
{chunk}
---

النص المصحح:"""

FULL_PROMPT = """أنت محرر عربي محترف لنصوص المحاضرات والدروس. حسّن النص الآتي ليصبح سهل القراءة دون تغيير معناه.

المسموح:
- تصحيح الإملاء والهمزات والترقيم.
- ترتيب الفقرات، وإضافة عناوين فرعية أو نقاط عند وجود تعداد واضح.
- تصحيح أخطاء التفريغ الصوتي الواضحة.

الممنوع:
- إضافة أي معلومة غير موجودة أو استنتاجات.
- حذف أي فكرة أو جملة مفيدة.
- تغيير المعنى أو الأسماء أو الأرقام أو المصطلحات.
- الترجمة أو إضافة شرح أو تعليق.
- اختلاق عناوين لا يعكسها النص.
- إضافة أسماء إنجليزية أو اختصارات أو أرقام أو تواريخ أو شرح غير موجود.
- ترجمة الأسماء أو المصطلحات أو كتابة مقابلها الأجنبي.
- إعادة صياغة الشعر أو تحويله إلى نثر أو دمج شطرين.

إذا ورد شعر أو بيت أو نص موزون: اتركه حرفياً في فقرة مستقلة، دون إعادة صياغة أو تقطيع أو إضافة عنوان أو شرح.

حافظ على كل المحتوى والأرقام والأسماء كما هي.
أعد النص النهائي فقط، دون مقدمات أو أسوار كود.

النص:
---
{chunk}
---

النص المحسن:"""

POETRY_PROMPT = """أنت ناسخ أمين لنص يحتوي شعراً أو نصاً موزوناً. مهمتك تصحيح الإملاء والهمزات والترقيم فقط دون أي تغيير في الألفاظ.

الممنوع منعاً باتاً:
- تغيير أي كلمة أو استبدالها.
- إعادة ترتيب الشطرين أو دمجهما أو تفريقهما.
- تحويل الشعر إلى نثر أو إضافة عنوان أو شرح.
- إضافة تشكيل أو أسماء أو أرقام غير موجودة.

حافظ على فواصل الأسطر كما وردت.
أعد النص فقط دون مقدمة أو خاتمة أو أسوار كود.

النص:
---
{chunk}
---

النص المصحح:"""

POETRY_CUES = re.compile(
    r"(قال\s+الشاعر|يقول\s+الشاعر|أنشد|قصيدة|أبيات|بيت\s+شعر"
    r"|شطر|ديوان|مطلع|قافية|بحر\s+الشعر|الشعر\s+العربي)"
)


def _looks_like_poetry(text):
    return bool(POETRY_CUES.search(text or ""))


STRICT_SUFFIX = """

تنبيه إضافي مهم:
- لا تضف أي كلمة من عندك.
- لا تحذف أي كلمة من النص الأصلي.
- أعد النص بنفس ترتيبه وفقراته.
- إذا لم تكن واثقاً من تصحيح كلمة فاتركها كما هي.
"""


def _build_prompt(chunk, mode, strict=False):
    if _looks_like_poetry(chunk):
        template = POETRY_PROMPT
    else:
        template = FULL_PROMPT if mode == "liberal" else CONSERVATIVE_PROMPT

    prompt = template.format(chunk=chunk)
    if strict:
        prompt += STRICT_SUFFIX
    return prompt


# ============================================================
# استدعاء Gemini والمزوّد الاحتياطي المتوافق مع OpenAI
# ============================================================

def _looks_too_long(body):
    return bool(_RE_TOO_LONG.search(body or ""))


def _looks_auth_error(body):
    return bool(_RE_AUTH_ERR.search(body or ""))


def _looks_model_error(body):
    return bool(_RE_MODEL_ERR.search(body or ""))


def _sleep_backoff(attempt, retry_after=None):
    delay = min(30.0, (2 ** attempt) + random.uniform(0.0, 0.75))
    if retry_after:
        try:
            delay = max(delay, min(60.0, float(retry_after)))
        except (TypeError, ValueError):
            pass
    time.sleep(delay)


def _clean_output(text):
    text = (text or "").strip()
    if "<think" in text or "<THINK" in text:
        text = _RE_THINK.sub("", text).strip()
    if text.startswith("```"):
        text = _RE_FENCE_START.sub("", text)
    if text.endswith("```"):
        text = _RE_FENCE_END.sub("", text)
    text = _RE_AR_PREFIX.sub("", text)
    text = _RE_EN_PREFIX.sub("", text)
    if "\n\n\n" in text:
        text = _RE_MULTI_NL.sub("\n\n", text)
    return text.strip()


def _parse_response(response):
    try:
        data = response.json()
    except Exception as exc:
        raise GeminiError("رد غير صالح من خدمة التدقيق") from exc

    feedback = data.get("promptFeedback") or {}
    if feedback.get("blockReason"):
        raise GeminiBlocked(
            f"حجب المزوّد النص: {feedback.get('blockReason')}"
        )

    candidates = data.get("candidates") or []
    if not candidates:
        raise GeminiBlocked("لم يعُد المزوّد بأي نص")

    candidate = candidates[0]
    finish_reason = candidate.get("finishReason")

    if finish_reason == "MAX_TOKENS":
        raise GeminiTruncated("اقتُطع رد المزوّد")
    if finish_reason in {
        "SAFETY",
        "RECITATION",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "SPII",
    }:
        raise GeminiBlocked(f"توقف المزوّد: {finish_reason}")

    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(
        part.get("text", "")
        for part in parts
        if not part.get("thought")
    )
    text = _clean_output(text)
    if not text:
        raise GeminiError("رد فارغ من خدمة التدقيق")

    return text


def _parse_openai_response(response):
    try:
        data = response.json()
    except Exception as exc:
        raise GeminiError("رد غير صالح من المزوّد الاحتياطي للتدقيق") from exc

    choices = data.get("choices") or []
    if not choices:
        raise GeminiBlocked("لم يعُد المزوّد الاحتياطي بأي نص")

    choice = choices[0]
    finish_reason = choice.get("finish_reason")

    if finish_reason == "length":
        raise GeminiTruncated("اقتُطع رد المزوّد الاحتياطي")
    if finish_reason == "content_filter":
        raise GeminiBlocked("حجب المزوّد الاحتياطي النص")

    content = (choice.get("message") or {}).get("content")
    if isinstance(content, list):
        text = "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") != "thinking"
        )
    else:
        text = content or ""

    text = _clean_output(text)
    if not text:
        raise GeminiError("رد فارغ من المزوّد الاحتياطي للتدقيق")

    return text


def _max_tokens_for(chunk):
    estimate = int(len(chunk) * 1.6) + 512
    return max(1024, min(32768, estimate))


def _post_gemini_single_attempt(
    prompt, chunk, mode, api_key, provider_state=None
):
    temperature = 0.1 if mode == "conservative" else 0.3
    thinking_config = not (
        provider_state and provider_state.get("gemini_omit_thinking")
    )
    gen_config = {
        "temperature": temperature,
        "maxOutputTokens": _max_tokens_for(chunk),
    }
    if thinking_config:
        gen_config["thinkingConfig"] = {
            "thinkingLevel": REFINE_THINKING_LEVEL,
        }
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": gen_config,
    }
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }

    while True:
        response = http_pool.post(
            GEMINI_URL,
            requests_mod=requests,
            headers=headers,
            json=payload,
            timeout=REFINE_TIMEOUT,
        )
        status = response.status_code

        if status == 200:
            return _parse_response(response)

        body = response.text[:500]

        if status in (400, 413):
            if _looks_auth_error(body):
                raise GeminiFatalError(
                    "مفتاح خدمة التدقيق غير صالح أو غير مصرح"
                )

            if status == 413 or _looks_too_long(body):
                raise GeminiInputTooLong("رفض المزوّد النص لطوله")

            if thinking_config:
                # بعض الموديلات لا تدعم thinkingConfig؛ نعيد بدونها فوراً ونحفظ القرار.
                payload["generationConfig"].pop("thinkingConfig", None)
                thinking_config = False
                if provider_state is not None:
                    provider_state["gemini_omit_thinking"] = True
                continue

            if _looks_model_error(body):
                raise GeminiFatalError(
                    f"موديل التدقيق غير متاح: {GEMINI_MODEL}"
                )

            raise GeminiError(
                f"خطأ من خدمة التدقيق (HTTP {status}): {body}"
            )

        return response


def _post_gemini_with_keys(prompt, chunk, mode, keys, provider_state=None):
    last_error = None
    attempt = 0

    while attempt <= REFINE_MAX_RETRIES:
        ordered_keys = _ordered_gemini_keys(keys)
        all_quota = True
        all_auth_failed = True
        retry_after = None

        for key_idx, api_key in enumerate(ordered_keys):
            try:
                result = _post_gemini_single_attempt(
                    prompt, chunk, mode, api_key, provider_state=provider_state
                )
            except requests.RequestException as exc:
                last_error = exc
                all_quota = False
                all_auth_failed = False
                if attempt >= REFINE_MAX_RETRIES:
                    raise GeminiError(
                        f"تعذر الاتصال بخدمة التدقيق: {exc}"
                    ) from exc
                break
            except GeminiFatalError as exc:
                if "مفتاح" in str(exc) and key_idx + 1 < len(ordered_keys):
                    _advance_gemini_key_offset(len(keys))
                    last_error = exc
                    all_quota = False
                    continue
                raise

            if isinstance(result, str):
                return result

            response = result
            status = response.status_code
            body = response.text[:500]

            if status in (401, 403):
                last_error = GeminiFatalError(
                    "مفتاح خدمة التدقيق غير صالح أو غير مصرح"
                )
                all_quota = False
                if key_idx + 1 < len(ordered_keys):
                    _advance_gemini_key_offset(len(keys))
                    continue
                raise last_error

            all_auth_failed = False

            if status == 404:
                raise GeminiFatalError(
                    f"موديل التدقيق غير متاح: {GEMINI_MODEL}"
                )

            if status == 429:
                retry_after = response.headers.get("Retry-After")
                last_error = GeminiError("HTTP 429")
                _advance_gemini_key_offset(len(keys))
                if key_idx + 1 < len(ordered_keys):
                    continue
                break

            all_quota = False

            if status in (500, 502, 503, 504):
                if attempt >= REFINE_MAX_RETRIES:
                    raise GeminiError(
                        f"خدمة التدقيق غير متاحة (HTTP {status})"
                    )
                last_error = GeminiError(f"HTTP {status}")
                break

            raise GeminiError(
                f"خطأ من خدمة التدقيق (HTTP {status}): {body}"
            )

        if all_auth_failed and isinstance(last_error, GeminiFatalError):
            raise last_error

        if all_quota:
            if attempt >= REFINE_MAX_RETRIES:
                raise GeminiQuotaError(
                    "تم تجاوز حد استخدام خدمة التدقيق مؤقتاً"
                )
            _sleep_backoff(attempt, retry_after)
            attempt += 1
            continue

        if attempt >= REFINE_MAX_RETRIES:
            raise GeminiError(
                f"فشل التدقيق بعد عدة محاولات: {last_error}"
            )
        _sleep_backoff(attempt)
        attempt += 1

    raise GeminiError(
        f"فشل التدقيق بعد عدة محاولات: {last_error}"
    )


def _post_openai_fallback(prompt, chunk, mode, provider_state=None):
    base_url = REFINE_FALLBACK_BASE_URL.rstrip("/")
    url = f"{base_url}/chat/completions"
    temperature = 0.1 if mode == "conservative" else 0.3
    max_tokens = _max_tokens_for(chunk)
    if REFINE_FALLBACK_REASONING_EFFORT:
        # نماذج الاستدلال مثل SubQ Savant تستهلك reasoning من نفس سقف max_tokens
        max_tokens = max(16384, max_tokens)

    payload = {
        "model": REFINE_FALLBACK_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
    }
    if not (provider_state and provider_state.get("fallback_omit_temperature")):
        payload["temperature"] = temperature
    if REFINE_FALLBACK_REASONING_EFFORT and not (
        provider_state and provider_state.get("fallback_omit_reasoning")
    ):
        payload["reasoning_effort"] = REFINE_FALLBACK_REASONING_EFFORT

    headers = {
        "Authorization": f"Bearer {REFINE_FALLBACK_API_KEY}",
        "Content-Type": "application/json",
    }

    last_error = None
    attempt = 0

    while attempt <= REFINE_MAX_RETRIES:
        try:
            response = http_pool.post(
                url,
                requests_mod=requests,
                headers=headers,
                json=payload,
                timeout=REFINE_TIMEOUT,
            )
        except requests.RequestException as exc:
            last_error = exc
            if attempt >= REFINE_MAX_RETRIES:
                raise GeminiError(
                    f"تعذر الاتصال بالمزوّد الاحتياطي للتدقيق: {exc}"
                ) from exc
            _sleep_backoff(attempt)
            attempt += 1
            continue

        status = response.status_code

        if status == 200:
            return _parse_openai_response(response)

        body = response.text[:500]

        if status in (401, 403):
            raise GeminiFatalError(
                "مفتاح المزوّد الاحتياطي للتدقيق غير صالح أو غير مصرح"
            )

        if status == 404:
            raise GeminiFatalError(
                f"موديل التدقيق الاحتياطي غير متاح: {REFINE_FALLBACK_MODEL}"
            )

        if status in (400, 413):
            if _looks_auth_error(body):
                raise GeminiFatalError(
                    "مفتاح المزوّد الاحتياطي للتدقيق غير صالح أو غير مصرح"
                )

            if status == 413 or _looks_too_long(body):
                raise GeminiInputTooLong("رفض المزوّد الاحتياطي النص لطوله")

            lower_body = body.lower()
            if "temperature" in payload and "temperature" in lower_body:
                payload.pop("temperature", None)
                if provider_state is not None:
                    provider_state["fallback_omit_temperature"] = True
                continue

            if "reasoning_effort" in payload and (
                "reasoning" in lower_body or "temperature" not in payload
            ):
                payload.pop("reasoning_effort", None)
                if provider_state is not None:
                    provider_state["fallback_omit_reasoning"] = True
                continue

            if "temperature" in payload:
                payload.pop("temperature", None)
                if provider_state is not None:
                    provider_state["fallback_omit_temperature"] = True
                continue

            if _looks_model_error(body):
                raise GeminiFatalError(
                    f"موديل التدقيق الاحتياطي غير متاح: {REFINE_FALLBACK_MODEL}"
                )

            raise GeminiError(
                f"خطأ من المزوّد الاحتياطي (HTTP {status}): {body}"
            )

        if status == 429:
            if attempt >= REFINE_MAX_RETRIES:
                raise GeminiQuotaError(
                    "تم تجاوز حد استخدام خدمة التدقيق الاحتياطية مؤقتاً"
                )
            _sleep_backoff(
                attempt,
                response.headers.get("Retry-After"),
            )
            last_error = GeminiError("HTTP 429")
            attempt += 1
            continue

        if status in (500, 502, 503, 504):
            if attempt >= REFINE_MAX_RETRIES:
                raise GeminiError(
                    f"المزوّد الاحتياطي للتدقيق غير متاح (HTTP {status})"
                )
            _sleep_backoff(attempt)
            last_error = GeminiError(f"HTTP {status}")
            attempt += 1
            continue

        raise GeminiError(
            f"خطأ من المزوّد الاحتياطي (HTTP {status}): {body}"
        )

    raise GeminiError(
        f"فشل التدقيق الاحتياطي بعد عدة محاولات: {last_error}"
    )


def _post_gemini(prompt, chunk, mode, provider_state=None):
    keys = _gemini_keys()
    use_fallback = bool(provider_state and provider_state.get("use_fallback"))

    if use_fallback and _fallback_configured():
        return _post_openai_fallback(
            prompt, chunk, mode, provider_state=provider_state
        )

    if not keys:
        if _fallback_configured():
            return _post_openai_fallback(
                prompt, chunk, mode, provider_state=provider_state
            )
        raise GeminiFatalError("GEMINI_API_KEY غير موجود")

    try:
        return _post_gemini_with_keys(prompt, chunk, mode, keys, provider_state=provider_state)
    except GeminiQuotaError:
        if not _fallback_configured():
            raise
        if provider_state is not None:
            provider_state["use_fallback"] = True
        print(
            f"[REFINE] Gemini quota hit; falling back to {REFINE_FALLBACK_MODEL}",
            flush=True,
        )
        return _post_openai_fallback(
            prompt, chunk, mode, provider_state=provider_state
        )


_DIGITS = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹",
    "01234567890123456789",
)
_PERSIAN_LETTERS = "پچژگکی"


def _content_signature(text):
    value = text or ""
    normalized = value.translate(_DIGITS)
    numbers = [
        _RE_NUM_SEP.sub("", token)
        for token in _RE_NUMBERS.findall(normalized)
    ]
    return (
        Counter(numbers),
        Counter(word.lower() for word in _RE_LATIN.findall(value)),
        Counter(ch for ch in value if ch in _PERSIAN_SET),
    )


def _preserves_content(src, output):
    src_numbers, src_latin, src_persian = _content_signature(src)
    out_numbers, out_latin, out_persian = _content_signature(output)

    if src_numbers != out_numbers:
        return False
    if src_latin != out_latin:
        return False
    if out_persian - src_persian:
        return False
    return True


def _fast_similarity_ok(left, right, threshold=0.70):
    """فحص تشابه خطّي O(N) للنصوص الطويلة (~1.8ms لكل 8000 حرف بدل 8.8s)."""
    max_len = max(len(left), len(right))
    if max_len <= 600:
        sm = difflib.SequenceMatcher(None, left, right, autojunk=False)
        if sm.real_quick_ratio() < threshold or sm.quick_ratio() < threshold:
            return False
        return sm.ratio() >= threshold

    # معامل دايس على الثلاثيات الحرفية (Character Trigram Dice) بوقت O(N):
    # يحافظ على الدقة مع تصحيحات الهمزات والترقيم، ويكشف الحذف أو الهلوسة فوراً.
    c1 = Counter(left[i:i + 3] for i in range(len(left) - 2))
    c2 = Counter(right[i:i + 3] for i in range(len(right) - 2))
    overlap = sum((c1 & c2).values())
    total = (len(left) - 2) + (len(right) - 2)
    return (2.0 * overlap / max(1, total)) >= threshold


def _is_valid(src, output, mode):
    if not output or not output.strip():
        return False

    ratio = len(output) / max(1, len(src))
    conservative = mode == "conservative" or _looks_like_poetry(src)

    if conservative:
        if not 0.6 <= ratio <= 1.5:
            return False
    else:
        if not 0.5 <= ratio <= 2.5:
            return False

    if src == output:
        return True

    if not _preserves_content(src, output):
        return False

    if conservative:
        left = _RE_WS.sub(" ", src).strip()
        right = _RE_WS.sub(" ", output).strip()
        if left == right:
            return True
        return _fast_similarity_ok(left, right, 0.70)

    return True


def _refine_block(chunk, mode, strict=False, provider_state=None):
    """يدقق قطعة، ويقسّمها تلقائياً إذا رفضها المزوّد أو اقتطعها."""
    try:
        return _post_gemini(
            _build_prompt(chunk, mode, strict),
            chunk,
            mode,
            provider_state=provider_state,
        )
    except (GeminiInputTooLong, GeminiTruncated) as exc:
        if len(chunk) <= REFINE_MIN_CHUNK_CHARS:
            raise GeminiError(str(exc)) from exc

        pieces = _split_in_half(chunk)
        if len(pieces) < 2:
            raise GeminiError("تعذر تقسيم الجزء الطويل") from exc

        texts = [
            _refine_block(piece, mode, strict, provider_state=provider_state)
            for piece in pieces
        ]
        return "\n\n".join(texts)


# ============================================================
# الواجهة العامة
# ============================================================

_PERSIAN_REPAIRS = {
    "ی": "ي",
    "ک": "ك",
    "پ": "ب",
    "چ": "ج",
    "ژ": "ز",
    "گ": "ك",
}


def _repair_common_chars(src, output):
    for bad, good in _PERSIAN_REPAIRS.items():
        if bad not in src:
            output = output.replace(bad, good)
    return output


def _refine_chunk(chunk, mode, provider_state=None):
    result = _repair_common_chars(
        chunk,
        _refine_block(chunk, mode, provider_state=provider_state),
    )

    if not _is_valid(chunk, result, mode):
        result = _repair_common_chars(
            chunk,
            _refine_block(
                chunk, mode, strict=True, provider_state=provider_state
            ),
        )

    if not _is_valid(chunk, result, mode):
        raise GeminiError("لم يجتز الناتج فحص الجودة")

    return result


def _refine_chunk_safe(index, chunk, mode, provider_state=None):
    try:
        return index, _refine_chunk(chunk, mode, provider_state=provider_state), None
    except GeminiFatalError:
        raise
    except Exception as exc:
        return index, chunk, exc


def refine_document(raw_text, mode="conservative", provider_state=None):
    """
    يدقق النص كاملاً ويعيد:
    {
      "text": النص المدقق,
      "chunks": عدد القطع,
      "fallbacks": عدد القطع التي أُعيدت كما هي,
      "issues": قائمة أسباب مختصرة,
    }
    """
    if not _gemini_keys() and not _fallback_configured():
        raise GeminiFatalError("GEMINI_API_KEY غير موجود")

    raw_text = (raw_text or "").strip()
    if not raw_text:
        return {
            "text": "",
            "chunks": 0,
            "fallbacks": 0,
            "issues": [],
        }

    chunks = split_text_smart(raw_text)
    results = [None] * len(chunks)
    workers = min(REFINE_CONCURRENCY, len(chunks))
    if provider_state is None:
        provider_state = {"use_fallback": False}

    if workers <= 1:
        for index, chunk in enumerate(chunks, start=1):
            results[index - 1] = _refine_chunk_safe(
                index, chunk, mode, provider_state=provider_state
            )

            print(
                f"[REFINE {mode}] {index}/{len(chunks)} "
                f"({len(chunk)} chars)",
                flush=True,
            )

            if index < len(chunks) and REFINE_REQUEST_GAP > 0:
                time.sleep(REFINE_REQUEST_GAP)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    _refine_chunk_safe,
                    index,
                    chunk,
                    mode,
                    provider_state,
                ): index
                for index, chunk in enumerate(chunks, start=1)
            }

            try:
                for future in as_completed(futures):
                    index, text, error = future.result()
                    results[index - 1] = (index, text, error)
                    print(
                        f"[REFINE {mode}] {index}/{len(chunks)} done",
                        flush=True,
                    )
            except GeminiFatalError:
                for future in futures:
                    future.cancel()
                raise

    refined_parts = []
    issues = []
    fallbacks = 0

    for index, text, error in results:
        if error is not None:
            fallbacks += 1
            issues.append(f"الجزء {index}/{len(chunks)}: {error}")
            print(
                f"[REFINE {mode}] {index}/{len(chunks)} fallback: {error}",
                flush=True,
            )
            text = chunks[index - 1]
        refined_parts.append(text)

    return {
        "text": "\n\n".join(refined_parts),
        "chunks": len(chunks),
        "fallbacks": fallbacks,
        "issues": issues,
    }


def refine_in_batches(raw_text, mode="conservative"):
    return refine_document(raw_text, mode)["text"]


def refine_conservative(text):
    return refine_document(text, mode="conservative")["text"]


def refine_liberal(text):
    return refine_document(text, mode="liberal")["text"]


def refine_arabic_text(text):
    return refine_conservative(text)
