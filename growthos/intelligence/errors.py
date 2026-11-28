"""Safe, typed errors for the marketing engine (never include credentials)."""


class IntelligenceError(Exception):
    code = "intelligence_error"

    def __init__(self, message: str, *, retryable: bool = False, cost_micros: int = 0):
        super().__init__(message)
        self.retryable = retryable
        self.cost_micros = cost_micros


class IntegrationUnavailable(IntelligenceError):
    code = "integration_unavailable"


class BudgetExceeded(IntelligenceError):
    code = "budget_exceeded"


class UnsafeSource(IntelligenceError):
    code = "unsafe_source"


class SourceUnavailable(IntelligenceError):
    code = "source_unavailable"


class GenerationFailed(IntelligenceError):
    code = "generation_failed"


class InvalidArtifact(IntelligenceError):
    code = "invalid_artifact"
