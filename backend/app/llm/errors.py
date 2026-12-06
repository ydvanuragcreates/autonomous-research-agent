"""Normalised LLM error hierarchy.

Adapters map vendor exceptions onto these types so retry logic and callers can reason about
failures without importing any vendor SDK.
"""

from __future__ import annotations


class LLMError(Exception):
    retryable: bool = False

    def __init__(self, message: str, *, provider: str = "", retry_after_s: float | None = None):
        super().__init__(message)
        self.provider = provider
        self.retry_after_s = retry_after_s


class ProviderNotConfiguredError(LLMError):
    """The provider has no credentials or is not enabled in this deployment."""


class AuthError(LLMError):
    pass


class InvalidRequestError(LLMError):
    pass


class ContextLengthError(InvalidRequestError):
    pass


class CapabilityError(InvalidRequestError):
    """The selected model does not support a requested feature (e.g. tool calling)."""


class InvalidResponseError(LLMError):
    pass


class StructuredOutputError(LLMError):
    """The model failed to produce output matching the requested schema after repair attempts."""


class RateLimitError(LLMError):
    retryable = True


class ProviderUnavailableError(LLMError):
    retryable = True


class LLMTimeoutError(LLMError):
    retryable = True
