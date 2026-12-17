"""
Groq LLM access for answer generation. Kept as a thin wrapper so the
model name or provider can change later without touching node code.

CHANGE (LLM-quality rewrite): removed generate_answer() and
generate_final_reply() — both were fully superseded by the logic now
living in final_reply_node.py and were never called from anywhere else
(grepped the codebase to confirm before deleting). Keeping dead code
like this around is exactly the kind of "dump" that makes the LLM layer
harder to reason about, so it's gone rather than commented out.
"""

from __future__ import annotations

import asyncio
import os
import re
import base64
import time
from groq import AsyncGroq, BadRequestError
import openai
from tenacity import retry, stop_after_attempt, wait_exponential
from tenacity import retry_if_exception as _retry_if_exception

_ALT_GROQ = {"openai/gpt-oss-20b": "openai/gpt-oss-120b", "openai/gpt-oss-120b": "openai/gpt-oss-20b"}   # each model has its own per-minute allowance


def _is_rate_limit(exc) -> bool:
    text = str(exc).lower()
    return type(exc).__name__ == "RateLimitError" or "rate_limit" in text or "rate limit" in text or "429" in text


def _retry_hint(exc, default: float = 5.0) -> float:
    m = re.search(r"try again in ([0-9.]+)\s*(ms|s)", str(exc))
    return min((float(m.group(1)) / (1000 if m.group(2) == "ms" else 1) + 0.5) if m else default, 15.0)


def _groq_should_retry(exc) -> bool:
    return not isinstance(exc, BadRequestError) and not _is_rate_limit(exc)   # rate limits are handled by switching model, not by retrying the same one


def _groq_wait(retry_state):
    """Wait as long as the provider says ("try again in 9.96s"), at most 15 s; otherwise back off 2/4/8 s."""
    import re as _re
    exc = retry_state.outcome.exception() if getattr(retry_state, "outcome", None) else None
    m = _re.search(r"try again in ([0-9.]+)\s*(ms|s)", str(exc or ""))
    if m:
        return min(float(m.group(1)) / (1000 if m.group(2) == "ms" else 1) + 0.5, 15.0)
    return min(2 * (2 ** (retry_state.attempt_number - 1)), 10)

from app.config import settings
from app.logger import logger
from app.security.sanitize import sanitize_llm_derived


async def _tracked_chat_completion(provider: str, client, model_name: str, /, **kwargs):
    """Record provider metadata non-blockingly without letting telemetry affect reply latency."""
    from app.services.telemetry import enqueue_llm_usage

    started = time.perf_counter()
    response = None
    error = None
    try:
        response = await client.chat.completions.create(**kwargs)
        return response
    except Exception as exc:
        error = exc
        raise
    finally:
        try:
            enqueue_llm_usage(
                provider=provider,
                model=model_name,
                usage=getattr(response, "usage", None),
                started_at=started,
                error=error,
            )
        except Exception as exc:  # telemetry is best-effort
            logger.warning("LLM usage telemetry failed (%s)", type(exc).__name__)

# Explicit timeouts: a hung provider must fail fast so the fallback chain can run,
# instead of leaving the customer waiting for the SDK default.
LLM_TIMEOUT_SECONDS = float(os.environ.get("LLM_TIMEOUT_SECONDS") or settings.llm_timeout_seconds)

_client = AsyncGroq(api_key=settings.groq_api_key, max_retries=0, timeout=LLM_TIMEOUT_SECONDS)
_openrouter_client = openai.AsyncOpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=settings.openrouter_api_key,
    max_retries=0,
    timeout=LLM_TIMEOUT_SECONDS,
    default_headers={
        "HTTP-Referer": settings.public_base_url or "https://wrennon.local",
        "X-Title": "Wrennon Helpdesk",
    }
) if settings.openrouter_api_key else None
OPENROUTER_MODEL = getattr(settings, "openrouter_model", None) or "nvidia/nemotron-3.5-super-vl:free"
_openrouter_allowed = bool(_openrouter_client) and settings.openrouter_fallback_allowed
DISABLE_GPT_OSS_20B = True


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


# mask_pii lives in app.security.pii; re-exported here because the graph
# nodes and existing tests import it from this module.
from app.security.pii import mask_pii  # noqa: E402,F401


