from __future__ import annotations

import os
from pathlib import Path

CREDENTIAL_ENV_VARS = (
    "MODAL_TOKEN_ID",
    "MODAL_TOKEN_SECRET",
    "MODAL_OAUTH_REFRESH_TOKEN",
    "MODAL_OAUTH_CLIENT_ID",
    "MODAL_OAUTH_CLIENT_SECRET",
    "MODAL_OAUTH_JWT_KEY",
)
TRANSPORT_ENV_VARS = (
    "MODAL_ENVIRONMENT",
    "MODAL_SERVER_URL",
    "MODAL_STREAMS_URL",
    "MODAL_OVERRIDE_HEADERS",
    "MODAL_DISABLE_API_PROXY",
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
