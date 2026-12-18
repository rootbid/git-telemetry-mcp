"""Privacy scrubber for redacting secrets, keys, tokens, and optional PII."""

import hashlib
import os
import re
from functools import lru_cache
from typing import Any

REDACTED_SECRET = "[REDACTED_SECRET]"
REDACTED_PII = "[REDACTED_PII]"
REDACTED_PATH = "[REDACTED_PATH]"

# Default secret regex patterns.  These patterns intentionally target token
# shapes and credential assignments rather than arbitrary high-entropy text.
DEFAULT_SECRET_PATTERNS: list[str] = [
    # Private keys (PEM, RSA, OpenSSH, EC, PGP)
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    r"-----BEGIN RSA PRIVATE KEY-----[\s\S]*?-----END RSA PRIVATE KEY-----",
    r"-----BEGIN OPENSSH PRIVATE KEY-----[\s\S]*?-----END OPENSSH PRIVATE KEY-----",
    r"-----BEGIN PGP PRIVATE KEY BLOCK-----[\s\S]*?-----END PGP PRIVATE KEY BLOCK-----",
    # A private key whose END line is missing (e.g. output truncated mid-key):
    # redact from BEGIN to the end of the text rather than leak the key body.
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----[\s\S]*",
    # Authorization headers
    r"(?i)authorization\s*:\s*(?:Bearer|Basic|Digest|HOBA|Mutual|AWS4-HMAC-SHA256)\s+[A-Za-z0-9._\-~+/=]+",
    # URLs with embedded credentials (e.g. https://user:pass@host). The
    # password may contain "/", so it runs to the last "@" before whitespace.
    # Bounded repeats keep matching linear on long runs of scheme characters.
    r"(?i)[a-z][a-z0-9+\-.]{0,31}://[^:\s/@]{1,1024}:[^@\s]{1,2048}@[^\s/]+",
    # Token-only userinfo (e.g. https://<token>@github.com); the length floor
    # keeps ordinary usernames such as git@ readable.
    r"(?i)\bhttps?://[^\s/@:]{16,}@[^\s/]+",
    # Credential-bearing HTTP headers such as X-Api-Key / X-Auth-Token.
    r"(?i)(?<![\w-])x-[\w-]*?(?:api[_-]?key|token|secret|auth|signature|password)\s*:\s*\S+",
    # Command-line credentials, common in shell history.
    r"(?i)--(?:password|passwd|pass|token|secret|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret)(?:=|\s+)\S+",
    r"(?i)\b(?:mysql|mysqldump|mysqladmin|mariadb)\b[^\n|;&]*?\s-p(?=\S)\S+",
    r"(?i)\bsshpass\s+-p\s*\S+",
    r"(?:(?<=\s)-u|--user)(?:=|\s+)[^\s:]+:\S+",
    # Google API keys
    r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])",
    # AWS access keys and secrets
    r"(?<![A-Z0-9])(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}(?![A-Z0-9])",
    r"(?i)(?:aws_secret_access_key|aws_access_key_id)\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{16,64}['\"]?",
    # GitHub tokens
    r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{36}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])gho_[A-Za-z0-9]{36}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])ghs_[A-Za-z0-9]{36}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])ghr_[A-Za-z0-9]{36}(?![A-Za-z0-9])",
    # OpenAI and Anthropic API keys
    r"(?<![A-Za-z0-9])sk-proj-[A-Za-z0-9_\-]{20,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{32,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])sk-[a-zA-Z0-9T3BlbkFJ]{20,}(?![A-Za-z0-9])",
    # Slack and Stripe tokens
    r"(?<![A-Za-z0-9])xox[baprs]-[0-9a-zA-Z]{10,48}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])sk_live_[0-9a-zA-Z]{24,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])rk_live_[0-9a-zA-Z]{24,}(?![A-Za-z0-9])",
    # GitLab personal/project/deploy, pipeline, and runner tokens
    r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])glptt-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])glrt-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])gldt-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])",
    # npm and PyPI API tokens
    r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{20,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])pypi-[A-Za-z0-9_-]{16,}(?![A-Za-z0-9])",
    # Azure DevOps PATs and common prefixed forms.  Unprefixed PATs are
    # redacted when assigned to a contextual PAT/token field below.
    r"(?<![A-Za-z0-9])azdpat_[A-Za-z0-9]{20,}(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])(?:azdo|azure[_-]?devops)[_-]?(?:pat|token)[_-]?[A-Za-z0-9]{20,84}(?![A-Za-z0-9])",
    r"(?i)(?:account[_-]?key|shared[_-]?access[_-]?signature)\s*=\s*['\"]?[^;\s'\"]+['\"]?",
    # Credential-named assignments. The name may carry any prefix, so
    # OPENAI_API_KEY, STRIPE_SECRET_KEY and PGPASSWORD are covered too.
    # Quoted credential values may contain spaces; redact the whole quoted value.
    r"(?i)(?<![a-z0-9_-])['\"]?(?:[a-z0-9]+[_-])*(?:api[_-]?key|apikey|secret[_-]?key|access[_-]?key|[a-z0-9]*pass(?:word|wd)|[a-z]*sql[_-]?pwd|token|tokens|secret|secrets|passphrase|credential|credentials|pat|auth(?:entication)?[_-]?token|access[_-]?token|refresh[_-]?token|id[_-]?token|bearer[_-]?token|client[_-]?secret|private[_-]?key|encryption[_-]?key|signing[_-]?key|webhook[_-]?secret|azure[_-]?devops[_-]?(?:pat|token))['\"]?\s*[:=]\s*(?:\"[^\"\n]*\"|'[^'\n]*')",
    r"(?i)(?<![a-z0-9_-])['\"]?(?:[a-z0-9]+[_-])*(?:api[_-]?key|apikey|secret[_-]?key|access[_-]?key|[a-z0-9]*pass(?:word|wd)|[a-z]*sql[_-]?pwd|token|tokens|secret|secrets|passphrase|credential|credentials|pat|auth(?:entication)?[_-]?token|access[_-]?token|refresh[_-]?token|id[_-]?token|bearer[_-]?token|client[_-]?secret|private[_-]?key|encryption[_-]?key|signing[_-]?key|webhook[_-]?secret|azure[_-]?devops[_-]?(?:pat|token))['\"]?\s*[:=]\s*['\"]?[^\s'\",}{\]]+['\"]?",
    # TOKEN=secret is still a credential and must not leak.  Quotes around
    # JSON/YAML keys and values are consumed as part of the redacted span.
    # JWT tokens (three base64url segments separated by dots)
    r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
]