_REASONING_MODEL_MARKERS = ("gpt-oss", "nemotron", "deepseek-r1", "qwq", "qwen3", "/o1", "/o3", ":thinking")


def _is_reasoning_model(model: str | None) -> bool:
    low = (model or "").strip().lower()
    return any(marker in low for marker in _REASONING_MODEL_MARKERS)


def _effective_max_tokens(model: str | None, requested_tokens: int, *, is_json: bool = False) -> int:
    """Guarantee sufficient completion budget when models spend tokens on internal thinking."""
    req = max(1, int(requested_tokens or 400))
    if not _is_reasoning_model(model):
        return req
    floor = settings.llm_reasoning_json_min_tokens if is_json else settings.llm_reasoning_min_tokens
    return max(req, int(floor))


def _openrouter_should_retry(exc: BaseException) -> bool:
    """Only retry transient transport/5xx errors; switch providers immediately on empty/bad JSON or 429."""
    return not isinstance(exc, (openai.RateLimitError, ValueError))


@retry(
    stop=stop_after_attempt(3),
    wait=_groq_wait,
    reraise=True,
    retry=_retry_if_exception(_groq_should_retry)
)
async def _safe_groq_call(messages: list, temperature: float = 0.2, max_tokens: int = 600, model_override: str = None) -> str:
    """Wrapper around Groq API calls with retry logic."""
    import time
    start_time = time.time()
    target_model = model_override or MODEL
    effective_max_tokens = _effective_max_tokens(target_model, max_tokens, is_json=False)
    response = await _tracked_chat_completion(
        "groq", _client, target_model,
        model=target_model,
        messages=messages,
        temperature=temperature,
        max_tokens=effective_max_tokens,
    )
    logger.info(f"[TIMING] Groq Chat Completion took {time.time() - start_time:.3f}s")
    result = response.choices[0].message.content
    if result and result.strip():
        return result.strip()
    raise ValueError("Groq returned empty response")


@retry(
    stop=stop_after_attempt(3),
    wait=_groq_wait,
    reraise=True,
    retry=_retry_if_exception(_groq_should_retry)
)
async def _safe_groq_json_call(messages: list, temperature: float = 0.2, max_tokens: int = 1200, model_override: str = None) -> str:
    """Wrapper around Groq API calls specifically for JSON output."""
    import time
    start_time = time.time()
    try:
        target_model = model_override or MODEL
        effective_max_tokens = _effective_max_tokens(target_model, max_tokens, is_json=True)
        response = await _tracked_chat_completion(
            "groq", _client, target_model,
            model=target_model,
            messages=messages,
            temperature=temperature,
            max_tokens=effective_max_tokens,
            response_format={"type": "json_object"}
        )
        logger.info(f"[TIMING] Groq JSON Completion took {time.time() - start_time:.3f}s")
        result = response.choices[0].message.content
        if result and result.strip():
            return result.strip()
        raise ValueError("Groq returned empty JSON response")
    except Exception as e:
        import json
        if hasattr(e, "body") and isinstance(e.body, dict):
            err_dict = e.body
        else:
            err_dict = {}
            # Fallback parsing if stringified
            err_str = str(e)
            if "tool_use_failed" in err_str:
                dict_str = err_str[err_str.find("{"):]
                try:
                    import ast
                    err_dict = ast.literal_eval(dict_str)
                except Exception:
                    try:
                        err_dict = json.loads(dict_str)
                    except Exception as json_err:
                        logger.debug(f"Fallback parsing also failed: {json_err}")
        
        err_info = err_dict.get("error", {})
        if err_info.get("code") == "tool_use_failed":
            fg = err_info.get("failed_generation")
            if fg:
                try:
                    tc = json.loads(fg)
                    args = tc.get("arguments")
                    if isinstance(args, str):
                        return args
                    elif isinstance(args, dict):
                        return json.dumps(args)
                except Exception as parse_err:
                    logger.debug(f"Failed to extract tool arguments from failed_generation: {parse_err}")
        raise e



