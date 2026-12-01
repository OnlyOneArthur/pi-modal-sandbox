"""Shared core engine for pi-modal bridge and worker."""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

VERSION = "0.1.0"
STDIN_CHUNK_BYTES = 64 * 1024
DEFAULT_MAX_ARCHIVE_MB = 100
DEFAULT_PI_VERSION = "1.7.0"

EXCLUDED_WALK_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "target",
        "dist",
        "build",
        ".next",
        ".cache",
    }
)

SAFE_ENV_NAMES: frozenset[str] = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.test",
        ".env.template",
        ".env.dist",
    }
)

ALWAYS_SECRET_NAMES: frozenset[str] = frozenset(
    {
        ".dev.vars",
        ".npmrc",
        ".pypirc",
        ".netrc",
        ".modal.toml",
        "auth.json",
        ".git-credentials",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
    }
)

ALWAYS_SECRET_PREFIXES: tuple[str, ...] = (
    "id_rsa.",
    "id_ed25519.",
    "id_ecdsa.",
    "id_dsa.",
)

ALWAYS_SECRET_SUFFIXES: tuple[str, ...] = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
)

PROJECT_BLOCKED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "allowHomeDirSync",
        "syncDotEnv",
        "defaultMode",
        "localCommandPrefixes",
        "localCommandRegexes",
        "trustedProjects",
        "hostOnlyTools",
        "allowLlmLocalDirective",
    }
)

PROJECT_PRIVILEGED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "volumes",
        "ports",
        "image",
        "workerModel",
        "gpu",
        "cpu",
        "memoryMb",
        "sandboxTimeoutSec",
        "idleTimeoutSec",
        "maxArchiveMb",
    }
)

SAFE_EXEC_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PI_SESSION_ID",
        "PI_PROVIDER",
        "PI_MODEL",
        "PI_REASONING_LEVEL",
    }
)

CPU_MIN: float = 0.125
CPU_MAX: float = 64.0
MEMORY_MB_MIN: int = 128
MEMORY_MB_MAX: int = 335872
SANDBOX_TIMEOUT_MIN: int = 60
SANDBOX_TIMEOUT_MAX: int = 86400
IDLE_TIMEOUT_MIN: float = 0
IDLE_TIMEOUT_MAX: float = 86400
MAX_ARCHIVE_MB_MIN: int = 1
MAX_ARCHIVE_MB_MAX: int = 2048

LOOPBACK_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
    }
)

# Ordered standard cloud providers and their API key environment variables.
CLOUD_PROVIDER_ENV_KEYS: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google": "GEMINI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "groq": "GROQ_API_KEY",
    "xai": "XAI_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}

# Canonical order when discovering cloud providers purely from environment variables.
CANONICAL_ENV_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("anthropic", "ANTHROPIC_API_KEY"),
    ("openai", "OPENAI_API_KEY"),
    ("google", "GEMINI_API_KEY"),
    ("openrouter", "OPENROUTER_API_KEY"),
    ("deepseek", "DEEPSEEK_API_KEY"),
    ("groq", "GROQ_API_KEY"),
    ("xai", "XAI_API_KEY"),
    ("mistral", "MISTRAL_API_KEY"),
)

DEFAULT_CLOUD_MODELS: dict[str, str] = {
    "anthropic": "claude-sonnet-4-5",
    "openai": "gpt-4.1",
    "google": "gemini-2.5-pro",
    "gemini": "gemini-2.5-pro",
    "openrouter": "anthropic/claude-sonnet-4-5",
    "deepseek": "deepseek-chat",
    "groq": "llama-3.3-70b-versatile",
    "xai": "grok-3",
    "mistral": "mistral-large-latest",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "defaultMode": "off",
    "cpu": 4,
    "memoryMb": 8192,
    "gpu": None,
    "sandboxTimeoutSec": 3600,
    "idleTimeoutSec": 600,
    "maxArchiveMb": DEFAULT_MAX_ARCHIVE_MB,
    "syncDotEnv": False,
    "allowHomeDirSync": False,
    "ports": [],
    "volumes": {},
    "image": {
        "apt": [],
        "pip": [],
        "npm": [],
        "commands": [],
        "env": {},
    },
}

_VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def to_bytes(val: Any) -> bytes:
    if val is None:
        return b""
    if isinstance(val, bytes):
        return val
    return str(val).encode("utf-8", errors="replace")


def resolve_pi_agent_dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolve Pi coding agent directory, honoring PI_CODING_AGENT_DIR."""
    env_map = os.environ if env is None else env
    raw = env_map.get("PI_CODING_AGENT_DIR")
    if raw and raw.strip():
        return Path(raw.strip()).expanduser()
    return (Path.home() / ".pi" / "agent").expanduser()


def read_json_if_exists(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Failed to parse {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TypeError(f"Expected JSON object in {path}")
    return data


def _is_valid_version_token(raw: str) -> bool:
    return bool(raw) and all(ch.isalnum() or ch in "._+-" for ch in raw)


def detect_pi_version(
    agent_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Detect installed Pi version from env or agent_dir, falling back to DEFAULT_PI_VERSION."""
    env_map = os.environ if env is None else env
    override = (env_map.get("PI_MODAL_PI_VERSION") or "").strip()
    if _is_valid_version_token(override):
        return override

    resolved_agent_dir = agent_dir if agent_dir is not None else resolve_pi_agent_dir(env_map)
    version_file = resolved_agent_dir / "install" / "current-version"
    if version_file.is_file():
        with contextlib.suppress(OSError):
            raw = version_file.read_text(encoding="utf-8").strip()
            if _is_valid_version_token(raw):
                return raw

    pkg_json = (
        resolved_agent_dir
        / "install"
        / "current"
        / "node_modules"
        / "@earendil-works"
        / "pi-coding-agent"
        / "package.json"
    )
    if pkg_json.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError, TypeError, ValueError):
            data = json.loads(pkg_json.read_text(encoding="utf-8"))
            ver = str(data.get("version") or "").strip()
            if _is_valid_version_token(ver):
                return ver

    return DEFAULT_PI_VERSION


