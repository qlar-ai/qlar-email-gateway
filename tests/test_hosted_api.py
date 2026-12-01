import json

import httpx
import pytest

from qlar_email_gateway.hosted.api import (
    POLL_TIMEOUT_SECONDS,
    POLL_WAIT_SECONDS,
    ControlPlaneAuthError,
    ControlPlaneClient,
    ControlPlaneRejected,
    ControlPlaneUnreachable,
    CredentialsNotAvailable,
    LeaseHeld,
)


def make_client(handler) -> ControlPlaneClient:
    return ControlPlaneClient(
        "https://q/api/email-gateway", "k3y", transport=httpx.MockTransport(handler)
    )


def test_list_registrations_sends_key_and_returns_array():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.headers["X-Internal-Api-Key"]
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"registrations": [{"gatewayId": "egw_1"}]})

    result = make_client(handler).list_registrations()

    assert seen == {"key": "k3y", "url": "https://q/api/email-gateway/hosted/registrations"}
    assert result == [{"gatewayId": "egw_1"}]


def test_poll_204_is_none():
    client = make_client(lambda request: httpx.Response(204))

    assert client.poll() is None


def test_poll_asks_for_the_full_25_second_long_poll():
    # Contract with Messenger-BE: an explicit wait, so the server never falls back to a short one.
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(204)

    make_client(handler).poll()

    assert seen["url"] == "https://q/api/email-gateway/hosted/poll"
    assert seen["body"] == {"maxWaitSeconds": 25}
    assert POLL_WAIT_SECONDS == 25 and POLL_TIMEOUT_SECONDS > POLL_WAIT_SECONDS


def test_poll_returns_command_object():
    command = {"id": "c1", "type": "test_credentials", "credentials": {"imapHost": "h"}}
    client = make_client(lambda request: httpx.Response(200, json={"command": command}))

    assert client.poll() == command


def test_403_raises_auth_error():
    client = make_client(lambda request: httpx.Response(403, json={"message": "no"}))

    with pytest.raises(ControlPlaneAuthError):
        client.poll()


def test_401_raises_auth_error():
    client = make_client(lambda request: httpx.Response(401))

    with pytest.raises(ControlPlaneAuthError):
        client.list_registrations()


def test_post_result_posts_json_to_control_path():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = request.content
        return httpx.Response(200, json={"accepted": True})

    make_client(handler).post_result("c1", {"ok": True})

    assert seen["url"].endswith("/hosted/control/c1/result")
    assert b'"ok"' in seen["body"]


def test_rekey_returns_enrollment_code():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"enrollmentCode": "CODE"})

    assert make_client(handler).rekey("egw_1") == "CODE"
    assert seen["url"].endswith("/hosted/registrations/egw_1/rekey")


def test_connection_error_raises_unreachable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(ControlPlaneUnreachable):
        make_client(handler).poll()


def test_other_client_errors_raise_rejected_not_raw_httpx():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "gateway not found"})

    with pytest.raises(ControlPlaneRejected) as caught:
        make_client(handler).rekey("egw_x")

    assert caught.value.status == 404


def test_fetch_credentials_gets_raw_json_with_the_worker_key():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.headers["X-Internal-Api-Key"]
        seen["method"] = request.method
        seen["url"] = str(request.url)
        return httpx.Response(200, text='{"password":"s3cret"}')

    text = make_client(handler).fetch_credentials("egw_1")

    assert text == '{"password":"s3cret"}'
    assert seen == {
        "key": "k3y",
        "method": "GET",
        "url": "https://q/api/email-gateway/hosted/registrations/egw_1/credentials",
    }


def test_fetch_credentials_404_is_credentials_not_available():
    client = make_client(lambda request: httpx.Response(404))

    with pytest.raises(CredentialsNotAvailable):
        client.fetch_credentials("egw_1")


@pytest.mark.parametrize("status", [401, 403])
def test_fetch_credentials_auth_failure_stays_fatal(status):
    client = make_client(lambda request: httpx.Response(status))

    with pytest.raises(ControlPlaneAuthError):
        client.fetch_credentials("egw_1")


def test_fetch_credentials_other_4xx_is_rejected():
    client = make_client(lambda request: httpx.Response(400))

    with pytest.raises(ControlPlaneRejected):
        client.fetch_credentials("egw_1")


def test_every_call_names_the_worker_and_two_processes_differ():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["X-Qlar-Worker-Id"])
        return httpx.Response(204 if request.url.path.endswith("/poll") else 200, json={})

    client = make_client(handler)
    client.list_registrations()
    client.poll()

    assert seen == [client.worker_id] * 2
    assert 0 < len(client.worker_id) <= 64
    assert make_client(handler).worker_id != client.worker_id


def test_lease_held_is_its_own_answer_and_another_409_is_not():
    held = make_client(lambda request: httpx.Response(409, json={"reason": "lease_held"}))
    for call in (held.list_registrations, held.poll, lambda: held.rekey("egw_1")):
        with pytest.raises(LeaseHeld):
            call()

    other = make_client(lambda request: httpx.Response(409, text="conflict"))
    with pytest.raises(ControlPlaneRejected):
        other.list_registrations()


@pytest.mark.parametrize("status", [200, 403, 404, 500])
def test_release_lease_never_raises_also_on_a_qlar_without_leases(status):
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(status, json={})

    make_client(handler).release_lease()

    assert paths == ["/api/email-gateway/hosted/lease/release"]