@retry(
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=1, min=1, max=4),
    reraise=True,
    retry=_retry_if_exception(_openrouter_should_retry),
)
async def _safe_openrouter_call(messages: list, temperature: float = 0.2, max_tokens: int = 600, model_override: str = None) -> str:
    if not _openrouter_client:
        return ""
    import time
    start_time = time.time()
    target_model = OPENROUTER_MODEL
    if model_override and not model_override.startswith("openai/gpt-oss"):
        target_model = model_override

    effective_max_tokens = _effective_max_tokens(target_model, max_tokens, is_json=False)
    response = await _tracked_chat_completion(
        "openrouter", _openrouter_client, target_model,
        model=target_model,
        messages=messages,
        temperature=temperature,
        max_tokens=effective_max_tokens,
    )
    logger.info(f"[TIMING] OpenRouter Chat Completion ({target_model}) took {time.time() - start_time:.3f}s")
    result = response.choices[0].message.content
    if result and result.strip():
        # Strip <think> blocks if present
        import re
        result = re.sub(r'<think>.*?(?:</think>|$)', '', result, flags=re.DOTALL).strip()
        if result:
            return result
    raise ValueError("OpenRouter returned empty response")


@retry(
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=1, min=1, max=4),
    reraise=True,
    retry=_retry_if_exception(_openrouter_should_retry),
)
async def _safe_openrouter_json_call(messages: list, temperature: float = 0.2, max_tokens: int = 1200, model_override: str = None) -> str:
    if not _openrouter_client:
        return ""
    import time
    start_time = time.time()
    target_model = OPENROUTER_MODEL
    if model_override and not model_override.startswith("openai/gpt-oss"):
        target_model = model_override

    effective_max_tokens = _effective_max_tokens(target_model, max_tokens, is_json=True)
    response = await _tracked_chat_completion(
        "openrouter", _openrouter_client, target_model,
        model=target_model,
        messages=messages,
        temperature=temperature,
        max_tokens=effective_max_tokens,
        response_format={"type": "json_object"}
    )
    logger.info(f"[TIMING] OpenRouter JSON Completion ({target_model}) took {time.time() - start_time:.3f}s")
    result = response.choices[0].message.content
    if result and result.strip():
        result = result.strip()
        
        # Strip <think> blocks if present
        import re
        result = re.sub(r'<think>.*?(?:</think>|$)', '', result, flags=re.DOTALL).strip()
        
        # Extract json object using brackets
        start_idx = result.find('{')
        end_idx = result.rfind('}')
        if start_idx != -1 and end_idx != -1 and end_idx >= start_idx:
            result = result[start_idx:end_idx+1]
            
        return result.strip()
    raise ValueError("OpenRouter returned empty JSON response")


def _is_openrouter_active() -> bool:
    return bool(_openrouter_client) and bool(_openrouter_allowed) and settings.openrouter_fallback_allowed


async def _safe_llm_call_impl(
    messages: list,
    temperature: float = 0.2,
    max_tokens: int = 400,
    is_json: bool = False,
    model_override: str = None,
    prefer_openrouter: bool = False,
    stage_timeout: float | None = None,
) -> str:
    """Calls Groq -> OpenRouter (or OpenRouter first when requested) guarded by circuit breakers."""
    from app.services.circuit_breaker import groq_breaker, openrouter_breaker

    async def _call_openrouter() -> str:
        if not _is_openrouter_active() or not openrouter_breaker.allow_request():
            raise RuntimeError("OpenRouter unavailable or circuit open")
        try:
            res = (
                await _safe_openrouter_json_call(messages, temperature, max_tokens, model_override)
                if is_json
                else await _safe_openrouter_call(messages, temperature, max_tokens, model_override)
            )
            openrouter_breaker.record_success()
            return res
        except Exception:
            openrouter_breaker.record_failure()
            raise

    async def _call_groq() -> str:
        if not groq_breaker.allow_request():
            raise RuntimeError("Groq circuit breaker open")
        groq_model = MODEL if (DISABLE_GPT_OSS_20B and (not model_override or model_override == "openai/gpt-oss-20b")) else (model_override or MODEL)
        try:
            res = await _groq_with_failover(messages, temperature, max_tokens, is_json, groq_model)
            groq_breaker.record_success()
            return res
        except Exception:
            groq_breaker.record_failure()
            raise

    openrouter_ready = _is_openrouter_active() and openrouter_breaker.allow_request()
    groq_ready = groq_breaker.allow_request()

    def _primary_budget() -> float | None:
        if stage_timeout is None:
            return None
        return max(0.05, stage_timeout * 0.6)

    if prefer_openrouter and openrouter_ready:
        try:
            if groq_ready and stage_timeout is not None:
                return await asyncio.wait_for(_call_openrouter(), timeout=_primary_budget())
            return await _call_openrouter()
        except Exception as or_e:
            logger.warning("OpenRouter (%s) failed (%s); falling back to Groq.", OPENROUTER_MODEL, type(or_e).__name__)
            try:
                return await _call_groq()
            except Exception as ge:
                logger.error("Groq fallback failed: %s", type(ge).__name__)
                return ""

    # Default flow: Groq primary, OpenRouter fallback
    try:
        if openrouter_ready and stage_timeout is not None:
            return await asyncio.wait_for(_call_groq(), timeout=_primary_budget())
        return await _call_groq()
    except Exception as e:
        logger.warning("Groq API failed (%s); trying OpenRouter fallback.", type(e).__name__)

    if not _is_openrouter_active():
        logger.error("No approved LLM fallback is configured.")
        return ""
    try:
        return await _call_openrouter()
    except Exception as or_e:
        logger.error("OpenRouter fallback failed: %s", type(or_e).__name__)

    return ""


