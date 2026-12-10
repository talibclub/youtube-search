import os
import logging
from google import genai
from google.genai import types
from openai import OpenAI

logger = logging.getLogger(__name__)

_gemini_clients = {}
_gemini_key_cursor = 0
_openrouter_client = None

GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-flash-latest",
]

OPENROUTER_MODELS = [
    "openrouter/free",
]


def _get_gemini_keys():
    keys = []
    multi = os.environ.get("GEMINI_API_KEYS", "")
    for k in multi.split(","):
        k = k.strip()
        if k and k not in keys:
            keys.append(k)
    single = os.environ.get("GEMINI_API_KEY", "").strip()
    if single and single not in keys:
        keys.append(single)
    return keys


def _get_gemini_client(api_key):
    if api_key not in _gemini_clients:
        _gemini_clients[api_key] = genai.Client(api_key=api_key)
    return _gemini_clients[api_key]


def _convert_messages_for_gemini(messages):
    """Convert OpenAI-style messages list into Gemini system_instruction + contents."""
    system_parts = []
    contents = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if not content:
            continue
        if role == "system":
            system_parts.append(content)
        else:
            gemini_role = "model" if role == "assistant" else "user"
            if contents and contents[-1].role == gemini_role:
                contents[-1].parts.append(types.Part.from_text(text=content))
            else:
                contents.append(
                    types.Content(
                        role=gemini_role,
                        parts=[types.Part.from_text(text=content)],
                    )
                )

    if not contents:
        contents = [
            types.Content(role="user", parts=[types.Part.from_text(text="สวัสดี")])
        ]

    system_instruction = "\n\n".join(system_parts) if system_parts else None
    return system_instruction, contents


def _build_gemini_config(model_name, system_instruction, temperature):
    kwargs = {
        "temperature": temperature,
        "max_output_tokens": 2048,
    }
    if system_instruction:
        kwargs["system_instruction"] = system_instruction
    if "2.5" in model_name:
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
    return types.GenerateContentConfig(**kwargs)


def _call_gemini(messages, api_key, temperature=0.7, stream=False):
    """Call Google Gemini via official google-genai SDK."""
    client = _get_gemini_client(api_key)
    system_instruction, contents = _convert_messages_for_gemini(messages)

    if stream:
        def _stream_generator():
            last_error = None
            for model_name in GEMINI_MODELS:
                chunks_yielded = 0
                try:
                    config = _build_gemini_config(model_name, system_instruction, temperature)
                    response_stream = client.models.generate_content_stream(
                        model=model_name,
                        contents=contents,
                        config=config,
                    )
                    for chunk in response_stream:
                        text = getattr(chunk, "text", None)
                        if text:
                            chunks_yielded += 1
                            yield text
                    if chunks_yielded > 0:
                        return
                    raise RuntimeError(f"Model {model_name} returned empty stream")
                except Exception as e:
                    last_error = e
                    logger.warning(f"Gemini streaming model {model_name} failed: {e}")
                    if chunks_yielded > 0:
                        raise RuntimeError(f"Stream interrupted midway: {e}")
                    continue
            raise last_error or RuntimeError("All Gemini models failed")

        return _stream_generator()

    last_error = None
    for model_name in GEMINI_MODELS:
        try:
            config = _build_gemini_config(model_name, system_instruction, temperature)
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=config,
            )
            text = (getattr(response, "text", None) or "").strip()
            if text:
                return text
            raise RuntimeError(f"Model {model_name} returned empty text")
        except Exception as e:
            last_error = e
            logger.warning(f"Gemini model {model_name} failed: {e}")
            continue
    raise last_error or RuntimeError("All Gemini models failed")


