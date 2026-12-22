.PHONY: install test demo docker-up docker-down

install:
	python3 -m venv .venv && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -e ".[dev]"

test:
	.venv/bin/pytest -q

demo:
	.venv/bin/poagent demo --out-dir demo_out --results-dir results --docs-dir docs

docker-up:
	docker compose up -d --build

docker-down:
	docker compose down -v
