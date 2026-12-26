"""Synthetic model base with the cancellation support the runtime requires."""
from app.inference.engine import InferenceEngine


class CancellableEngine(InferenceEngine):
    """ProviderTurn refuses a provider that cannot receive and forward cancellation."""

    def set_request_cancellation(self, token=None):
        self.cancellation = token

    def cancel_current_request(self):
        pass
