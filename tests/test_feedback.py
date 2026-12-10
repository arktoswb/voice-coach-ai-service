from fastapi.testclient import TestClient

from app.core.config import REPO_ROOT, AppConfig
from app.models import ContactMessage, FeatureRequest, User
from app.services.telemetry.store import TelemetryStore
from tests.fakes import load_module


def _login(client: TestClient, headers: dict[str, str], name: str) -> dict[str, str]:
    response = client.post("/users", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return {**headers, "Authorization": f"Bearer {response.json()['token']}"}


def test_integration_script(client: TestClient, config: AppConfig) -> None:
    script = load_module(REPO_ROOT / "scripts" / "integration_tests" / "feedback.py")
    script.run(client, config)


def test_rows_are_saved_stripped_and_with_their_user(
    client: TestClient, headers: dict[str, str]
) -> None:
    client.post(
        "/contact-messages", json={"message": " Hi ", "name": " "}, headers=headers
    )
    auth = _login(client, headers, "Anna")
    client.post("/contact-messages", json={"message": "Me again"}, headers=auth)
    client.post("/feature-requests", json={"message": " Timers "}, headers=auth)
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        contacts = db.query(ContactMessage).order_by(ContactMessage.id).all()
        assert [(c.user_id, c.name, c.message) for c in contacts] == [
            (None, None, "Hi"),
            (1, None, "Me again"),
        ]
        [request] = db.query(FeatureRequest).all()
        assert (request.user_id, request.message) == (1, "Timers")

        db.delete(db.get(User, 1))
        db.commit()
        db.expire_all()
        assert db.query(ContactMessage).count() == 2
        assert db.query(FeatureRequest).one().user_id is None


def test_message_limit_comes_from_config(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    auth = _login(client, headers, "Anna")
    limit = config.feedback.feature_request.message_max_length
    ok = client.post("/feature-requests", json={"message": "x" * limit}, headers=auth)
    assert ok.status_code == 201
    response = client.post(
        "/feature-requests", json={"message": "x" * (limit + 1)}, headers=auth
    )
    assert response.status_code == 422
    assert response.json()["error"]["max_length"] == limit


def test_contact_with_a_bad_token_is_refused(
    client: TestClient, headers: dict[str, str]
) -> None:
    bad = {**headers, "Authorization": "Bearer 999"}
    response = client.post("/contact-messages", json={"message": "Hi"}, headers=bad)
    assert response.status_code == 401


def test_events(
    client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    client.post("/contact-messages", json={"message": "Hi"}, headers=headers)
    auth = _login(client, headers, "Anna")
    client.post("/feature-requests", json={"message": "Timers"}, headers=auth)
    records = [r for r in telemetry_store.read() if r.event.endswith("_submitted")]
    assert [(r.event, r.user_id, r.event_data) for r in records] == [
        (
            "contact_message_submitted",
            None,
            {"contact_message_id": "1", "message": "Hi"},
        ),
        (
            "feature_request_submitted",
            "1",
            {"feature_request_id": "1", "message": "Timers"},
        ),
    ]
