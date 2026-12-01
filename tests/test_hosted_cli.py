import pytest

from qlar_email_gateway.hosted import cli

ENV_KEYS = (
    "QLAR_BASE_URL",
    "QLAR_WORKER_API_KEY",
    "KEY_VAULT_URI",
    "STATE_DIR",
    "LOG_LEVEL",
    "PORT",
    "WEBSITES_PORT",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("missing", ["QLAR_BASE_URL", "QLAR_WORKER_API_KEY"])
def test_missing_required_env_fails_fast_naming_the_key(monkeypatch, capsys, missing):
    values = {
        "QLAR_BASE_URL": "https://q/api/email-gateway",
        "QLAR_WORKER_API_KEY": "k",
        "KEY_VAULT_URI": "https://vault",
    }
    for key, value in values.items():
        if key != missing:
            monkeypatch.setenv(key, value)

    assert cli.main() == 1

    assert missing in capsys.readouterr().err


def test_plain_http_base_url_is_refused(monkeypatch, capsys):
    monkeypatch.setenv("QLAR_BASE_URL", "http://q.example.com/api")
    monkeypatch.setenv("QLAR_WORKER_API_KEY", "k")
    monkeypatch.setenv("KEY_VAULT_URI", "https://vault")

    assert cli.main() == 1
    assert "https" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "false", "0", "no"])
def test_plain_http_is_refused_without_an_explicit_opt_in(monkeypatch, capsys, value):
    monkeypatch.setenv("QLAR_BASE_URL", "http://messenger-be:8104/api/email-gateway")
    monkeypatch.setenv("QLAR_WORKER_API_KEY", "k")
    monkeypatch.setenv("QLAR_ALLOW_PLAIN_HTTP", value)

    assert cli.main() == 1
    assert "QLAR_ALLOW_PLAIN_HTTP" in capsys.readouterr().err


def test_plain_http_runs_with_the_opt_in(monkeypatch, tmp_path):
    configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("QLAR_BASE_URL", "http://messenger-be:8104/api/email-gateway")
    monkeypatch.setenv("QLAR_ALLOW_PLAIN_HTTP", "true")
    FakeController.crash = False

    assert cli.main() == 0
    assert FakeController.last.kwargs["base_url"] == "http://messenger-be:8104/api/email-gateway"


def test_opt_in_never_admits_another_scheme(monkeypatch, capsys):
    monkeypatch.setenv("QLAR_BASE_URL", "ftp://messenger-be/api/email-gateway")
    monkeypatch.setenv("QLAR_WORKER_API_KEY", "k")
    monkeypatch.setenv("QLAR_ALLOW_PLAIN_HTTP", "true")

    assert cli.main() == 1


class FakeController:
    def __init__(self, control, **kwargs):
        self.kwargs = kwargs
        self.stopped = False
        FakeController.last = self

    def run_forever(self):
        if FakeController.crash:
            raise RuntimeError("boom")
        self.stop_requested = True

    def stop(self):
        self.stopped = True

    def is_alive(self):
        return True


def configure_env(monkeypatch, tmp_path):
    monkeypatch.setenv("QLAR_BASE_URL", "https://q/api/email-gateway")
    monkeypatch.setenv("QLAR_WORKER_API_KEY", "k")
    monkeypatch.setenv("KEY_VAULT_URI", "https://vault")
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "HostedController", FakeController)
    monkeypatch.setattr(cli.signal, "signal", lambda *args: None)
    # The real one calls the control plane, which is not there.
    released: list[str] = []
    monkeypatch.setattr(cli.ControlPlaneClient, "release_lease", lambda self: released.append(self.worker_id))
    return released


def test_main_runs_controller_and_exits_zero(monkeypatch, tmp_path):
    configure_env(monkeypatch, tmp_path)
    FakeController.crash = False

    assert cli.main() == 0
    assert FakeController.last.kwargs["vault_uri"] == "https://vault"
    assert FakeController.last.kwargs["state_dir"] == tmp_path


def test_main_exits_one_on_crash(monkeypatch, tmp_path):
    released = configure_env(monkeypatch, tmp_path)
    FakeController.crash = True

    assert cli.main() == 1
    assert len(released) == 1  # another worker may take over at once


def test_the_lease_is_released_only_after_the_worker_stopped(monkeypatch, tmp_path):
    released = configure_env(monkeypatch, tmp_path)
    FakeController.crash = False
    monkeypatch.setattr(FakeController, "run_forever", lambda self: released.append("ran"))

    assert cli.main() == 0
    assert released[0] == "ran" and len(released) == 2


def test_signal_handlers_installed_once_and_stop_the_controller(monkeypatch, tmp_path):
    configure_env(monkeypatch, tmp_path)
    FakeController.crash = False
    installed = {}
    monkeypatch.setattr(cli.signal, "signal", lambda signum, handler: installed.update({signum: handler}))

    cli.main()

    assert set(installed) == {cli.signal.SIGINT, cli.signal.SIGTERM}
    installed[cli.signal.SIGTERM](cli.signal.SIGTERM, None)
    assert FakeController.last.stopped


def test_starts_with_only_the_two_required_variables(monkeypatch, tmp_path):
    configure_env(monkeypatch, tmp_path)
    monkeypatch.delenv("KEY_VAULT_URI")
    FakeController.crash = False

    assert cli.main() == 0
    assert not FakeController.last.kwargs["vault_uri"]


def test_missing_message_names_only_the_two_required_variables(capsys):
    assert cli.main() == 1

    err = capsys.readouterr().err
    assert "missing required environment: QLAR_BASE_URL, QLAR_WORKER_API_KEY" in err
    assert "KEY_VAULT_URI" not in err.split("Set")[0]


def test_no_listener_without_a_port_variable(monkeypatch, tmp_path):
    configure_env(monkeypatch, tmp_path)
    FakeController.crash = False
    started = []
    monkeypatch.setattr(cli, "start_health_server", lambda port: started.append(port))

    assert cli.main() == 0
    assert started == []


def test_listener_starts_on_the_host_port_and_stops_with_the_worker(monkeypatch, tmp_path):
    configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("WEBSITES_PORT", "8080")
    FakeController.crash = False
    events = []

    class FakeServer:
        def shutdown(self):
            events.append("shutdown")

    monkeypatch.setattr(
        cli,
        "start_health_server",
        lambda port, alive: events.extend([port, alive()]) or FakeServer(),
    )

    assert cli.main() == 0
    assert events == [8080, True, "shutdown"]


def test_listener_is_stopped_even_when_the_worker_crashes(monkeypatch, tmp_path):
    configure_env(monkeypatch, tmp_path)
    monkeypatch.setenv("PORT", "80")
    FakeController.crash = True
    events = []

    class FakeServer:
        def shutdown(self):
            events.append("shutdown")

    monkeypatch.setattr(cli, "start_health_server", lambda port, alive: FakeServer())

    assert cli.main() == 1
    assert events == ["shutdown"]
