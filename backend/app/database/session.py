from sqlalchemy import Engine, create_engine


def create_database_engine(url: str) -> Engine:
    return create_engine(url, pool_pre_ping=True, hide_parameters=True)
