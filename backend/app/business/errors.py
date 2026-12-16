"""Errors raised by commercial control-plane services."""


class BusinessError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class EmailNotConfigured(Exception):
    """No transactional email provider is configured."""
