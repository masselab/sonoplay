from typing import Protocol, runtime_checkable


@runtime_checkable
class DatagramTransportLike(Protocol):
    def sendto(self, data: bytes, addr: tuple[str, int]) -> None: ...

    def close(self) -> None: ...