# Optional scrubbing is opt-in so the serializer gate retains its historical
# default: secret redaction only.  These patterns are deliberately narrower
# than a catch-all path/email expression to avoid changing normal telemetry.
PII_PATTERNS: tuple[str, ...] = (
    r"(?i)(?<![\w.!#$%&'*+/=?^`{|}~-])[\w.!#$%&'*+/=?^`{|}~-]{1,256}@(?:[a-z0-9-]{1,63}\.)+[a-z]{2,}\b",
    r"(?<!\w)(?:\+?\d[\d(). -]{7,}\d)(?!\w)",
    r"(?<!\w)(?:\d{1,3}\.){3}\d{1,3}(?!\w)",
)

PATH_PATTERNS: tuple[str, ...] = (
    r"""(?<![\w])(?:~[\\/]|[A-Za-z]:[\\/]|/(?:home|Users|user|root|tmp|var|opt|srv|mnt|workspace|workspaces|private|Volumes)/)[^\s"'`,;)}\]]+""",
)

_PATTERN_CACHE_SIZE = 32


@lru_cache(maxsize=_PATTERN_CACHE_SIZE)
def _compile_patterns(raw_patterns: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """Compile a bounded pattern set, ignoring malformed user patterns."""
    # Configuration is user supplied.  One malformed custom pattern must not
    # disable the serializer gate or crash a tool response.
    return tuple(
        compiled
        for compiled in _compile_patterns_unfiltered(raw_patterns)
        if compiled is not None
    )


def _scoped_pattern(raw_pattern: str) -> str:
    """Rewrite a leading global ``(?flags)`` group as a scoped ``(?flags:...)``.

    Python rejects global inline flags anywhere but the start of a pattern, so
    they must be scoped before patterns can be joined into one alternation.
    """
    match = re.match(r"^\(\?([aiLmsux]+)\)", raw_pattern)
    if match is None:
        return f"(?:{raw_pattern})"
    return f"(?{match.group(1)}:{raw_pattern[match.end() :]})"


@lru_cache(maxsize=_PATTERN_CACHE_SIZE)
def _compile_gate(raw_patterns: tuple[str, ...]) -> re.Pattern[str] | None:
    """Compile one alternation that matches wherever any single pattern matches.

    Used only as a fast negative check: when the gate finds nothing, none of
    the individual patterns can match either, so sequential substitution would
    be a no-op. Any match falls back to the exact sequential substitution.
    Returns ``None`` (no fast path) if the combined pattern cannot be built.
    """
    valid = [
        raw_pattern
        for raw_pattern, compiled in zip(
            raw_patterns, _compile_patterns_unfiltered(raw_patterns), strict=True
        )
        if compiled is not None
    ]
    if not valid:
        return None
    try:
        return re.compile("|".join(_scoped_pattern(raw) for raw in valid))
    except (re.error, TypeError, ValueError, OverflowError, RecursionError):
        return None


@lru_cache(maxsize=_PATTERN_CACHE_SIZE)
def _compile_patterns_unfiltered(
    raw_patterns: tuple[str, ...],
) -> tuple[re.Pattern[str] | None, ...]:
    compiled: list[re.Pattern[str] | None] = []
    for raw_pattern in raw_patterns:
        try:
            compiled.append(re.compile(raw_pattern))
        except (re.error, TypeError, ValueError, OverflowError):
            compiled.append(None)
    return tuple(compiled)


def _normalise_patterns(extra_patterns: list[str] | None) -> tuple[str, ...]:
    env_patterns = os.getenv("GIT_TELEMETRY_EXCLUDE_PATTERNS", "")
    extra_key = (
        tuple(item for item in extra_patterns if isinstance(item, str))
        if extra_patterns
        else ()
    )
    return _normalise_patterns_cached(env_patterns, extra_key)


@lru_cache(maxsize=_PATTERN_CACHE_SIZE)
def _normalise_patterns_cached(
    env_patterns: str, extra_patterns: tuple[str, ...]
) -> tuple[str, ...]:
    raw_patterns = list(DEFAULT_SECRET_PATTERNS)
    seen = set(raw_patterns)

    configured_patterns: list[str] = (
        re.split(r"[,\n]", env_patterns) if env_patterns else []
    )
    configured_patterns.extend(extra_patterns)

    for pattern in configured_patterns:
        if not isinstance(pattern, str):
            continue
        pattern = pattern.strip()
        if pattern and pattern not in seen:
            raw_patterns.append(pattern)
            seen.add(pattern)
    return tuple(raw_patterns)


def scrub_fingerprint() -> str:
    """Identify the at-rest scrub configuration (secret patterns + paths).

    Persisted indexes store text scrubbed under this configuration; when it
    changes (for example a new ``GIT_TELEMETRY_EXCLUDE_PATTERNS`` entry), the
    index must be rebuilt so newly secret text is not kept on disk.
    """
    material = "\0".join(_normalise_patterns(None)) + "\0include_paths=1"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def get_compiled_patterns(
    extra_patterns: list[str] | None = None,
) -> list[re.Pattern[str]]:
    """Return safely compiled defaults plus configured patterns.

    The cache is bounded and callers receive a fresh list, so mutating the
    returned collection cannot corrupt cached state.
    """
    return list(_compile_patterns(_normalise_patterns(extra_patterns)))


def _apply_patterns(
    text: str,
    patterns: list[re.Pattern[str]] | tuple[re.Pattern[str], ...],
    replacement: str,
) -> str:
    scrubbed = text
    for pattern in patterns:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


def _apply_raw_patterns(
    text: str, raw_patterns: tuple[str, ...], replacement: str
) -> str:
    """Sequentially substitute, skipping the work when nothing can match."""
    gate = _compile_gate(raw_patterns)
    if gate is not None and gate.search(text) is None:
        return text
    return _apply_patterns(text, _compile_patterns(raw_patterns), replacement)


@lru_cache(maxsize=1)
def _compiled_pii_patterns() -> tuple[re.Pattern[str], ...]:
    return _compile_patterns(PII_PATTERNS)


@lru_cache(maxsize=1)
def _compiled_path_patterns() -> tuple[re.Pattern[str], ...]:
    return _compile_patterns(PATH_PATTERNS)


def scrub_pii(text: str) -> str:
    """Opt-in redaction of common email, phone-number, and IPv4 PII."""
    if not isinstance(text, str) or not text:
        return text
    return _apply_raw_patterns(text, PII_PATTERNS, REDACTED_PII)


def scrub_paths(text: str) -> str:
    """Opt-in redaction of common Unix, home, and Windows filesystem paths."""
    if not isinstance(text, str) or not text:
        return text
    return _apply_raw_patterns(text, PATH_PATTERNS, REDACTED_PATH)


def scrub_text(
    text: str,
    extra_patterns: list[str] | None = None,
    *,
    include_pii: bool = False,
    include_paths: bool = False,
) -> str:
    """Redact secrets, with optional explicit PII and path scrubbing."""
    if not isinstance(text, str) or not text:
        return text
    return _scrub_resolved(
        text, _normalise_patterns(extra_patterns), include_pii, include_paths
    )


def _scrub_resolved(
    text: str, secret_patterns: tuple[str, ...], include_pii: bool, include_paths: bool
) -> str:
    """Scrub one string with an already-resolved secret pattern set."""
    if not text:
        return text
    scrubbed = _apply_raw_patterns(text, secret_patterns, REDACTED_SECRET)
    if include_pii:
        scrubbed = _apply_raw_patterns(scrubbed, PII_PATTERNS, REDACTED_PII)
    if include_paths:
        scrubbed = _apply_raw_patterns(scrubbed, PATH_PATTERNS, REDACTED_PATH)
    return scrubbed


@lru_cache(maxsize=4096)
def _scrub_key(
    key: str, secret_patterns: tuple[str, ...], include_pii: bool, include_paths: bool
) -> str:
    """Memoized scrub for mapping keys, which repeat heavily across payloads."""
    return _scrub_resolved(key, secret_patterns, include_pii, include_paths)


# Telemetry payloads repeat the same short strings heavily (reflog messages,
# branch names, action labels), both within one payload and across calls.
# Memoizing them keeps the serializer gate in place while removing most of
# its cost. Long strings (diffs, file bodies) are rarely repeated and would
# make the cache's memory unbounded in practice, so they skip it.
_MEMO_MAX_LENGTH = 512
_MEMO_SIZE = 32768


@lru_cache(maxsize=_MEMO_SIZE)
def _scrub_value(
    text: str, secret_patterns: tuple[str, ...], include_pii: bool, include_paths: bool
) -> str:
    """Memoized scrub for short string values."""
    return _scrub_resolved(text, secret_patterns, include_pii, include_paths)


_SENSITIVE_FIELD_NAMES = frozenset(
    {
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwd",
        "passphrase",
        "credential",
        "credentials",
        "apikey",
        "auth_token",
        "access_token",
        "refresh_token",
        "id_token",
        "bearer_token",
        "client_secret",
        "private_key",
        "encryption_key",
        "signing_key",
        "webhook_secret",
        "pat",
        "azure_devops_pat",
    }
)


@lru_cache(maxsize=4096)
def _is_sensitive_field(name: str) -> bool:
    camel_case = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", name)
    normalised = re.sub(r"[-. ]", "_", camel_case).lower()
    if normalised in _SENSITIVE_FIELD_NAMES:
        return True

    if re.search(
        r"(?:^|_)(?:token|tokens|secret|secrets|password|passwd|passphrase|credential|credentials|pat)"
        r"(?:$|_(?:value|string|data|raw))",
        normalised,
    ):
        return True

    compact = normalised.replace("_", "")
    return compact.endswith(
        (
            "token",
            "secret",
            "password",
            "passwd",
            "passphrase",
            "credential",
            "credentials",
            "apikey",
            "privatekey",
            "encryptionkey",
            "signingkey",
            "pat",
        )
    )


def scrub_data(
    data: Any,
    extra_patterns: list[str] | None = None,
    *,
    include_pii: bool = False,
    include_paths: bool = False,
) -> Any:
    """Recursively scrub strings and redact values of sensitive fields."""
    # Resolve the configured pattern set once per call rather than per string.
    return _scrub_data_resolved(
        data, _normalise_patterns(extra_patterns), include_pii, include_paths
    )


def _scrub_data_resolved(
    data: Any, secret_patterns: tuple[str, ...], include_pii: bool, include_paths: bool
) -> Any:
    if isinstance(data, str):
        if len(data) <= _MEMO_MAX_LENGTH:
            return _scrub_value(data, secret_patterns, include_pii, include_paths)
        return _scrub_resolved(data, secret_patterns, include_pii, include_paths)
    if isinstance(data, dict):
        scrubbed_data = {}
        for key, value in data.items():
            scrubbed_key = _scrub_key(
                str(key), secret_patterns, include_pii, include_paths
            )
            if isinstance(key, str) and _is_sensitive_field(key) and value is not None:
                scrubbed_data[scrubbed_key] = REDACTED_SECRET
            else:
                scrubbed_data[scrubbed_key] = _scrub_data_resolved(
                    value, secret_patterns, include_pii, include_paths
                )
        return scrubbed_data
    if isinstance(data, list):
        return [
            _scrub_data_resolved(item, secret_patterns, include_pii, include_paths)
            for item in data
        ]
    if isinstance(data, tuple):
        return tuple(
            _scrub_data_resolved(item, secret_patterns, include_pii, include_paths)
            for item in data
        )
    if isinstance(data, set):
        return {
            _scrub_data_resolved(item, secret_patterns, include_pii, include_paths)
            for item in data
        }
    return data
