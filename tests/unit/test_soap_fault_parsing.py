from sonoplay.dlna.xml import parse_xml, text

SAMSUNG_SET_AV_TRANSPORT_URI_UPNP_CONTROL_NAMESPACE_FAULT = """<?xml version="1.0"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"
            s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
<s:Body>
<s:Fault>
<faultcode>s:Client</faultcode>
<faultstring>UPnPError</faultstring>
<detail>
<UPnPError xmlns="urn:schemas-upnp-org:control-1-0">
<errorCode>716</errorCode>
<errorDescription>Resource Not Found</errorDescription>
</UPnPError>
</detail>
</s:Fault>
</s:Body>
</s:Envelope>"""


def test_soap_fault_upnp_error_code_is_reachable_with_control_namespace_stripped():
    info = parse_xml(SAMSUNG_SET_AV_TRANSPORT_URI_UPNP_CONTROL_NAMESPACE_FAULT)
    assert text(info, "Envelope", "Body", "Fault", "detail", "UPnPError", "errorCode") == "716"


def test_soap_fault_upnp_error_description_is_parsed():
    info = parse_xml(SAMSUNG_SET_AV_TRANSPORT_URI_UPNP_CONTROL_NAMESPACE_FAULT)
    assert text(info, "Envelope", "Body", "Fault", "detail", "UPnPError", "errorDescription") == "Resource Not Found"
