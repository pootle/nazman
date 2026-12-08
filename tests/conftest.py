import os
import tempfile
import contextlib
import pytest
from unittest.mock import patch, AsyncMock, MagicMock
from fastapi.testclient import TestClient

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from nazman.config import Settings, get_settings

module_conf = tempfile.mkdtemp(prefix="nazman-test-")
open(os.path.join(module_conf, "nazman.conf"), "a", encoding="utf-8").close()
Settings.model_config = {**Settings.model_config, "env_file": os.path.join(module_conf, "nazman.conf")}

from nazman.database import Base, get_db, get_db_context
from nazman.main import app
from nazman.auth import get_current_user
from nazman import wiring


@contextlib.contextmanager
def override_manager(provider):
    """Replace a wired manager/service for the duration of a test block.

    Mirrors the old ``patch("nazman.api.<router>.<manager>")`` idiom under the
    DI seam: yields a MagicMock installed as the dependency's value.
    """
    mock = MagicMock()
    app.dependency_overrides[provider] = lambda: mock
    try:
        yield mock
    finally:
        app.dependency_overrides.pop(provider, None)


@pytest.fixture(autouse=True)
def fresh_container():
    """Rebuild the object graph for every test; nothing leaks across tests.

    Managers are plain classes constructed by the wiring container, so state
    that previously leaked via module-level singletons (scheduler flag,
    pending backup declares) is simply fresh each test.
    """
    wiring.reset_container()
    yield
    container = wiring._container
    if container is not None:
        # Stop an actually-started scheduler so its thread cannot outlive the test.
        try:
            if container.scheduler.scheduler.running:
                container.scheduler.scheduler.shutdown(wait=False)
        except Exception:
            pass
    wiring.reset_container()


@pytest.fixture(autouse=True)
def override_settings():
    """Override settings to use temp dirs and disable auth.

    The conf file is redirected into the temp dir too. Modules that do
    ``from ..config import get_settings`` bypass the patches below, so without
    this a host ``/etc/nazman/nazman.conf`` written by a live install would
    decide what the tests see - and ``set_setting`` would persist test writes
    to the host.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch.object(
            Settings, "model_config",
            {**Settings.model_config, "env_file": os.path.join(tmpdir, "nazman.conf")},
        ):
            settings = Settings(
                database_path=os.path.join(tmpdir, "test.db"),
                logging_file=os.path.join(tmpdir, "test.log"),
                auth_enabled=False,
                command_log_path=os.path.join(tmpdir, "command_log.db"),
            )
            with patch("nazman.config.get_settings", return_value=settings):
                with patch("nazman.database.get_settings", return_value=settings):
                    # Rebuild the cached instance the direct importers hold,
                    # now that Settings reads the temp conf instead of /etc.
                    get_settings.cache_clear()
                    try:
                        yield settings
                    finally:
                        get_settings.cache_clear()


@pytest.fixture()
def db_engine(override_settings):
    """Create a fresh in-memory SQLite database for each test."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    yield engine
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture()
def db_session(db_engine):
    """Create a database session for testing."""
    TestSession = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=db_engine)
    session = TestSession()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def client(db_engine, override_settings):
    """Create a test client with overridden database and settings."""
    TestSession = sessionmaker(autocommit=False, autoflush=False, bind=db_engine)

    def override_get_db():
        session = TestSession()
        try:
            yield session
        finally:
            session.close()

    def override_get_db_context():
        session = TestSession()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
    override_get_db_context = contextlib.contextmanager(override_get_db_context)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: {"username": "admin", "authenticated": True}

    with patch("nazman.database.engine", db_engine), \
         patch("nazman.database.SessionLocal", TestSession), \
         patch("nazman.database.get_db_context", override_get_db_context), \
         patch("nazman.managers.scheduler.SchedulerManager.start", new_callable=AsyncMock), \
         patch("nazman.managers.scheduler.SchedulerManager.stop", new_callable=AsyncMock), \
         patch("nazman.managers.disk_watch_manager.DiskWatchManager.start", new_callable=AsyncMock), \
         patch("nazman.managers.disk_watch_manager.DiskWatchManager.stop", new_callable=AsyncMock):
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c

    app.dependency_overrides.clear()


def mock_run_command(return_stdout="", return_stderr="", return_code=0):
    """Helper to create a mock for run_command."""
    async def _mock(cmd, timeout=300, check=True, capture_output=True, **kwargs):
        return (return_stdout, return_stderr, return_code)
    return _mock


def mock_run_zpool(return_stdout="", return_stderr="", return_code=0):
    """Helper to create a mock for run_zpool."""
    async def _mock(*args, **kwargs):
        return (return_stdout, return_stderr, return_code)
    return _mock


def mock_run_zfs(return_stdout="", return_stderr="", return_code=0):
    """Helper to create a mock for run_zfs."""
    async def _mock(*args, **kwargs):
        return (return_stdout, return_stderr, return_code)
    return _mock
