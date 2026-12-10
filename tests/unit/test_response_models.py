from fastapi.encoders import jsonable_encoder

from sonoplay.core.ids import PinId
from sonoplay.web.schemas import LinkStatusResponse


def test_link_status_omits_absent_fields() -> None:
    assert jsonable_encoder(LinkStatusResponse(status="linked", message="ok")) == {"status": "linked", "message": "ok"}
    assert jsonable_encoder(LinkStatusResponse(status="unlinked", pin="ABCD", pin_id=PinId("42"))) == {
        "status": "unlinked",
        "pin": "ABCD",
        "pin_id": "42",
    }
