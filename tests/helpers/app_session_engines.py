"""Session engines that the route tests' app helper opened and nobody has closed yet."""

from sqlalchemy import Engine

APP_SESSION_ENGINES: list[Engine] = []


def close_app_session_engines() -> None:
    """Close the engines and let go of them; a kept engine keeps its whole app in memory."""
    while APP_SESSION_ENGINES:
        APP_SESSION_ENGINES.pop().dispose()
