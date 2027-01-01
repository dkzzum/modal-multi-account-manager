class AccountManagerError(Exception):
    """Base class for expected modal-multi-account-manager failures."""


class ConfigError(AccountManagerError):
    """Modal configuration is missing, invalid, or unsafe to mutate."""


class StoreError(AccountManagerError):
    """Account store operation failed."""


class CryptoError(AccountManagerError):
    """Encrypted payload or encryption key is invalid."""


class ExternalCommandError(AccountManagerError):
    """A child process failed."""

    def __init__(self, message: str, *, exit_code: int = 2):
        super().__init__(message)
        self.exit_code = exit_code
