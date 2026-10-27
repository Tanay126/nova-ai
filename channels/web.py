"""The web chat channel. Replies go back in the HTTP response, so send() is a no-op."""


class WebChannel:
    name = "web"

    async def send(self, text: str) -> None:
        pass
