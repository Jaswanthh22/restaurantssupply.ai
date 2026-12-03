"""Exception types. Provider errors tell the gateway whether a retry makes sense."""


class DealDeskError(Exception):
    pass


class AuthenticationError(DealDeskError):
    pass


class AuthorizationError(DealDeskError):
    pass


class NotFound(DealDeskError):
    pass


class ProviderError(DealDeskError):
    retryable = True


class ProviderTimeout(ProviderError):
    pass


class ProviderOutage(ProviderError):
    pass


class RateLimited(ProviderError):
    def __init__(self, msg: str = "rate limited", retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


class ProviderAuthError(ProviderError):
    retryable = False  # invalid credentials: retrying cannot help, go to the fallback


class ProviderBadRequest(ProviderError):
    retryable = False


class AllProvidersFailed(DealDeskError):
    def __init__(self, attempts: list[dict]):
        super().__init__("all providers failed")
        self.attempts = attempts


class BudgetExceeded(DealDeskError):
    pass


class DuplicateOrder(DealDeskError):
    pass


class TooManyRequests(DealDeskError):
    pass


class RuleViolation(DealDeskError):
    pass
