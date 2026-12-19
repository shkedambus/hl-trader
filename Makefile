.DEFAULT_GOAL := help

COMPOSE ?= docker compose
TOP ?= 10
CANDIDATES ?= $(TOP)
ARGS ?=

APP = $(COMPOSE) run --rm -T --no-deps app
CHECKS = $(COMPOSE) run --rm -T --no-deps checks

.PHONY: help build build-app build-checks db-up db-init db-shell pgadmin scan scan-preview rescore poll lint test check down

help:
	@printf '%s\n' \
	  'make build                Собрать образы приложения и проверок' \
	  'make db-up                Поднять PostgreSQL и дождаться готовности' \
	  'make db-init              Создать или обновить схему БД' \
	  'make db-shell             Открыть psql' \
	  'make pgadmin              Запустить pgAdmin на http://127.0.0.1:5050' \
	  'make scan CANDIDATES=20          Оценить кандидатов и сохранить результаты' \
	  'make scan-preview CANDIDATES=20  Оценить кандидатов без записи в БД' \
	  'make rescore              Пересчитать вердикты по сохранённым метрикам' \
	  'make poll                 Один раз опросить позиции отслеживаемых' \
	  'make lint                 Запустить Ruff и mypy' \
	  'make test                 Запустить pytest с PostgreSQL' \
	  'make check                Запустить Ruff, mypy и все тесты' \
	  'make down                 Остановить контейнеры, сохранив данные БД'

build: build-app build-checks

build-app:
	$(COMPOSE) build app

build-checks:
	$(COMPOSE) build checks

db-up:
	$(COMPOSE) up -d --wait postgres

db-init: db-up build-app
	$(APP) db-init

db-shell: db-up
	$(COMPOSE) exec postgres psql -U hl_trader -d hl_trader

pgadmin: db-init
	$(COMPOSE) up -d --wait pgadmin

scan: db-init
	$(APP) scan --save --candidates "$(CANDIDATES)" $(ARGS)

scan-preview: build-app
	$(APP) scan --candidates "$(CANDIDATES)" $(ARGS)

rescore: db-init
	$(APP) rescore $(ARGS)

poll: db-init
	$(APP) poll

lint: build-checks
	$(CHECKS) ruff check src tests
	$(CHECKS) ruff format --check src tests
	$(CHECKS) mypy src tests

test: db-up build-checks
	$(CHECKS) pytest $(ARGS)

check: lint test build-app
	$(APP) --help > /dev/null

down:
	$(COMPOSE) --profile tools down
