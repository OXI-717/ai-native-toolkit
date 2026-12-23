"""Explicit boundary between local validation messages and provider details."""


class SerpValidationError(ValueError):
    """Local validation failure with a static, credential-free public message.

    Never wrap provider exception text, artifact values or credential values in
    this exception. Untrusted ValueError messages remain redacted by the CLI.
    """
