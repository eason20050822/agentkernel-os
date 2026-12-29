"""Transparent local formatter for examples, with no network or model credentials."""

from backend.kernel.tokens import count_tokens
from backend.providers.base import Completion, ProviderError, Request


class TemplateWriter:
    """A deterministic Provider for local tutorials. Replace it with an approved provider."""

    version = "example-template-v1"

    async def complete(self, request: Request, *, fault=None) -> Completion:
        if fault:
            raise ProviderError(fault)
        text = request.prompt.replace("{evidence}", request.tool_result)
        return Completion(
            text, count_tokens(request.message + request.context), count_tokens(text), self.version
        )

    async def aclose(self) -> None:
        pass
