from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from sonoplay.core.ids import ClientId, PlexToken

type NonEmptyStr = Annotated[str, Field(min_length=1)]
type TcpPort = Annotated[int, Field(ge=1, le=65535)]


class PlexProtocol(StrEnum):
    HTTP = "http"
    HTTPS = "https"


class PlexClientInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    protocol: PlexProtocol
    address: str
    port: TcpPort
    machine_id: str


class PlexServer(BaseModel):
    model_config = ConfigDict(frozen=True, validate_by_name=True, validate_by_alias=True)

    protocol: PlexProtocol
    address: NonEmptyStr
    port: TcpPort
    token: Annotated[PlexToken, Field(min_length=1)]
    machine_identifier: Annotated[str, Field(alias="machineIdentifier", min_length=1)]
    client_identifier: Annotated[ClientId | None, Field(alias="clientIdentifier", min_length=1)] = None

    def client_info(self) -> PlexClientInfo:
        return PlexClientInfo(
            protocol=self.protocol, address=self.address, port=self.port, machine_id=self.machine_identifier
        )
