import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base, get_db
from app.main import app
from app.models.url import URL  # noqa: F401 - registers URL table on Base.metadata


@pytest.fixture()
def testing_session_factory(tmp_path):
    test_db_url = f"sqlite:///{tmp_path / 'test.db'}"
    test_engine = create_engine(
        test_db_url,
        connect_args={"check_same_thread": False},
    )
    TestingSessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine
    )

    Base.metadata.create_all(bind=test_engine)
    yield TestingSessionLocal
    test_engine.dispose()


@pytest.fixture()
def db_session(testing_session_factory):
    with testing_session_factory() as db:
        yield db


@pytest.fixture()
def client(testing_session_factory):
    def override_get_db():
        db = testing_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()
