.PHONY: init start stop logs

init:
	@echo "Setting up virtual environment and installing dependencies..."
	@if [ ! -d ".venv" ]; then python3 -m venv .venv; fi
	@.venv/bin/pip install -e .

start:
	@echo "Booting Neo4j..."
	@docker compose up -d neo4j
	@echo "Starting KryptoDB Daemon in the background..."
	@uv run uvicorn kryptodb.daemon.app:app --port 8000 & echo $$! > .daemon.pid
	@echo "KryptoDB is starting (it waits for Neo4j). API: http://localhost:8000/docs"

stop:
	@echo "Stopping KryptoDB Daemon..."
	@if [ -f .daemon.pid ]; then kill `cat .daemon.pid` || true; rm .daemon.pid; fi
	@echo "Stopping storage layer..."
	@docker compose down

logs:
	@docker compose logs -f