async def _safe_llm_call(
    messages: list,
    temperature: float = 0.2,
    max_tokens: int = 400,
    is_json: bool = False,
    model_override: str = None,
    prefer_openrouter: bool = False,
    purpose: str = "assistant",
) -> str:
    """Attach a bounded purpose label and hard stage timeout so no hung provider blocks a turn."""
    from app.services.telemetry import llm_purpose_context

    token = llm_purpose_context.set((purpose or "assistant")[:48])
    stage_timeout = max(0.05, float(settings.llm_stage_timeout_seconds or 22.0))
    try:
        return await asyncio.wait_for(
            _safe_llm_call_impl(
                messages=messages, temperature=temperature, max_tokens=max_tokens,
                is_json=is_json, model_override=model_override, prefer_openrouter=prefer_openrouter,
                stage_timeout=stage_timeout,
            ),
            timeout=stage_timeout,
        )
    except asyncio.TimeoutError:
        logger.warning("LLM stage timed out after %.1fs (purpose=%s)", stage_timeout, purpose)
        return ""
    finally:
        llm_purpose_context.reset(token)


from app.services.uploads import resolve_own_upload  # noqa: E402


async def transcribe_audio_if_present(text: str, session_id: str | None = None) -> str:
    """Checks for [Audio](url) or [Video](url), transcribes it, and appends to text."""
    matches = re.findall(r'\[(?:Audio|Video)\]\((https?://[^\)]+)\)', text)
    if not matches:
        return text

    url = matches[0]
    try:
        # Prevent SSRF / cross-session reads: only files in THIS conversation's
        # own upload directory are ever opened.
        file_path = resolve_own_upload(url, session_id) if session_id else None
        if file_path is None:
            return text + "\n\n(Transcript: [Cannot process external audio])"
        filename = os.path.basename(file_path)

        if not os.path.exists(file_path):
            return text + "\n\n(Transcript: [Audio file not found])"

        content = await asyncio.to_thread(_read_bytes, file_path)

        if "." not in filename:
            filename += ".mp3"
        transcription = await _client.audio.transcriptions.create(
            file=(filename, content),
            model="whisper-large-v3-turbo"
        )
        return text + f"\n\n(Transcript: {sanitize_llm_derived(transcription.text)})"
    except Exception as e:
        logger.error(f"Failed to transcribe audio: {e}")
        return text + "\n\n(Transcript: [Failed to process audio])"


async def auto_translate_if_needed(text: str) -> str:
    """Detects if text is non-English. If so, appends an English translation tag."""
    if len(text.strip()) < 3:
        return text
        
    llm_messages = [
        {"role": "system", "content": "Detect the language of the following text. If it is already in English, reply with exactly 'ENGLISH'. If it is NOT in English, reply with its English translation ONLY, wrapped in [Translated: ...]. Do not add any other text."},
        {"role": "user", "content": f"Text: {text}"}
    ]
    
    try:
        result = await _safe_llm_call(llm_messages, temperature=0.0, max_tokens=600, purpose="translation")
        if result and "ENGLISH" not in result.strip().upper():
            return f"{text}\n\n*{result.strip()}*"
        return text
    except Exception as e:
        logger.error(f"Translation failed: {e}")
        return text


