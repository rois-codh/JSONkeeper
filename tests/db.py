from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool


def reset_db(uri):
    if not uri or uri.startswith('sqlite'):
        return
    name = make_url(uri).database or ''
    if not name.endswith('_test'):
        raise RuntimeError(
            'Refusing to reset database "{}": JK_TEST_DB_URI must name a '
            'dedicated test database ending in "_test", because its public '
            'schema is dropped before every test.'.format(name))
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
