.PHONY: setup lint format test e2e docker-up docker-e2e docker-down benchmark demo

setup:
	uv sync --python 3.12

lint:
	uv run ruff check .

format:
	uv run ruff format .

test:
	uv run pytest -v

e2e:
	uv run pytest tests/test_e2e_full_stack.py -vv

docker-up:
	docker compose up -d --build --wait

docker-e2e:
	RUN_DOCKER_E2E=1 uv run pytest tests/test_docker_e2e.py -vv

docker-down:
	docker compose down

benchmark:
	uv run python loadtests/run_concurrency_benchmark.py

demo:
	uv run uvicorn backend_bff.app:app --host 127.0.0.1 --port 8001 --reload