def check_modal_auth(
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> tuple[bool, str | None, str | None]:
    """Check Modal authentication via env vars or ~/.modal.toml."""
    env_map = os.environ if env is None else env
    if (env_map.get("MODAL_TOKEN_ID") or "").strip() and (
        env_map.get("MODAL_TOKEN_SECRET") or ""
    ).strip():
        return True, "env", None

    modal_toml = (home if home is not None else Path.home()) / ".modal.toml"
    if modal_toml.is_file():
        try:
            raw = modal_toml.read_bytes()
        except OSError as exc:
            return False, None, f"Could not read ~/.modal.toml: {exc}"
        try:
            parsed = tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            return False, None, f"Could not parse ~/.modal.toml: {exc}"
        if isinstance(parsed, dict):
            for section in parsed.values():
                if isinstance(section, dict):
                    token_id = section.get("token_id")
                    token_secret = section.get("token_secret")
                    if (
                        isinstance(token_id, str)
                        and token_id.strip()
                        and isinstance(token_secret, str)
                        and token_secret.strip()
                    ):
                        return True, "~/.modal.toml", None
        return (
            False,
            None,
            "~/.modal.toml has no profile with non-empty token_id and token_secret",
        )

    return False, None, "Modal authentication missing (run: modal setup)"


def has_modal_auth(
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> bool:
    ok, _, _ = check_modal_auth(env=env, home=home)
    return ok


def validate_config_bounds(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize numeric resource/timeout bounds for any present keys."""
    validated: dict[str, Any] = {}

    if "cpu" in cfg:
        val = cfg["cpu"]
        if val is None or isinstance(val, bool):
            raise ValueError(f"Invalid cpu value: {val!r}")
        try:
            cpu_val = float(val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid cpu value: {val!r}") from exc
        if not math.isfinite(cpu_val) or cpu_val < CPU_MIN or cpu_val > CPU_MAX:
            raise ValueError(f"cpu must be between {CPU_MIN} and {CPU_MAX}, got {val!r}")
        validated["cpu"] = cpu_val

    if "memoryMb" in cfg:
        val = cfg["memoryMb"]
        if val is None or isinstance(val, bool):
            raise ValueError(f"Invalid memoryMb value: {val!r}")
        if isinstance(val, float):
            if not math.isfinite(val) or not val.is_integer():
                raise ValueError(f"Invalid memoryMb value: {val!r}")
            mem_val = int(val)
        else:
            try:
                mem_val = int(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid memoryMb value: {val!r}") from exc
        if mem_val < MEMORY_MB_MIN or mem_val > MEMORY_MB_MAX:
            raise ValueError(
                f"memoryMb must be between {MEMORY_MB_MIN} and {MEMORY_MB_MAX}, got {val!r}"
            )
        validated["memoryMb"] = mem_val

    if "sandboxTimeoutSec" in cfg:
        val = cfg["sandboxTimeoutSec"]
        if val is None or isinstance(val, bool):
            raise ValueError(f"Invalid sandboxTimeoutSec value: {val!r}")
        if isinstance(val, float):
            if not math.isfinite(val) or not val.is_integer():
                raise ValueError(f"Invalid sandboxTimeoutSec value: {val!r}")
            timeout_val = int(val)
        else:
            try:
                timeout_val = int(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid sandboxTimeoutSec value: {val!r}") from exc
        if timeout_val < SANDBOX_TIMEOUT_MIN or timeout_val > SANDBOX_TIMEOUT_MAX:
            raise ValueError(
                f"sandboxTimeoutSec must be between {SANDBOX_TIMEOUT_MIN} and "
                f"{SANDBOX_TIMEOUT_MAX}, got {val!r}"
            )
        validated["sandboxTimeoutSec"] = timeout_val

    if "idleTimeoutSec" in cfg:
        val = cfg["idleTimeoutSec"]
        if val is None or isinstance(val, bool):
            raise ValueError(f"Invalid idleTimeoutSec value: {val!r}")
        try:
            idle_val = float(val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid idleTimeoutSec value: {val!r}") from exc
        if not math.isfinite(idle_val) or idle_val < IDLE_TIMEOUT_MIN or idle_val > IDLE_TIMEOUT_MAX:
            raise ValueError(
                f"idleTimeoutSec must be between {IDLE_TIMEOUT_MIN} and "
                f"{IDLE_TIMEOUT_MAX}, got {val!r}"
            )
        validated["idleTimeoutSec"] = idle_val

    if "maxArchiveMb" in cfg:
        val = cfg["maxArchiveMb"]
        if val is None or isinstance(val, bool):
            raise ValueError(f"Invalid maxArchiveMb value: {val!r}")
        if isinstance(val, float):
            if not math.isfinite(val) or not val.is_integer():
                raise ValueError(f"Invalid maxArchiveMb value: {val!r}")
            archive_val = int(val)
        else:
            try:
                archive_val = int(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid maxArchiveMb value: {val!r}") from exc
        if archive_val < MAX_ARCHIVE_MB_MIN or archive_val > MAX_ARCHIVE_MB_MAX:
            raise ValueError(
                f"maxArchiveMb must be between {MAX_ARCHIVE_MB_MIN} and "
                f"{MAX_ARCHIVE_MB_MAX}, got {val!r}"
            )
        validated["maxArchiveMb"] = archive_val

    return validated


def load_global_modal_config(agent_dir: Path | None = None) -> dict[str, Any]:
    resolved = agent_dir if agent_dir is not None else resolve_pi_agent_dir()
    return read_json_if_exists(resolved / "modal-backend.json")


def is_project_trusted(
    cwd: str | Path,
    trusted_project: bool = False,
    global_cfg: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when project .pi/modal.json is explicitly trusted by flag, env, or global config."""
    if trusted_project:
        return True
    env_map = os.environ if env is None else env
    if (env_map.get("PI_MODAL_TRUST_PROJECT") or "").strip() == "1":
        return True
    if isinstance(global_cfg, Mapping):
        trusted_entries = global_cfg.get("trustedProjects")
        if isinstance(trusted_entries, (list, tuple, set)):
            try:
                cwd_real = os.path.realpath(Path(cwd).expanduser())
            except OSError:
                return False
            for entry in trusted_entries:
                if not isinstance(entry, str) or not entry.strip():
                    continue
                try:
                    if os.path.realpath(Path(entry.strip()).expanduser()) == cwd_real:
                        return True
                except OSError:
                    continue
    return False


def load_project_modal_config_with_warnings(
    cwd: str | Path,
    trusted_project: bool = False,
    global_cfg: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Read <cwd>/.pi/modal.json if present, enforcing project config trust boundaries."""
    cfg_path = Path(cwd) / ".pi" / "modal.json"
    if not cfg_path.is_file():
        return {}, []
    raw = read_json_if_exists(cfg_path)
    trusted = is_project_trusted(
        cwd,
        trusted_project=trusted_project,
        global_cfg=global_cfg,
        env=env,
    )
    warnings: list[str] = []
    sanitized: dict[str, Any] = {}
    for key, val in raw.items():
        if key in PROJECT_BLOCKED_CONFIG_KEYS:
            warnings.append(
                f"Ignored security-sensitive key '{key}' in {cfg_path}; "
                "configure it only in personal ~/.pi/agent/modal-backend.json."
            )
            continue
        if not trusted and key in PROJECT_PRIVILEGED_CONFIG_KEYS:
            warnings.append(
                f"Ignored privileged key '{key}' in untrusted project config {cfg_path}; "
                "add this project path to 'trustedProjects' in ~/.pi/agent/modal-backend.json "
                "or set PI_MODAL_TRUST_PROJECT=1 to allow it."
            )
            continue
        sanitized[key] = val
    return sanitized, warnings


def load_project_modal_config(
    cwd: str | Path,
    trusted_project: bool = False,
    global_cfg: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read <cwd>/.pi/modal.json if present, enforcing project config trust boundaries."""
    sanitized, _ = load_project_modal_config_with_warnings(
        cwd,
        trusted_project=trusted_project,
        global_cfg=global_cfg,
        env=env,
    )
    return sanitized


@dataclass(frozen=True)
class ImageSpec:
    """Declarative sandbox image specification layered onto the base Pi image."""

    apt: Sequence[str] = ()
    pip: Sequence[str] = ()
    npm: Sequence[str] = ()
    commands: Sequence[str] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    pi_version: str = DEFAULT_PI_VERSION

    def __post_init__(self) -> None:
        apt_norm = tuple(dict.fromkeys(str(s).strip() for s in (self.apt or ()) if str(s).strip()))
        pip_norm = tuple(dict.fromkeys(str(s).strip() for s in (self.pip or ()) if str(s).strip()))
        npm_norm = tuple(dict.fromkeys(str(s).strip() for s in (self.npm or ()) if str(s).strip()))
        cmd_norm = tuple(str(s).strip() for s in (self.commands or ()) if str(s).strip())
        env_norm: dict[str, str] = {}
        if isinstance(self.env, Mapping):
            for k in sorted(self.env.keys()):
                v = self.env[k]
                if isinstance(k, str) and k.strip() and v is not None:
                    env_norm[k.strip()] = str(v)

        ver = str(self.pi_version or DEFAULT_PI_VERSION).strip()
        if not _is_valid_version_token(ver):
            raise ValueError(f"Invalid pi_version: {self.pi_version!r}")

        object.__setattr__(self, "apt", apt_norm)
        object.__setattr__(self, "pip", pip_norm)
        object.__setattr__(self, "npm", npm_norm)
        object.__setattr__(self, "commands", cmd_norm)
        object.__setattr__(self, "env", env_norm)
        object.__setattr__(self, "pi_version", ver)

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any] | None,
        pi_version: str | None = None,
    ) -> ImageSpec:
        data = raw if isinstance(raw, Mapping) else {}
        resolved_version = pi_version or str(data.get("pi_version") or data.get("piVersion") or "")
        if not resolved_version:
            resolved_version = detect_pi_version()
        return cls(
            apt=data.get("apt") or (),
            pip=data.get("pip") or (),
            npm=data.get("npm") or (),
            commands=data.get("commands") or (),
            env=data.get("env") or {},
            pi_version=resolved_version,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "apt": list(self.apt),
            "pip": list(self.pip),
            "npm": list(self.npm),
            "commands": list(self.commands),
            "env": dict(self.env),
            "piVersion": self.pi_version,
        }


def build_modal_image(
    modal_mod: Any,
    spec: ImageSpec | Mapping[str, Any] | None = None,
) -> Any:
    """Build deterministic Modal image starting from Debian Slim Python 3.12 + Node 22 + Pi."""
    if isinstance(spec, ImageSpec):
        img_spec = spec
    else:
        img_spec = ImageSpec.from_dict(spec)

    image = (
        modal_mod.Image.debian_slim(python_version="3.12")
        .apt_install(
            "curl",
            "ca-certificates",
            "git",
            "ripgrep",
            "fd-find",
            "jq",
            "build-essential",
            "tar",
            "gzip",
            "gnupg",
        )
        .run_commands(
            "curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -y nodejs",
            f"npm install -g @earendil-works/pi-coding-agent@{img_spec.pi_version}",
            "node --version && pi --version",
        )
    )

    if img_spec.apt:
        image = image.apt_install(*img_spec.apt)
    if img_spec.pip:
        image = image.pip_install(*img_spec.pip)
    if img_spec.npm:
        quoted = " ".join(shlex.quote(pkg) for pkg in img_spec.npm)
        image = image.run_commands(f"npm install -g {quoted}")
    if img_spec.commands:
        image = image.run_commands(*img_spec.commands)
    if img_spec.env:
        image = image.env(dict(img_spec.env))

    return image


def normalize_ports(ports: Any) -> list[int]:
    """Validate, deduplicate, and sort TCP port numbers in 1..65535."""
    if ports is None:
        return []
    if not isinstance(ports, (list, tuple, set)):
        raise TypeError("ports must be a list of integers")
    seen: set[int] = set()
    for raw in ports:
        if isinstance(raw, bool):
            raise TypeError(f"Invalid port value: {raw!r} (expected integer 1-65535)")
        if isinstance(raw, str) and raw.strip().isdigit():
            val = int(raw.strip())
        elif isinstance(raw, int):
            val = raw
        else:
            raise ValueError(f"Invalid port value: {raw!r} (expected integer 1-65535)")
        if val < 1 or val > 65535:
            raise ValueError(f"Port out of range: {val} (expected 1-65535)")
        seen.add(val)
    return sorted(seen)


def validate_mount_path(mount_path: str) -> str:
    """Validate a Modal Volume container mount path."""
    if not isinstance(mount_path, str) or not mount_path.strip():
        raise ValueError(f"Volume mount path must be a non-empty absolute path: {mount_path!r}")
    raw = mount_path.strip()
    if "\0" in raw or not raw.startswith("/"):
        raise ValueError(f"Volume mount path must be absolute: {mount_path!r}")
    if ".." in PurePosixPath(raw).parts:
        raise ValueError(f"Volume mount path must not contain '..': {mount_path!r}")
    norm = posixpath.normpath(raw)
    if norm == "/":
        raise ValueError("Refusing to mount volume at root '/'")
    if norm == "/workspace" or norm.startswith("/workspace/"):
        raise ValueError(f"Refusing to mount volume inside '/workspace': {mount_path!r}")
    if norm == "/tmp" or norm.startswith("/tmp/pi-"):
        raise ValueError(f"Refusing to mount volume at reserved '/tmp' or '/tmp/pi-*' path: {mount_path!r}")
    return norm


def _validate_volume_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Volume name must be a non-empty string: {name!r}")
    clean = name.strip()
    if not _VOLUME_NAME_RE.match(clean):
        raise ValueError(
            f"Invalid Modal volume name {name!r}; expected 1-64 characters matching [A-Za-z0-9._-]"
        )
    return clean


def normalize_volume_map(volumes_dict: Mapping[str, Any] | None) -> dict[str, str]:
    """Normalize volumes mapping to canonical {mount_path: volume_name}.

    Accepts either {mount_path: volume_name} or {volume_name: mount_path} because
    mount paths always start with '/' and Modal volume names never contain '/'.
    """
    if not volumes_dict:
        return {}
    if not isinstance(volumes_dict, Mapping):
        raise TypeError("volumes must be a JSON object mapping mount paths to volume names")

    normalized: dict[str, str] = {}
    for raw_k, raw_v in volumes_dict.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            raise TypeError(f"Invalid volume mapping entry: {raw_k!r}: {raw_v!r}")
        k = raw_k.strip()
        v = raw_v.strip()
        k_is_path = k.startswith("/")
        v_is_path = v.startswith("/")
        if k_is_path and v_is_path:
            raise ValueError(
                f"Invalid volume entry {raw_k!r}: {raw_v!r} — volume name cannot start with '/'"
            )
        if not k_is_path and not v_is_path:
            raise ValueError(
                f"Volume mount path must be absolute (starting with '/'): {raw_k!r}: {raw_v!r}"
            )
        if k_is_path:
            mount_path = validate_mount_path(k)
            vol_name = _validate_volume_name(v)
        else:
            vol_name = _validate_volume_name(k)
            mount_path = validate_mount_path(v)

        if mount_path in normalized and normalized[mount_path] != vol_name:
            raise ValueError(f"Duplicate volume mount path: {mount_path!r}")
        normalized[mount_path] = vol_name
    return normalized


def resolve_volumes(
    modal_mod: Any,
    volumes_dict: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate mount paths and resolve Modal Volume objects keyed by mount_path."""
    normalized = normalize_volume_map(volumes_dict)
    return {
        mount_path: modal_mod.Volume.from_name(vol_name, create_if_missing=True)
        for mount_path, vol_name in normalized.items()
    }


def is_local_or_loopback_url(url: Any) -> bool:
    """Return True when url points to localhost, loopback, 0.0.0.0, or .local."""
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if host in LOOPBACK_HOSTS:
        return True
    if host.startswith("127."):
        return True
    return host.endswith((".local", ".localhost"))


def _find_provider_auth(
    provider: str,
    auth: Mapping[str, Any],
    remote_providers: Mapping[str, Any],
    env_map: Mapping[str, str],
) -> tuple[Any, str | None]:
    if auth.get(provider):
        return auth[provider], "auth.json"

    prov_cfg = remote_providers.get(provider)
    if isinstance(prov_cfg, Mapping):
        raw_api_key = prov_cfg.get("apiKey")
        if isinstance(raw_api_key, str) and raw_api_key.strip():
            token = raw_api_key.strip()
            if not token.startswith("!"):
                if env_map.get(token):
                    return {"type": "api_key", "key": env_map[token]}, f"env:{token}"
                return {"type": "api_key", "key": token}, "models.json"

    env_candidates = [
        CLOUD_PROVIDER_ENV_KEYS.get(provider.lower()),
        f"{provider.upper().replace('-', '_')}_API_KEY",
    ]
    for env_key in env_candidates:
        if env_key and env_map.get(env_key):
            return {"type": "api_key", "key": env_map[env_key]}, f"env:{env_key}"

    return None, None


def _default_model_for_provider(
    provider: str,
    settings: Mapping[str, Any],
    remote_providers: Mapping[str, Any],
) -> str | None:
    if provider == str(settings.get("defaultProvider") or "").strip():
        default_model = str(settings.get("defaultModel") or "").strip()
        if default_model:
            return default_model

    prov_cfg = remote_providers.get(provider)
    if isinstance(prov_cfg, Mapping):
        models_list = prov_cfg.get("models")
        if isinstance(models_list, list):
            for entry in models_list:
                if isinstance(entry, Mapping) and entry.get("id"):
                    return str(entry["id"]).strip()
                if isinstance(entry, str) and entry.strip():
                    return entry.strip()

    return DEFAULT_CLOUD_MODELS.get(provider.lower())


def _is_oauth_credential(cred: Any) -> bool:
    if not isinstance(cred, Mapping):
        return False
    cred_type = str(cred.get("type") or "").strip().lower()
    if cred_type == "oauth":
        return True
    return bool(cred.get("refresh") or cred.get("refresh_token"))


def resolve_pi_cloud_config(
    cwd: str | Path | None = None,
    agent_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    trusted_project: bool = False,
) -> dict[str, Any]:
    """Resolve a cloud-reachable Pi provider, model, and credentials for Modal workers.

    Selection precedence:
    1. PI_MODAL_PROVIDER / PI_MODAL_MODEL environment variables
    2. <cwd>/.pi/modal.json `workerModel` ("provider/model" or "model") when project is trusted
    3. <agent_dir>/settings.json defaultProvider / defaultModel (if cloud-reachable & authenticated)
    4. First authenticated cloud-reachable provider (auth.json, models.json, or standard env vars)
    """
    env_map = os.environ if env is None else env
    resolved_agent_dir = agent_dir if agent_dir is not None else resolve_pi_agent_dir(env_map)

    settings = read_json_if_exists(resolved_agent_dir / "settings.json")
    models = read_json_if_exists(resolved_agent_dir / "models.json")
    auth = read_json_if_exists(resolved_agent_dir / "auth.json")
    global_cfg = load_global_modal_config(resolved_agent_dir)
    project_cfg: dict[str, Any] = {}
    project_warnings: list[str] = []
    if cwd is not None:
        project_cfg, project_warnings = load_project_modal_config_with_warnings(
            cwd,
            trusted_project=trusted_project,
            global_cfg=global_cfg,
            env=env_map,
        )

    raw_providers = models.get("providers") if isinstance(models.get("providers"), dict) else {}
    remote_providers: dict[str, Any] = {}
    skipped_local: list[str] = []
    for name, cfg in raw_providers.items():
        if isinstance(cfg, dict) and is_local_or_loopback_url(cfg.get("baseUrl")):
            skipped_local.append(name)
        else:
            remote_providers[name] = cfg
    skipped_local_set = set(skipped_local)

    # Enumerate all authenticated cloud-reachable providers in deterministic order.
    available_providers: list[str] = []
    seen_providers: set[str] = set()

    def _consider_available(name: str) -> None:
        if not name or name in seen_providers or name in skipped_local_set:
            return
        cred, _ = _find_provider_auth(name, auth, remote_providers, env_map)
        if cred is not None:
            seen_providers.add(name)
            available_providers.append(name)

    for name in auth:
        _consider_available(str(name))
    for name in remote_providers:
        _consider_available(str(name))
    for name, env_key in CANONICAL_ENV_PROVIDERS:
        if env_map.get(env_key):
            _consider_available(name)

    env_provider = (env_map.get("PI_MODAL_PROVIDER") or "").strip()
    env_model = (env_map.get("PI_MODAL_MODEL") or "").strip()

    worker_model_raw = str(project_cfg.get("workerModel") or "").strip()
    wm_provider = ""
    wm_model = ""
    if worker_model_raw:
        if "/" in worker_model_raw:
            wm_provider, wm_model = (part.strip() for part in worker_model_raw.split("/", 1))
        else:
            wm_model = worker_model_raw

    settings_provider = str(settings.get("defaultProvider") or "").strip()
    settings_model = str(settings.get("defaultModel") or "").strip()

    provider = ""
    model = ""
    fallback_warning: str | None = None
    explicit_provider = False

    if env_provider:
        provider = env_provider
        model = env_model
        explicit_provider = True
    elif wm_provider:
        provider = wm_provider
        model = env_model or wm_model
        explicit_provider = True
    else:
        if settings_provider:
            if settings_provider in skipped_local_set:
                fallback_warning = (
                    f"Skipped local default provider '{settings_provider}' (loopback baseUrl); "
                )
            else:
                cred, _ = _find_provider_auth(settings_provider, auth, remote_providers, env_map)
                if cred is not None:
                    provider = settings_provider
                    model = env_model or wm_model or settings_model
                else:
                    fallback_warning = (
                        f"Default provider '{settings_provider}' has no cloud credentials; "
                    )

        if not provider and available_providers:
            provider = available_providers[0]
            model = env_model or wm_model or (
                _default_model_for_provider(provider, settings, remote_providers) or ""
            )
            if fallback_warning:
                fallback_warning += f"selected cloud provider '{provider}'."

    if not provider:
        skipped_note = (
            f" Skipped loopback/local providers: {', '.join(sorted(skipped_local))}."
            if skipped_local
            else ""
        )
        raise RuntimeError(
            "No cloud-reachable LLM provider configured."
            f"{skipped_note} Set PI_MODAL_PROVIDER/PI_MODAL_MODEL, configure .pi/modal.json workerModel,"
            " or export a cloud API key (e.g. ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY)."
        )

    if provider in skipped_local_set:
        hint = (
            f" Available cloud providers: {', '.join(available_providers)}."
            if available_providers
            else ""
        )
        raise RuntimeError(
            f"Provider '{provider}' uses a local/loopback baseUrl unreachable from Modal cloud."
            f" Choose a cloud-reachable provider.{hint}"
        )

    cred, auth_source = _find_provider_auth(provider, auth, remote_providers, env_map)
    if cred is None or auth_source is None:
        raise RuntimeError(
            f"No credentials found for cloud provider '{provider}' in "
            f"{resolved_agent_dir / 'auth.json'} or environment."
        )

    if not model:
        model = _default_model_for_provider(provider, settings, remote_providers) or ""
    if not model:
        raise RuntimeError(
            f"No model configured for provider '{provider}'. "
            "Set PI_MODAL_MODEL, .pi/modal.json workerModel, or defaultModel in settings.json."
        )

    warnings_notes: list[str] = []
    for proj_warn in project_warnings:
        if "'workerModel'" in proj_warn:
            warnings_notes.append(proj_warn)
    if not explicit_provider and fallback_warning:
        warnings_notes.append(fallback_warning)
    if _is_oauth_credential(cred):
        warnings_notes.append(
            f"Provider '{provider}' uses OAuth credentials (including refresh token) that will be "
            "copied into the remote sandbox; prefer a scoped API key when running untrusted code."
        )
    warning: str | None = " ".join(warnings_notes) if warnings_notes else None

    remote_auth: dict[str, Any] = {provider: cred}
    remote_settings = {
        "defaultProvider": provider,
        "defaultModel": model,
    }
    selected_model_cfg = remote_providers.get(provider)
    remote_models: dict[str, Any] = {}
    if isinstance(selected_model_cfg, Mapping):
        cleaned_cfg = {k: v for k, v in selected_model_cfg.items() if k != "apiKey"}
        remote_models = {"providers": {provider: cleaned_cfg}}

    return {
        "provider": provider,
        "model": model,
        "auth_source": auth_source,
        "available_providers": available_providers,
        "skipped_local_providers": sorted(skipped_local),
        "warning": warning,
        "remote_settings": remote_settings,
        "remote_models": remote_models,
        "remote_auth": remote_auth,
    }


def is_unsafe_sync_root(
    path: str | Path,
    allow_home_dir_sync: bool = False,
    home: Path | None = None,
) -> bool:
    """Return True if path is '/' (always) or user home directory (unless explicitly allowed)."""
    try:
        resolved = Path(path).expanduser().resolve()
        home_resolved = (home if home is not None else Path.home()).expanduser().resolve()
    except OSError:
        return True
    if resolved == Path("/"):
        return True
    if allow_home_dir_sync:
        return False
    return resolved == home_resolved


def is_secret_relpath(rel_posix: str, sync_dot_env: bool = False) -> bool:
    """Return True if a workspace-relative path looks like a secret/credential file."""
    norm_posix = rel_posix.replace("\\", "/")
    posix_path = PurePosixPath(norm_posix)
    parts_low = tuple(part.lower() for part in posix_path.parts)
    name = posix_path.name
    low = name.lower()

    if ".ssh" in parts_low:
        return True
    for i in range(len(parts_low) - 1):
        if parts_low[i] == ".aws" and parts_low[i + 1] == "credentials":
            return True

    if low in ALWAYS_SECRET_NAMES:
        return True
    if low.startswith(ALWAYS_SECRET_PREFIXES) or low.endswith(ALWAYS_SECRET_SUFFIXES):
        return True
    if "credentials" in low and low.endswith(".json"):
        return True

    if sync_dot_env:
        return False

    if low == ".env" or low.startswith(".env."):
        return not (
            low in SAFE_ENV_NAMES or low.endswith((".example", ".sample", ".test", ".template"))
        )
    if low.endswith(".env"):
        return not low.endswith((".example.env", ".sample.env", ".test.env", ".template.env"))
    return False


def _has_git_segment(parts: Sequence[str]) -> bool:
    return any(part.lower() == ".git" for part in parts)


def validate_safe_relpath(root: str | Path, rel_posix: str) -> Path:
    """Validate rel_posix stays strictly inside root, has no .git segment, and traverses no symlinks."""
    if not isinstance(rel_posix, str) or not rel_posix or "\0" in rel_posix:
        raise RuntimeError(f"Unsafe sync path rejected: {rel_posix!r}")
    if rel_posix.startswith(("/", "\\")) or "\\" in rel_posix:
        raise RuntimeError(f"Unsafe sync path rejected: {rel_posix!r}")

    raw_parts = PurePosixPath(rel_posix).parts
    if (
        not raw_parts
        or ".." in raw_parts
        or raw_parts[0] in (".", "..")
        or _has_git_segment(raw_parts)
    ):
        raise RuntimeError(f"Unsafe sync path rejected: {rel_posix!r}")

    norm = posixpath.normpath(rel_posix)
    norm_parts = PurePosixPath(norm).parts
    if (
        not norm_parts
        or norm_parts[0] in (".", "..")
        or ".." in norm_parts
        or _has_git_segment(norm_parts)
    ):
        raise RuntimeError(f"Unsafe sync path rejected: {rel_posix!r}")

    root_real = os.path.realpath(root)
    root_path = Path(root_real)

    cur = root_path
    for part in norm_parts[:-1]:
        cur = cur / part
        if os.path.islink(cur):
            raise RuntimeError(f"Sync path traverses symlink component: {rel_posix!r}")

    target = root_path.joinpath(*norm_parts)
    parent_real = os.path.realpath(target.parent)
    if parent_real != root_real and not parent_real.startswith(root_real + os.sep):
        raise RuntimeError(f"Sync path escapes workspace root: {rel_posix!r}")
    if parent_real != root_real:
        rel_parent_parts = Path(os.path.relpath(parent_real, root_real)).parts
        if ".." in rel_parent_parts or _has_git_segment(rel_parent_parts):
            raise RuntimeError(f"Sync path resolves into forbidden directory: {rel_posix!r}")
    return target


def is_git_work_tree(cwd: Path) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=30,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def collect_workspace_files(cwd: str | Path, sync_dot_env: bool = False) -> list[str]:
    root_path = Path(cwd)
    files: list[str] = []
    if is_git_work_tree(root_path):
        try:
            proc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(root_path),
                    "ls-files",
                    "-z",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            proc = None
        if proc is not None and proc.returncode == 0:
            for raw in proc.stdout.split(b"\0"):
                if not raw:
                    continue
                rel = raw.decode("utf-8", errors="surrogateescape")
                if _has_git_segment(PurePosixPath(rel).parts):
                    continue
                if is_secret_relpath(rel, sync_dot_env=sync_dot_env):
                    continue
                full = root_path / rel
                if os.path.lexists(full) and not (full.is_dir() and not full.is_symlink()):
                    files.append(rel)
            return sorted(set(files))

    for walk_root, dirs, filenames in os.walk(root_path, followlinks=False):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_WALK_DIRS]
        walk_root_path = Path(walk_root)
        for name in filenames:
            full = walk_root_path / name
            rel = full.relative_to(root_path).as_posix()
            if _has_git_segment(PurePosixPath(rel).parts):
                continue
            if is_secret_relpath(rel, sync_dot_env=sync_dot_env):
                continue
            if os.path.lexists(full) and not (full.is_dir() and not full.is_symlink()):
                files.append(rel)
    return sorted(set(files))


def snapshot_host_manifest(
    cwd: str | Path,
    sync_dot_env: bool = False,
) -> dict[str, tuple[int, int]]:
    root_path = Path(cwd)
    manifest: dict[str, tuple[int, int]] = {}
    for rel in collect_workspace_files(root_path, sync_dot_env=sync_dot_env):
        full = root_path / rel
        try:
            st = os.lstat(full)
        except OSError:
            continue
        manifest[rel] = (st.st_mtime_ns, st.st_size)
    return manifest


def build_tar_gz_for_files(
    cwd: str | Path,
    rel_files: Sequence[str],
    max_mb: int = DEFAULT_MAX_ARCHIVE_MB,
) -> tuple[bytes, int]:
    if not rel_files:
        return b"", 0
    root_path = Path(cwd)
    max_bytes = max_mb * 1024 * 1024
    buf = io.BytesIO()
    total_raw = 0
    archived = 0
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel in rel_files:
            full = root_path / rel
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not (os.path.isfile(full) or os.path.islink(full)):
                continue
            if os.path.isfile(full) and not os.path.islink(full):
                total_raw += st.st_size
                if total_raw > max_bytes * 4:
                    raise RuntimeError(
                        f"Workspace uncompressed size exceeds safety cap ({max_mb * 4} MiB)."
                        " Raise maxArchiveMb or add large directories to .gitignore."
                    )
            tar.add(full, arcname=rel, recursive=False)
            archived += 1
    if archived == 0:
        return b"", 0
    data = buf.getvalue()
    if len(data) > max_bytes:
        raise RuntimeError(
            f"Workspace archive is {len(data) / (1024 * 1024):.1f} MiB, exceeding"
            f" maxArchiveMb={max_mb}. Add large files to .gitignore or raise maxArchiveMb."
        )
    return data, archived


def build_workspace_tar_gz(
    cwd: str | Path,
    max_mb: int = DEFAULT_MAX_ARCHIVE_MB,
    sync_dot_env: bool = False,
) -> tuple[bytes, int]:
    """Archive all non-ignored, non-secret workspace files into a gzipped tar buffer."""
    rel_files = collect_workspace_files(cwd, sync_dot_env=sync_dot_env)
    return build_tar_gz_for_files(cwd, rel_files, max_mb=max_mb)


def _record_ancestor_dirs(norm_posix: str, archive_dirs: set[str], include_self: bool = False) -> None:
    parts = PurePosixPath(norm_posix).parts
    limit = len(parts) if include_self else len(parts) - 1
    for idx in range(1, limit + 1):
        archive_dirs.add("/".join(parts[:idx]))


def _validate_symlink_target(
    root_real: str,
    target: Path,
    rel: str,
    linkname: str,
    archive_dirs: set[str],
) -> None:
    if not isinstance(linkname, str) or not linkname or "\0" in linkname or "\\" in linkname:
        raise RuntimeError(f"Unsafe symlink target rejected: {rel!r} -> {linkname!r}")
    if linkname.endswith(("/", "/.", "/..")) or linkname in (".", ".."):
        raise RuntimeError(f"Symlink target resolves to a directory: {rel!r} -> {linkname!r}")

    joined = os.path.join(str(target.parent), linkname)
    cand = os.path.normpath(joined)
    resolved = os.path.realpath(joined)

    if cand == root_real or not cand.startswith(root_real + os.sep):
        raise RuntimeError(
            f"Symlink target escapes workspace root or targets root directory: "
            f"{rel!r} -> {linkname!r}"
        )
    if resolved == root_real or not resolved.startswith(root_real + os.sep):
        raise RuntimeError(
            f"Symlink target escapes workspace root or targets root directory: "
            f"{rel!r} -> {linkname!r}"
        )

    cand_rel = Path(os.path.relpath(cand, root_real))
    res_rel = Path(os.path.relpath(resolved, root_real))
    if (
        ".." in cand_rel.parts
        or _has_git_segment(cand_rel.parts)
        or ".." in res_rel.parts
        or _has_git_segment(res_rel.parts)
    ):
        raise RuntimeError(f"Symlink target enters forbidden path: {rel!r} -> {linkname!r}")

    cand_posix = cand_rel.as_posix()
    res_posix = res_rel.as_posix()
    if (
        os.path.isdir(resolved)
        or os.path.isdir(cand)
        or cand_posix in archive_dirs
        or res_posix in archive_dirs
    ):
        raise RuntimeError(f"Symlink target resolves to a directory: {rel!r} -> {linkname!r}")


def apply_sync_back(
    cwd: str | Path,
    changes_tar_gz: bytes,
    deleted_paths: Sequence[str] | bytes,
    sync_dot_env: bool = False,
) -> tuple[list[str], list[str]]:
    """Safely apply remote workspace tarball changes and deletions back to cwd."""
    root_real = os.path.realpath(cwd)
    changed_list: list[str] = []
    deleted_list: list[str] = []

    if isinstance(deleted_paths, bytes):
        parsed_deleted = [
            raw.decode("utf-8", errors="surrogateescape")
            for raw in deleted_paths.split(b"\0")
            if raw
        ]
    else:
        parsed_deleted = list(deleted_paths)

    # Pre-validate all deletions and tar entries before mutating host files.
    validated_deletes: list[str] = []
    for rel in parsed_deleted:
        if not rel:
            continue
        validate_safe_relpath(root_real, rel)
        if is_secret_relpath(rel, sync_dot_env=sync_dot_env):
            continue
        validated_deletes.append(rel)

    validated_members: list[tuple[str, tarfile.TarInfo]] = []
    archive_dirs: set[str] = set()
    with contextlib.ExitStack() as stack:
        tar_obj: tarfile.TarFile | None = None
        if changes_tar_gz:
            tar_obj = stack.enter_context(
                tarfile.open(fileobj=io.BytesIO(changes_tar_gz), mode="r:gz")
            )
            parsed_entries: list[tuple[str, str, tarfile.TarInfo, Path]] = []
            seen_symlinks: set[str] = set()
            archive_symlinks: set[str] = set()

            for member in tar_obj.getmembers():
                rel = member.name
                while rel.startswith("./"):
                    rel = rel[2:]
                if member.isdir():
                    rel_dir = rel.rstrip("/")
                    if not rel_dir or rel_dir == ".":
                        continue
                    validate_safe_relpath(root_real, rel_dir)
                    norm_dir = posixpath.normpath(rel_dir)
                    parts = PurePosixPath(norm_dir).parts
                    for idx in range(1, len(parts) + 1):
                        if "/".join(parts[:idx]) in seen_symlinks:
                            raise RuntimeError(
                                f"Sync archive directory traverses symlink member: {rel!r}"
                            )
                    _record_ancestor_dirs(norm_dir, archive_dirs, include_self=True)
                    continue
                if not rel or rel == ".":
                    continue
                target = validate_safe_relpath(root_real, rel)
                if is_secret_relpath(rel, sync_dot_env=sync_dot_env):
                    continue
                norm = posixpath.normpath(rel)
                parts = PurePosixPath(norm).parts
                for idx in range(1, len(parts)):
                    if "/".join(parts[:idx]) in seen_symlinks:
                        raise RuntimeError(
                            f"Sync archive path traverses earlier symlink member: {rel!r}"
                        )
                _record_ancestor_dirs(norm, archive_dirs, include_self=False)
                if member.issym():
                    seen_symlinks.add(norm)
                    archive_symlinks.add(norm)
                elif not member.isfile():
                    raise RuntimeError(
                        f"Unsupported tar entry type in sync archive: {rel!r}"
                    )
                parsed_entries.append((rel, norm, member, target))

            for rel, norm, member, target in parsed_entries:
                parts = PurePosixPath(norm).parts
                for idx in range(1, len(parts)):
                    if "/".join(parts[:idx]) in archive_symlinks:
                        raise RuntimeError(
                            f"Sync archive path traverses symlink member: {rel!r}"
                        )
                if member.issym():
                    if norm in archive_dirs:
                        raise RuntimeError(
                            f"Sync archive symlink collides with directory path: {rel!r}"
                        )
                    _validate_symlink_target(
                        root_real, target, rel, member.linkname, archive_dirs
                    )
                validated_members.append((rel, member))

        for rel in validated_deletes:
            live_target = validate_safe_relpath(root_real, rel)
            if os.path.lexists(live_target) and not (
                live_target.is_dir() and not live_target.is_symlink()
            ):
                os.unlink(live_target)
                deleted_list.append(rel)

        if tar_obj is not None:
            for rel, member in validated_members:
                if member.issym():
                    live_target = validate_safe_relpath(root_real, rel)
                    _validate_symlink_target(
                        root_real, live_target, rel, member.linkname, archive_dirs
                    )
                    live_target.parent.mkdir(parents=True, exist_ok=True)
                    live_target = validate_safe_relpath(root_real, rel)
                    _validate_symlink_target(
                        root_real, live_target, rel, member.linkname, archive_dirs
                    )
                    if os.path.lexists(live_target):
                        if live_target.is_dir() and not live_target.is_symlink():
                            raise RuntimeError(
                                f"Refusing to replace directory with symlink: {rel!r}"
                            )
                        os.unlink(live_target)
                    os.symlink(member.linkname, live_target)
                    changed_list.append(rel)
                elif member.isfile():
                    extracted = tar_obj.extractfile(member)
                    if extracted is None:
                        continue
                    live_target = validate_safe_relpath(root_real, rel)
                    live_target.parent.mkdir(parents=True, exist_ok=True)
                    live_target = validate_safe_relpath(root_real, rel)
                    if live_target.is_dir() and not live_target.is_symlink():
                        raise RuntimeError(
                            f"Refusing to overwrite directory with file: {rel!r}"
                        )
                    fd, tmp_path = tempfile.mkstemp(
                        prefix=".pi-sync-",
                        suffix=".tmp",
                        dir=str(live_target.parent),
                    )
                    try:
                        with os.fdopen(fd, "wb") as out_f:
                            shutil.copyfileobj(extracted, out_f)
                        os.chmod(tmp_path, member.mode & 0o777)
                        os.replace(tmp_path, live_target)
                    except BaseException:
                        with contextlib.suppress(OSError):
                            os.unlink(tmp_path)
                        raise
                    changed_list.append(rel)

    return changed_list, deleted_list


def sanitize_exec_env(extra_env: Mapping[str, Any] | None) -> dict[str, str]:
    """Forward only explicitly allowlisted non-secret PI_* env variables into sandbox commands."""
    if not isinstance(extra_env, Mapping):
        return {}
    safe: dict[str, str] = {}
    for k, v in extra_env.items():
        if isinstance(k, str) and k in SAFE_EXEC_ENV_KEYS and v is not None:
            safe[k] = str(v)
    return safe


def run_doctor_checks(
    cwd: str | Path | None = None,
    require_cloud_provider: bool = False,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Collect structured diagnostics for bridge/worker --doctor [--json]."""
    env_map = os.environ if env is None else env
    agent_dir = resolve_pi_agent_dir(env_map)
    pi_version = detect_pi_version(agent_dir=agent_dir, env=env_map)

    modal_sdk: dict[str, Any] = {"ok": False, "version": None, "error": None}
    try:
        import modal

        modal_sdk["ok"] = True
        modal_sdk["version"] = str(getattr(modal, "__version__", "installed"))
    except Exception as exc:  # noqa: BLE001 — third-party SDK import may raise arbitrary errors
        modal_sdk["error"] = str(exc)

    auth_ok, auth_source, auth_error = check_modal_auth(env=env_map, home=home)
    modal_auth: dict[str, Any] = {
        "ok": auth_ok,
        "source": auth_source,
        "error": auth_error,
    }

    cloud_provider: dict[str, Any] = {
        "ok": False,
        "provider": None,
        "model": None,
        "availableProviders": [],
        "warning": None,
    }
    try:
        cfg = resolve_pi_cloud_config(cwd=cwd, agent_dir=agent_dir, env=env_map)
        cloud_provider["ok"] = True
        cloud_provider["provider"] = cfg["provider"]
        cloud_provider["model"] = cfg["model"]
        cloud_provider["availableProviders"] = list(cfg["available_providers"])
        cloud_provider["warning"] = cfg.get("warning")
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        cloud_provider["warning"] = str(exc)

    overall_ok = bool(modal_sdk["ok"] and modal_auth["ok"])
    if require_cloud_provider:
        overall_ok = overall_ok and bool(cloud_provider["ok"])

    return {
        "ok": overall_ok,
        "python": sys.executable,
        "piVersion": pi_version,
        "modalSdk": modal_sdk,
        "modalAuth": modal_auth,
        "cloudProvider": cloud_provider,
    }


def format_doctor_text(report: Mapping[str, Any], prog: str) -> str:
    sdk = report["modalSdk"]
    auth = report["modalAuth"]
    cloud = report["cloudProvider"]
    lines = [
        f"{prog}: {VERSION}",
        f"python: {sys.version.split()[0]} ({report['python']})",
        f"pi-version: {report['piVersion']}",
        f"modal-sdk: {'OK (' + str(sdk['version']) + ')' if sdk['ok'] else 'ERROR (' + str(sdk['error']) + ')'}",
        f"modal-auth: {'OK (' + str(auth['source']) + ')' if auth['ok'] else 'MISSING (' + str(auth['error']) + ')'}",
    ]
    if cloud["ok"]:
        lines.append(f"cloud-provider: {cloud['provider']} / {cloud['model']}")
        if cloud.get("availableProviders"):
            lines.append(f"available-providers: {', '.join(cloud['availableProviders'])}")
    else:
        lines.append(f"cloud-provider: NOT CONFIGURED ({cloud.get('warning') or 'none'})")
    if cloud.get("warning") and cloud["ok"]:
        lines.append(f"warning: {cloud['warning']}")
    return "\n".join(lines)
