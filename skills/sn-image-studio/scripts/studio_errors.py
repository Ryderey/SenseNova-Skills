"""Stable error codes for localizing Studio messages in the browser."""


class StudioError(ValueError):
    def __init__(self, code, message, **params):
        text = message
        if params:
            try:
                text = message.format(**params)
            except (KeyError, ValueError, IndexError):
                text = message
        super().__init__(text)
        self.code = code
        self.params = params

    def payload(self):
        return {"error": str(self), "error_code": self.code, "error_params": self.params}
