DATABASE_URL ?= postgresql://aggregator:aggregator@localhost:5433/aggregator
export DATABASE_URL

.PHONY: test db demo analyze

test:
	python -m pytest

db:
	docker compose up -d --wait

# One poll over five public boards into Postgres, then the analyses.
demo: db
	AGGREGATOR_SOURCES=config/sources.demo.yaml python aggregator/ats_poller.py --refresh-endpoints --bootstrap
	python scripts/analyze.py

analyze:
	python scripts/analyze.py
