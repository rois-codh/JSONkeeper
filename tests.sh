#! /bin/sh

# JSON-LD contexts needed by the test suite are served offline from
# jsonkeeper/contexts/ (see tests/offline_loader.py) -- no network access is
# required to run these tests.
#
# Note: test.py and test_iiif.py both run through `python -m pytest`. In
# principle importing test.py as a top-level module named `test` under
# pytest could collide with the Python 3.9 stdlib `test` package, but in
# practice (pytest 8.3.5 on Python 3.9.25, rootdir-relative import mode)
# pytest's own sys.path handling makes the local test.py take precedence
# and no collision occurs -- verified when this file was written. If a
# future pytest/Python combination does collide, run test.py through
# `$PY test.py` (unittest) instead and test_iiif.py through
# `$PY -m pytest -q test_iiif.py`.

set -e
PY=${PY:-python3}
JK_ID_REWRITE=0 JK_AS_SERVE=0 $PY -m pytest -q test.py test_iiif.py test_security.py
JK_ID_REWRITE=1 JK_AS_SERVE=0 $PY -m pytest -q test.py test_iiif.py test_security.py
JK_ID_REWRITE=1 JK_AS_SERVE=1 $PY -m pytest -q test.py test_iiif.py test_security.py