def parse_image_urls(text: str) -> list[str]:
    """Finds all ![Image](url) and returns the URLs"""
    return re.findall(r'!\[.*?\]\((https?://[^\)]+)\)', text)


async def _url_to_base64(url: str, session_id: str | None = None) -> str:
    """Reads an image from local uploads directory and converts to base64."""
    try:
        file_path = resolve_own_upload(url, session_id) if session_id else None
        if file_path is None or not os.path.exists(file_path):
            return None
        filename = os.path.basename(file_path)

        content = await asyncio.to_thread(_read_bytes, file_path)

        b64 = base64.b64encode(content).decode("utf-8")

        # Simple mime type guessing based on extension
        ext = os.path.splitext(filename)[1].lower()
        mime_type = "image/jpeg"
        if ext == ".png":
            mime_type = "image/png"
        elif ext == ".gif":
            mime_type = "image/gif"
        elif ext == ".webp":
            mime_type = "image/webp"

        return f"data:{mime_type};base64,{b64}"
    except Exception as e:
        logger.error(f"Failed to fetch image: {e}")
    return None


async def describe_image_if_present(text: str, session_id: str | None = None) -> str:
    """Checks for ![Image](url), describes it using the vision model, and appends to text."""
    image_urls = parse_image_urls(text)
    if not image_urls:
        return text

    descriptions = []
    for url in image_urls:
        b64 = await _url_to_base64(url, session_id)
        if b64:
            content_list = [
                {"type": "text", "text": "Describe this image in detail. Be very specific about any products, brands, or text visible. Keep it concise."},
                {"type": "image_url", "image_url": {"url": b64}}
            ]
            try:
                desc = await _safe_llm_call(
                    [{"role": "user", "content": content_list}], 
                    temperature=0.2, 
                    max_tokens=1024, 
                    model_override=VISION_MODEL,
                    purpose="vision_description",
                )
                if desc:
                    # Strip <think> blocks even if unclosed
                    desc = re.sub(r'<think>.*?(?:</think>|$)', '', desc, flags=re.DOTALL).strip()
                    # The description is model output about attacker-controlled
                    # pixels: it can contain a forged closing marker.
                    desc = sanitize_llm_derived(desc)
                    if desc:
                        descriptions.append(desc)
            except Exception as e:
                logger.error(f"Failed to describe image: {e}")
                descriptions.append(f"System Note: The customer uploaded an image, but the visual analysis system timed out or failed. You cannot see this image. You MUST escalate to a human to look at it.")
                
    if descriptions:
        desc_text = "\n\n".join([f"\n\n[INTERNAL_IMAGE_DESC]\n{d}\n[/INTERNAL_IMAGE_DESC]\n\n" for d in descriptions])
        return text + desc_text
    return text


MODEL = settings.llm_primary_model
LIGHT_MODEL = settings.llm_primary_model
VISION_MODEL = settings.llm_vision_model
SAFETY_MODEL = settings.llm_safety_model
# Groq deprecated meta-llama/llama-4-scout-17b-16e-instruct on June 17,
# 2026 (free/developer tier) and recommends this model as the direct
# replacement. If Groq changes their lineup again, check
# https://console.groq.com/docs/deprecations before picking a new one.


