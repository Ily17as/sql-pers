"""Host attribution for the v11 feedback interpreter."""


class AttributedClient:
    """Change ledger attribution only; model messages/settings stay untouched."""
    def __init__(self, client, method):
        self.client, self.method = client, method

    def __getattr__(self, name):
        return getattr(self.client, name)

    def complete(self, messages, *, method, phase, metadata=None):
        return self.client.complete(messages, method=self.method, phase=phase, metadata=metadata)
