class FakeLLM:
    """Stands in for LLMClient. `handler(prompt, schema)` returns the parsed object."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str]] = []

    def ask(self, prompt, schema, step):
        self.calls.append((step, prompt))
        return self.handler(prompt, schema)
