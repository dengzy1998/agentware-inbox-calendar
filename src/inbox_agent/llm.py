"""LLM client: OpenAI-compatible chat, driven ONLY by environment variables.

- ``OPENAI_API_KEY`` — if unset, no LLM call is ever attempted.
- ``OPENAI_BASE_URL`` — default ``https://api.openai.com/v1``.
- ``MODEL`` — default ``gpt-4o-mini``.

When no key is configured the client falls back to a clearly-labelled
local heuristic engine (the deterministic triage keywords + draft
templates in :mod:`inbox_agent.triage` / :mod:`inbox_agent.draft`).
No key is ever hard-coded, and no key is required to run the demo.
Stdlib only (``urllib``).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"


class LlmClient:
    """OpenAI-compatible chat client with a local-heuristic fallback."""

    def __init__(self, api_key=None, base_url=None, model=None):
        self.api_key = api_key if api_key is not None else os.environ.get("OPENAI_API_KEY")
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("MODEL") or DEFAULT_MODEL
        self.engine = "llm" if self.api_key else "local-heuristic"

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    def chat(self, messages, temperature: float = 0.0, timeout: int = 30) -> str:
        """One chat-completion call. Raises RuntimeError when unconfigured."""
        if not self.api_key:
            raise RuntimeError(
                "no OPENAI_API_KEY configured — use the local-heuristic "
                "fallback (classify_mail / draft_reply) instead"
            )
        payload = json.dumps({
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"LLM request failed: HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"LLM request failed: {exc.reason}") from exc
        return data["choices"][0]["message"]["content"]

    # -- Heuristic-backed helpers (LLM when available, local otherwise) --

    def classify_mail(self, mail) -> dict:
        """Classify a mail; result always carries ``engine`` + ``reason``."""
        from .triage import classify

        if not self.is_configured:
            result = classify(mail)
            result["engine"] = "local-heuristic"
            return result
        subject = mail.get("subject", "") if isinstance(mail, dict) else getattr(mail, "subject", "")
        body = mail.get("body", "") if isinstance(mail, dict) else getattr(mail, "body", "")
        prompt = (
            "Classify this email as JSON with keys category "
            "(meeting|urgent|billing|newsletter|spam|suspicious|follow_up|general), "
            "priority (high|medium|low), action "
            "(reply|schedule|follow_up|archive|ignore), reason (one sentence).\n\n"
            f"Subject: {subject}\nBody: {body}"
        )
        try:
            raw = self.chat([{"role": "user", "content": prompt}])
            result = json.loads(raw.strip().strip("`"))
            result["engine"] = "llm"
            return result
        except Exception:
            result = classify(mail)
            result["engine"] = "local-heuristic (llm call failed)"
            return result

    def draft_reply(self, mail, triage_result: dict, slots=None) -> dict:
        """Build a reply draft; LLM only polishes, templates are the base."""
        from .draft import build_draft

        draft = build_draft(mail, triage_result, slots=slots)
        draft["engine"] = "local-heuristic"
        if not self.is_configured:
            return draft
        try:
            prompt = (
                "Rewrite this reply draft to be concise and professional, "
                "keeping the same meaning, times and intent. "
                "Return only the rewritten body text.\n\n" + draft["body"]
            )
            draft["body"] = self.chat([{"role": "user", "content": prompt}]).strip()
            draft["engine"] = "llm"
        except Exception:
            pass
        return draft
