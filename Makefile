# Fresh clone to numbers. Needs Python 3.11, uv, and Postgres 16 + pgvector (docker compose up -d db, or your own).
PY := .venv/bin/python
export UA_PG_ADMIN ?= postgresql://postgres:postgres@localhost:5432/postgres
export UA_PG_HOST ?= localhost
export UA_ROLE_PASSWORD ?= local-dev-only

.PHONY: all venv setup test evals crash load kb serve clean
all: venv            ## setup, tests, replayed evals, a short crash test
	$(PY) -m unattended.cli all
venv:
	test -x $(PY) || (uv venv --python 3.11 && uv pip install -e '.[dev]')
setup test evals kb serve: venv
	$(PY) -m unattended.cli $@
crash: venv
	$(PY) -m unattended.cli crash
load: venv
	$(PY) -m evals.load --json results/load.json
clean:
	rm -rf runs spans
