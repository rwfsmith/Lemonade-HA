"""Async HTTP client for the Lemonade REST API using aiohttp (bundled with HA)."""

from __future__ import annotations

import aiohttp
import io
import json
import logging
import random
import re
import wave
from typing import Any

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)

from .const import (
    EP_CHAT_COMPLETIONS, EP_HEALTH, EP_MODELS, EP_SPEECH, EP_TRANSCRIPTIONS,
    LLM_REASONING_EFFORTS,
)

_LOGGER = logging.getLogger(__name__)

_CONNECT_TIMEOUT = aiohttp.ClientTimeout(total=10)
_READ_TIMEOUT = aiohttp.ClientTimeout(total=300)


class LemonadeClient:
    """Async wrapper around Lemonade's OpenAI-compatible HTTP API."""

    def __init__(self, host: str, port: int) -> None:
        self._base_url = f"http://{host}:{port}"
        self._session: aiohttp.ClientSession | None = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                base_url=self._base_url,
                # Lemonade closes connections after streamed responses, so reusing
                # one fails with ServerDisconnectedError.
                connector=aiohttp.TCPConnector(force_close=True),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def health_check(self) -> bool:
        try:
            session = self._get_session()
            async with session.get(EP_HEALTH, timeout=_CONNECT_TIMEOUT) as resp:
                return resp.status == 200
        except Exception:
            return False

    async def get_models(self) -> list[str]:
        """Return list of model IDs available on the server."""
        try:
            session = self._get_session()
            async with session.get(EP_MODELS, timeout=_CONNECT_TIMEOUT) as resp:
                resp.raise_for_status()
                data = await resp.json()
                return [m["id"] for m in data.get("data", [])]
        except Exception:
            return []

    async def transcribe(
        self, wav_bytes: bytes, model: str, language: str = "en", backend: str = "auto"
    ) -> str:
        data = aiohttp.FormData()
        data.add_field("file", io.BytesIO(wav_bytes), filename="audio.wav", content_type="audio/wav")
        data.add_field("model", model)
        if language and language != "auto":
            data.add_field("language", language)
        if backend and backend != "auto":
            data.add_field("backend", backend)
        _LOGGER.debug(
            "STT request → model=%s language=%s backend=%s audio_bytes=%d",
            model, language, backend, len(wav_bytes),
        )
        session = self._get_session()
        async with session.post(EP_TRANSCRIPTIONS, data=data, timeout=_READ_TIMEOUT) as resp:
            resp.raise_for_status()
            result = await resp.json()
            return result.get("text", "")

    async def chat_completion(
        self,
        messages: list[dict],
        model: str,
        max_tokens: int = 256,
        temperature: float = 0.7,
        tools: list[dict] | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[str, list[dict]]:
        """Send a chat completion request.

        Returns (text_content, tool_calls). On a plain text response tool_calls
        is empty; on a tool-call response text_content may be empty.
        """
        if reasoning_effort is not None and reasoning_effort not in LLM_REASONING_EFFORTS:
            raise ValueError(f"Unsupported reasoning effort: {reasoning_effort}")

        # Preserve the legacy Qwen3 no-thinking default only when effort is unset.
        disable_thinking = reasoning_effort is None and "qwen3" in model.lower()
        patched = list(messages)
        if disable_thinking:
            for i, msg in enumerate(patched):
                if msg.get("role") == "system" and msg.get("content"):
                    if "/no_think" not in msg["content"] and "/think" not in msg["content"]:
                        patched[i] = {**msg, "content": msg["content"] + " /no_think"}
                    break
            else:
                patched = [{"role": "system", "content": "/no_think"}] + patched

        body: dict[str, Any] = {
            "model": model,
            "messages": patched,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "seed": random.randint(0, 2**31 - 1),
            "stream": True,
        }
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        if disable_thinking:
            body["enable_thinking"] = False
            body["chat_template_kwargs"] = {"enable_thinking": False}
        if tools:
            body["tools"] = tools
        _LOGGER.debug("LLM request → %s", json.dumps(body, ensure_ascii=False))
        session = self._get_session()
        chunks: list[str] = []
        tc_parts: dict[int, dict] = {}  # tool_call index → accumulated fragment
        async with session.post(EP_CHAT_COMPLETIONS, json=body, timeout=_READ_TIMEOUT) as resp:
            resp.raise_for_status()
            async for raw_line in resp.content:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    event = json.loads(payload)
                    delta = event["choices"][0].get("delta", {})
                    # Plain text token
                    token = delta.get("content") or ""
                    if token:
                        chunks.append(token)
                    # Tool-call deltas (accumulated by index)
                    for tc_delta in delta.get("tool_calls", []):
                        idx = tc_delta.get("index", 0)
                        if idx not in tc_parts:
                            tc_parts[idx] = {
                                "id": "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            }
                        part = tc_parts[idx]
                        if tc_delta.get("id"):
                            part["id"] = tc_delta["id"]
                        fn = tc_delta.get("function", {})
                        if fn.get("name"):
                            part["function"]["name"] = fn["name"]
                        if fn.get("arguments"):
                            part["function"]["arguments"] += fn["arguments"]
                except Exception:
                    continue
        content = _THINK_RE.sub("", "".join(chunks)).strip()
        tool_calls = [tc_parts[i] for i in sorted(tc_parts)]
        return content, tool_calls

    async def synthesize_speech(
        self, text: str, model: str = "kokoro-v1", voice: str = "af_heart"
    ) -> bytes:
        """Return raw PCM bytes (24 kHz / 16-bit / mono).

        Retries once on ServerDisconnectedError, which occurs when aiohttp
        picks a stale keep-alive connection from the pool that the server has
        already closed.
        """
        body: dict[str, Any] = {
            "input": text,
            "model": model,
            "voice": voice,
            "response_format": "pcm",
        }
        _LOGGER.debug("TTS request → model=%s voice=%s text_len=%d", model, voice, len(text))
        for attempt in range(2):
            try:
                session = self._get_session()
                async with session.post(EP_SPEECH, json=body, timeout=_READ_TIMEOUT) as resp:
                    resp.raise_for_status()
                    return await resp.read()
            except aiohttp.ServerDisconnectedError:
                if attempt == 0:
                    _LOGGER.debug("TTS: server disconnected on attempt 1, retrying")
                    # Close the session so a fresh connection is made
                    await self.close()
                    continue
                raise

    # ── helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def pcm_to_wav(
        pcm: bytes,
        sample_rate: int,
        sample_width: int,
        channels: int,
    ) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(sample_width)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm)
        return buf.getvalue()