def _call_openrouter(messages, api_key, model=None, temperature=0.7, stream=False):
    """Fallback completion using OpenRouter API."""
    global _openrouter_client
    if _openrouter_client is None:
        _openrouter_client = OpenAI(
            api_key=api_key,
            base_url="https://openrouter.ai/api/v1",
            timeout=30.0,
        )

    models_to_try = list(OPENROUTER_MODELS)
    if model and model not in models_to_try and not model.endswith(":free"):
        models_to_try.insert(0, model)

    extra_headers = {
        "HTTP-Referer": "https://youtube-search.vercel.app/",
        "X-Title": "YouTube Islamic Search",
    }

    if stream:
        def _stream_generator():
            for i, model_name in enumerate(models_to_try):
                chunks_yielded = 0
                try:
                    response = _openrouter_client.chat.completions.create(
                        model=model_name,
                        messages=messages,
                        temperature=temperature,
                        stream=True,
                        extra_headers=extra_headers,
                    )
                    for chunk in response:
                        if chunk.choices and chunk.choices[0].delta.content:
                            chunks_yielded += 1
                            yield chunk.choices[0].delta.content
                    if chunks_yielded > 0:
                        return
                except Exception as e:
                    logger.warning(f"OpenRouter Model {model_name} failed: {e}")
                    if chunks_yielded > 0:
                        raise RuntimeError(f"Stream interrupted midway: {e}")
                    if i == len(models_to_try) - 1:
                        raise
                    continue
        return _stream_generator()

    for i, model_name in enumerate(models_to_try):
        try:
            response = _openrouter_client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=temperature,
                stream=False,
                extra_headers=extra_headers,
            )
            return response.choices[0].message.content
        except Exception as e:
            logger.warning(f"OpenRouter Model {model_name} failed: {e}")
            if i == len(models_to_try) - 1:
                raise
            continue


def generate_completion(messages, model=None, temperature=0.7, stream=False):
    """
    Generate completion using Google Gemini SDK (primary) with OpenRouter fallback.
    """
    gemini_keys = _get_gemini_keys()
    openrouter_key = os.environ.get("OPENROUTER_API_KEY")

    if not gemini_keys and not openrouter_key:
        raise ValueError("ไม่พบ GEMINI_API_KEY หรือ OPENROUTER_API_KEY ในระบบ")

    # Round-robin starting key so parallel workers spread load across all GEMINI_API_KEYS
    global _gemini_key_cursor
    ordered_keys = []
    if gemini_keys:
        start_idx = _gemini_key_cursor % len(gemini_keys)
        _gemini_key_cursor += 1
        ordered_keys = gemini_keys[start_idx:] + gemini_keys[:start_idx]

    if stream:
        def _unified_stream():
            last_err = None
            for gk in ordered_keys:
                chunks_yielded = 0
                try:
                    for chunk in _call_gemini(messages, gk, temperature=temperature, stream=True):
                        chunks_yielded += 1
                        yield chunk
                    return
                except Exception as e:
                    last_err = e
                    logger.error(f"Primary Gemini stream failed: {e}")
                    if chunks_yielded > 0:
                        raise ValueError(f"เกิดข้อผิดพลาดจากเซิร์ฟเวอร์ AI: {e}")
                    continue

            if openrouter_key:
                try:
                    for chunk in _call_openrouter(messages, openrouter_key, model=model, temperature=temperature, stream=True):
                        yield chunk
                    return
                except Exception as e:
                    logger.error(f"Fallback OpenRouter stream failed: {e}")
                    raise ValueError(f"เกิดข้อผิดพลาดจากเซิร์ฟเวอร์ AI: {e}")

            raise ValueError(f"เกิดข้อผิดพลาดจากเซิร์ฟเวอร์ AI: {last_err}")

        return _unified_stream()

    last_err = None
    for gk in ordered_keys:
        try:
            return _call_gemini(messages, gk, temperature=temperature, stream=False)
        except Exception as e:
            last_err = e
            logger.error(f"Primary Gemini call failed: {e}")
            continue

    if openrouter_key:
        try:
            return _call_openrouter(messages, openrouter_key, model=model, temperature=temperature, stream=False)
        except Exception as e:
            logger.error(f"Fallback OpenRouter call failed: {e}")
            raise ValueError(f"เกิดข้อผิดพลาดจากเซิร์ฟเวอร์ AI: {e}")

    raise ValueError(f"เกิดข้อผิดพลาดจากเซิร์ฟเวอร์ AI: {last_err}")
