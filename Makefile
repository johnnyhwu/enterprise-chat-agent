.PHONY: setup lint format test e2e docker-up docker-e2e docker-down benchmark demo

COMPOSE = docker compose -f examples/enterprise-platform/docker-compose.yml

setup:
	uv sync --python 3.12 --all-packages --all-extras --dev

lint:
	uv run ruff check .

format:
	uv run ruff format .

test:
	uv run pytest -v

e2e:
	uv run pytest examples/enterprise-platform/tests/test_e2e_full_stack.py -vv

docker-up:
	$(COMPOSE) up -d --build --wait

docker-e2e:
	RUN_DOCKER_E2E=1 uv run pytest examples/enterprise-platform/tests/test_docker_e2e.py -vv

docker-down:
	$(COMPOSE) down

benchmark:
	uv run python examples/enterprise-platform/loadtests/run_concurrency_benchmark.py

demo:
	uv run uvicorn backend_bff.app:app --host 127.0.0.1 --port 8001 --reload
