
class MultipleObjectsReturned(Exception):
    pass


class DoesNotExist(Exception):
    pass


class RequestError(Exception):
    """A gateway call failed. *status_code* is the HTTP status, or 0."""

    def __init__(self, message, status_code=0):
        super().__init__(message)
        self.status_code = int(status_code or 0)
