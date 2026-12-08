
class MultipleObjectsReturned(Exception):
    pass


class DoesNotExist(Exception):
    pass


class TaskBusy(Exception):
    """A task another run still holds; the job waits for it and retries."""

    def __init__(self, task):
        self.task = task or {}
        super().__init__(
            "Task %s is still %s"
            % (self.task.get("task_id") or "?", self.task.get("status") or "running")
        )


class RequestError(Exception):
    """A gateway call failed. *status_code* is the HTTP status, or 0."""

    def __init__(self, message, status_code=0, retry_after=None):
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.retry_after = retry_after
