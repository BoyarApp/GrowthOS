class DomainError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, details: dict | None = None):
        self.code, self.message, self.status = code, message, status
        self.details = details or {}
        super().__init__(message)

    def as_dict(self):
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}
