from recruitment.core.errors import ProviderError


class FakeScanner:
    def scan(self, content: bytes) -> None:
        if b"EICAR" in content:
            raise ProviderError("UNSAFE_FILE")
