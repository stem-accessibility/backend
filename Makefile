# Usage: make test | make run | make migrate | make migrate-staging | make migration m="add foo column" | make migration-status | make image | make deploy-image
VENV := .venv
PYTHON := $(VENV)/bin/python
FLASK := $(VENV)/bin/flask
export FLASK_APP := src.app_factory:create_app

test:               ## run the unit tests
	$(PYTHON) -m unittest discover -s tests

run:                ## start the dev server on http://localhost:4999
	$(PYTHON) -m src.app

migrate:            ## apply pending migrations to DATABASE_URL
	$(FLASK) db upgrade

migrate-staging:    ## apply pending migrations to the staging database (reads .env.staging; prints the host first)
	@test -f .env.staging || { echo ".env.staging not found in backend/"; exit 1; }
	@set -a; . ./.env.staging; set +a; \
	$(PYTHON) -c "import os, sys; from urllib.parse import urlparse; u = os.environ.get('DATABASE_URL'); sys.exit('DATABASE_URL is not set in .env.staging') if not u else print('Migrating', urlparse(u).hostname, urlparse(u).path)" && \
	$(FLASK) db current && $(FLASK) db upgrade && $(FLASK) db current

migration:          ## autogenerate a migration from model changes (review it!)
	$(FLASK) db migrate -m "$(m)"

migration-status:   ## current revision and drift check
	$(FLASK) db current
	$(FLASK) db check

purge-job-images:   ## remove uploaded images stored in the jobs table (make purge-job-images DRY=1 to preview)
	$(FLASK) purge-job-images $(if $(DRY),--dry-run,)

# Build and deploy the container with cached layers (see cloudbuild.yaml). Run from a clean checkout of main.
GCP_PROJECT ?= accessflow-496218
GCP_REGION ?= us-west1
IMAGE_TAG ?= $(shell git rev-parse --short HEAD)
IMAGE_URL = $(GCP_REGION)-docker.pkg.dev/$(GCP_PROJECT)/cloud-run-source-deploy/accessflow-backend:$(IMAGE_TAG)

image:              ## build and push the image in Cloud Build, with layer caching
	@test -z "$$(git status --porcelain)" || { echo "Uncommitted changes would be built. Use a clean checkout of main."; exit 1; }
	gcloud builds submit --project $(GCP_PROJECT) --config cloudbuild.yaml --substitutions _TAG=$(IMAGE_TAG) .

deploy-image:       ## deploy that image: make deploy-image SERVICE=accessflow-backend-staging (or accessflow-backend)
	@test -n "$(SERVICE)" || { echo "Set SERVICE=accessflow-backend-staging or SERVICE=accessflow-backend"; exit 1; }
	gcloud run deploy $(SERVICE) --project $(GCP_PROJECT) --region $(GCP_REGION) --image $(IMAGE_URL)
