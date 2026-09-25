from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool


def reset_db(uri):
    if not uri or uri.startswith('sqlite'):
        return
    eng = create_engine(uri, poolclass=NullPool)
    with eng.begin() as conn:
        conn.execute(text('DROP SCHEMA public CASCADE'))
        conn.execute(text('CREATE SCHEMA public'))
    eng.dispose()


def dispose(app):
    from jsonkeeper.models import db
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
