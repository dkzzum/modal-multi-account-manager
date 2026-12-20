from __future__ import annotations

import os
from pathlib import Path

# The same fields must be isolated, replaced, recovered and redacted as a group.
AUTH_METHODS = {
    "token": ("token_id", "token_secret"),
    "oauth": ("oauth_refresh_token", "oauth_client_id", "oauth_client_secret", "oauth_jwt_key"),
    "access-token": ("access_token",),
    "oidc": ("oidc_token_file", "oidc_trust_id"),
}
AUTH_CONFIG_KEYS = tuple(key for keys in AUTH_METHODS.values() for key in keys)
CREDENTIAL_ENV_VARS = tuple(f"MODAL_{key.upper()}" for key in AUTH_CONFIG_KEYS)
TRANSPORT_ENV_VARS = (
    "MODAL_ENVIRONMENT",
    "MODAL_SERVER_URL",
    "MODAL_STREAMS_URL",
    "MODAL_OVERRIDE_HEADERS",
    "MODAL_DISABLE_API_PROXY",
    "MODAL_EXTRA_CA_CERT_FILE",
    "MODAL_EXTRA_CA_CERT_DIR",
    "MODAL_IS_REMOTE",
)
TERMINAL_ENV_VARS = (
    "FORCE_COLOR",
    "FORCE_TERMINAL",
    "TTY_COMPATIBLE",
)
RUNTIME_ENV_VARS = (
    "MODAL_TASK_ID",
    "MODAL_WORKER_ID",
    "MODAL_IMAGE_ID",
    "MODAL_SYNC_ENTRYPOINT",
    "MODAL_FUNCTION_RUNTIME",
    "MODAL_FUNCTION_RUNTIME_DEBUG",
    "MODAL_RUNTIME_PERF_RECORD",
    "MODAL_USE_CONTROL_PLANE_SIDECAR_CREATE",
    "MODAL_HEARTBEAT_INTERVAL",
    "MODAL_CUDA_CHECKPOINT_PATH",
    "MODAL_RESTORE_STATE_PATH",
    "MODAL_SNAPSHOT_DEBUG",
)
ISOLATION_ENV_VARS = TRANSPORT_ENV_VARS + RUNTIME_ENV_VARS + TERMINAL_ENV_VARS


def isolated_environment(profile: str, config_path: Path | str, *, keep_credential_env: bool = False) -> dict[str, str]:
    """Environment that pins one Modal profile for a subprocess and drops inherited overrides."""

    env = os.environ.copy()
    env["MODAL_PROFILE"] = profile
    env["MODAL_CONFIG_PATH"] = str(config_path)
    for name in ISOLATION_ENV_VARS:
        env.pop(name, None)
    if not keep_credential_env:
        for name in CREDENTIAL_ENV_VARS:
            env.pop(name, None)
    return env