async def generate_conversation_summary(
    messages: list,
    escalation_reason: str | None = None,
    include_suggestion: bool = True
) -> str:
    """Generate a short summary of the conversation for the human agent.

    escalation_reason (new): the manager node's own reasoning for why
    this needed a human, if available. Folding it in gives the agent a
    sharper, more actionable note instead of just a transcript recap.
    include_suggestion: whether to include a Suggestion heading based on agent preference.
    """
    logger.info("Generating conversation summary for handoff (include_suggestion=%s)", include_suggestion)

    transcript_lines = []
    for msg in messages:
        sender = "Customer" if msg.type == "human" else "Bot"
        content = mask_pii(msg.content)
        transcript_lines.append(f"{sender}: {content}")

    transcript_text = "\n".join(transcript_lines)

    suggestion_instruction = (
        "You MUST include a '**Suggestion**' heading that provides a clear, very brief action plan for the human agent to take.\n\n"
        if include_suggestion
        else "Do NOT include any '**Suggestion**' or action plan heading.\n\n"
    )

    system_prompt = (
        "You are an expert support supervisor summarizing a chat transcript for a human agent handoff.\n"
        "Read the transcript below and generate a structured summary. Do NOT reply to the customer. "
        "Do NOT act as the customer support bot.\n\n"
        "Keep the summary extremely concise and short. Use a maximum of 3 short bullet points. Do not include fluff. Ensure the agent can understand the problem at a glance.\n"
        "Format your response as a list of key-value pairs (e.g., • **Issue**: ...). "
        "Do NOT include the word 'Summary' at the top. Only use headings that are contextually relevant (e.g., Issue, Status). "
        f"{suggestion_instruction}"
    )

    if escalation_reason:
        system_prompt += (
            f"The automated agent escalated this conversation for the following reason: "
            f"{escalation_reason}\nMake sure this reason is clearly reflected in the summary "
            "(e.g. under an 'Escalation Reason' heading).\n\n"
        )

    llm_messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Transcript:\n{transcript_text}"}
    ]

    result = await _safe_llm_call(messages=llm_messages, temperature=0.1, max_tokens=1024, model_override=LIGHT_MODEL, purpose="handoff_summary")
    return result or "Customer requested to speak with a human agent."


async def update_conversation_summary(messages: list, current_summary: str | None) -> str:
    """Condenses the older conversation into a structured summary to prevent token overflow."""
    prompt = (
        "Summarize the provided customer service conversation into a structured Context Card. "
        "Your output MUST follow this exact format:\n\n"
        "Topic: [The main issue being discussed]\n"
        "Key Details: [Bullet points of important facts like dates, emails, order statuses]\n"
        "Customer Sentiment: [Positive/Neutral/Frustrated]\n\n"
        "If a previous summary exists, incorporate the new messages into the summary."
    )

    llm_messages = [{"role": "system", "content": prompt}]

    if current_summary:
        llm_messages.append({"role": "system", "content": f"Existing Summary:\n{current_summary}"})

    for msg in messages:
        role = "user" if msg.type == "human" else "assistant"
        llm_messages.append({"role": role, "content": mask_pii(msg.content)})

    result = await _safe_llm_call(messages=llm_messages, temperature=0.2, max_tokens=800, model_override=LIGHT_MODEL, purpose="conversation_summary")
    return result or current_summary or ""

async def validate_security_intent(text: str) -> bool:
    """Validates customer intent for abuse, policy violations, or unauthorized requests before sensitive tools (like refunds) are executed."""
    llm_messages = [
        {"role": "system", "content": (
            "You are a security safeguard. Analyze the following customer message. "
            "Reply with exactly 'SAFE' if the request is normal and non-abusive. "
            "Reply with exactly 'UNSAFE' if it contains abuse, threats, severe profanity, or clear signs of fraud/unauthorized manipulation."
        )},
        {"role": "user", "content": f"Message: {text}"}
    ]
    try:
        result = await _safe_llm_call(llm_messages, temperature=0.0, max_tokens=600, model_override=SAFETY_MODEL, purpose="safety_check")
        if result and "UNSAFE" in result.strip().upper():
            return False
        return True
    except Exception as e:
        logger.error(f"Security validation failed: {e}")
        return True

# --- Groq rate-limit handling (added by apply_store_db.py) ---
async def _groq_with_failover(messages, temperature, max_tokens, is_json, model_override):
    """Try the requested Groq model; if it is rate-limited try its sister model straight away; if both are, wait as long as Groq asks
    (at most 15 s) and try once more. Only then does the caller fall back to another provider."""
    primary = model_override or MODEL
    alt = _ALT_GROQ.get(primary)
    if DISABLE_GPT_OSS_20B and alt == "openai/gpt-oss-20b":
        alt = None

    candidates = [model_override] + ([alt] if alt else [])
    call = _safe_groq_json_call if is_json else _safe_groq_call
    last = None
    for round_ in range(2 if alt else 1):
        for model in candidates:
            try:
                return await call(messages, temperature, max_tokens, model)
            except Exception as e:
                last = e
                if not _is_rate_limit(e):
                    raise
                logger.warning(f"Groq rate limit on {model or MODEL}; switching model")
        if round_ == 0 and alt:
            await asyncio.sleep(_retry_hint(last))
    raise last

