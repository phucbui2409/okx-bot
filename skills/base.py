from abc import ABC, abstractmethod

from core.okx_client import OKXClient


class BaseSkill(ABC):
    """Base interface so future skills can be plugged in cleanly."""

    name: str

    def __init__(self, client: OKXClient) -> None:
        self.client = client

    @abstractmethod
    def run(self) -> None:
        raise NotImplementedError
