#
# Project makefile for a SKA LOW MCCS SPSHW project.
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
#
PROJECT = ska-low-mccs-spshw
include .make/base.mk

########################################################################
# DOCS
########################################################################
include .make-uv/make/docs-uv.mk

DOCS_SPHINXOPTS = -W --keep-going
CLUSTER_DOMAIN ?= cluster.local## Domain used for naming Tango Device Servers
DOCGEN_OUTPUT_DIR := docs/src/device-interfaces		# DIFDoc output dir

ifeq (,$(filter clean,$(DOCS_TARGET_ARGS)))
docs-pre-build:
	uv sync --frozen --group docs
	uv run tangodocgen --timeout 120 --auto -o $(DOCGEN_OUTPUT_DIR)
endif

.PHONY: docs-pre-build

########################################################################
# PYTHON
########################################################################
include .make-uv/make/python-uv.mk

# TODO: Not supported by ska-python-uv yet
# PYTHON_LINE_LENGTH = 88
# PYTHON_LINT_TARGET = src tests  ## Paths containing python to be formatted and linted
# PYTHON_VARS_AFTER_PYTEST = --forked
# PYTHON_VARS_AFTER_PYTEST += "-n 16"
# PYTHON_TEST_FILE = tests
# PYTHON_VARS_BEFORE_PYTEST = timeout --foreground -k 120 -s INT 4800	# 1hr 20min t/o with 2min grace
# PYTHON_VARS_BEFORE_K8S_PYTEST = timeout --foreground -k 120 -s INT 4800

K8S_TEST_RUNNER_PYTEST_TARGET ?= tests/functional/

# python-uv.mk has no pre-format/pre-lint hooks (unlike .make/python.mk),
# so add the schema docs targets (defined below) as extra prerequisites.
python-format: python-pre-format
python-lint: python-pre-lint mypy

.PHONY: python-post-lint


########################################################################
# OCI
########################################################################
include .make/oci.mk

install-firmware:
	./download_firmware.sh

########################################################################
# HELM
########################################################################
include .make/helm.mk

HELM_CHARTS_TO_PUBLISH = ska-low-mccs-spshw

helm-pre-build:
	helm repo add skao https://artefact.skao.int/repository/helm-internal
	helm repo add daq https://gitlab.com/api/v4/projects/40346229/packages/helm/dev


########################################################################
# K8S
########################################################################
K8S_USE_HELMFILE = true
K8S_HELMFILE = helmfile.d/helmfile.yaml.gotmpl
# Timeout, in seconds, for `helmfile sync` in k8s-install-chart (10 minutes).
# Set before including .make/k8s.mk, which otherwise derives it from K8S_TIMEOUT.
HELMFILE_TIMEOUT ?= 600

ifdef CI_COMMIT_SHORT_SHA
K8S_HELMFILE_ENV ?= stfc-ci
else
K8S_HELMFILE_ENV ?= minikube-ci
endif

ifeq ($(filter $(K8S_HELMFILE_ENV),ral-1 ral-2 ral-3 ral-4 ral-5),$(K8S_HELMFILE_ENV))
KUBE_NAMESPACE := $(K8S_HELMFILE_ENV)
endif

include .make/k8s.mk
include .make/raw.mk
include .make/xray.mk

ifdef CI_REGISTRY_IMAGE
K8S_CHART_PARAMS += \
	--selector chart=ska-low-mccs-spshw \
	--selector chart=ska-tango-base \
	--selector chart=ska-sat-lmc \
	--set image.registry=$(CI_REGISTRY_IMAGE) \
	--set global.cluster_domain=$(CLUSTER_DOMAIN) \
	--set image.tag=$(VERSION)-dev.c$(CI_COMMIT_SHORT_SHA) \
	--set ska-tango-devices.deviceServerTypes.spshw.image.registry=$(CI_REGISTRY_IMAGE) \
	--set ska-tango-devices.deviceServerTypes.spshw.image.tag=$(VERSION)-dev.c$(CI_COMMIT_SHORT_SHA) \
	--set global.exposeAllDS=false
endif

JUNITXML_REPORT_PATH ?= build/reports/functional-tests.xml
CUCUMBER_JSON_PATH ?= build/reports/cucumber.json
JSON_REPORT_PATH ?= build/reports/report.json

K8S_TEST_RUNNER_PYTEST_OPTIONS = -v --true-context \
	--junitxml=$(JUNITXML_REPORT_PATH) \
	--cucumberjson=$(CUCUMBER_JSON_PATH) \
	--json-report --json-report-file=$(JSON_REPORT_PATH)

ifdef HW_DEPLOYMENT
K8S_TEST_RUNNER_PYTEST_OPTIONS += --hw-deployment
endif

ifdef K8S_PYTEST_EXTRA_ARGUMENTS
K8S_TEST_RUNNER_PYTEST_OPTIONS += $(K8S_PYTEST_EXTRA_ARGUMENTS)
endif

K8S_TEST_RUNNER_PIP_INSTALL_ARGS = -r tests/functional/requirements.txt

K8S_TEST_RUNNER_CHART_REGISTRY ?= https://artefact.skao.int/repository/helm-internal
K8S_TEST_RUNNER_CHART_NAME ?= ska-low-mccs-k8s-test-runner
K8S_TEST_RUNNER_CHART_TAG ?= 0.9.1

K8S_TEST_RUNNER_VOLUME_TO_MOUNT=daq-data

ifdef TANGO_HOST
K8S_TEST_RUNNER_CHART_OVERRIDES = --set global.tango_host=$(TANGO_HOST)
else
K8S_TEST_RUNNER_CHART_OVERRIDES = --set global.tango_host=databaseds-tango-base:10000  # TODO: This should be the default in the k8s-test-runner
endif

ifdef PASS_PROXY_CONFIG
FACILITY_HTTP_PROXY ?= $(http_proxy)
FACILITY_HTTPS_PROXY ?= $(https_proxy)
endif

ifdef FACILITY_HTTP_PROXY
K8S_TEST_RUNNER_CHART_OVERRIDES += --set global.http_proxy=$(FACILITY_HTTP_PROXY)
endif

ifdef FACILITY_HTTPS_PROXY
K8S_TEST_RUNNER_CHART_OVERRIDES += --set global.https_proxy=$(FACILITY_HTTPS_PROXY)
endif

ifdef K8S_TEST_RUNNER_VOLUME_TO_MOUNT
K8S_TEST_RUNNER_CHART_OVERRIDES += --set storage.volume_to_mount=$(K8S_TEST_RUNNER_VOLUME_TO_MOUNT)
endif

ifdef K8S_TEST_RUNNER_IMAGE_REGISTRY
K8S_TEST_RUNNER_CHART_OVERRIDES += --set image.registry=$(K8S_TEST_RUNNER_IMAGE_REGISTRY)
endif

ifdef K8S_TEST_RUNNER_IMAGE_NAME
K8S_TEST_RUNNER_CHART_OVERRIDES += --set image.image=$(K8S_TEST_RUNNER_IMAGE_NAME)
endif

ifdef K8S_TEST_RUNNER_IMAGE_TAG
K8S_TEST_RUNNER_CHART_OVERRIDES += --set image.tag=$(K8S_TEST_RUNNER_IMAGE_TAG)
endif

ifdef CI_COMMIT_SHORT_SHA
K8S_TEST_RUNNER_CHART_RELEASE = k8s-test-runner-$(CI_COMMIT_SHORT_SHA)
else
K8S_TEST_RUNNER_CHART_RELEASE = k8s-test-runner
endif

K8S_TEST_RUNNER_PIP_INSTALL_COMMAND =
ifdef K8S_TEST_RUNNER_PIP_INSTALL_ARGS
K8S_TEST_RUNNER_PIP_INSTALL_COMMAND = pip install ${K8S_TEST_RUNNER_PIP_INSTALL_ARGS}
endif

K8S_TEST_RUNNER_WORKING_DIRECTORY ?= /home/tango

# Stream pod logs while the tests run and use them in place of the pod logs that
# k8sSaveLogs saves. kubectl logs only returns the current rotated log file, so a
# snapshot taken afterwards can miss the start of the run.
k8s-do-test:
	helm -n $(KUBE_NAMESPACE) upgrade --install --repo $(K8S_TEST_RUNNER_CHART_REGISTRY) \
		$(K8S_TEST_RUNNER_CHART_RELEASE) $(K8S_TEST_RUNNER_CHART_NAME) \
		--version $(K8S_TEST_RUNNER_CHART_TAG) $(K8S_TEST_RUNNER_CHART_OVERRIDES)
	kubectl -n $(KUBE_NAMESPACE) wait pod ska-low-mccs-k8s-test-runner \
		--for=condition=ready --timeout=$(K8S_TIMEOUT)
	kubectl -n $(KUBE_NAMESPACE) cp tests/ ska-low-mccs-k8s-test-runner:$(K8S_TEST_RUNNER_WORKING_DIRECTORY)/tests
	mkdir -p build/k8s-logs/stream ; \
	for pod in $$(kubectl -n $(KUBE_NAMESPACE) get pods -o name) ; do \
		kubectl -n $(KUBE_NAMESPACE) logs --follow $$pod > build/k8s-logs/stream/$${pod#pod/}-logs.txt 2>&1 & \
		log_pids="$$log_pids $$!" ; \
	done ; \
	kubectl -n $(KUBE_NAMESPACE) exec ska-low-mccs-k8s-test-runner -- bash -c \
		"cd $(K8S_TEST_RUNNER_WORKING_DIRECTORY) && \
		mkdir -p build/reports && \
		$(K8S_TEST_RUNNER_PIP_INSTALL_COMMAND) && \
		STATION_LABEL=$(STATION_LABEL) $(PYTHON_VARS_BEFORE_K8S_PYTEST) pytest $(K8S_TEST_RUNNER_PYTEST_OPTIONS) $(K8S_TEST_RUNNER_PYTEST_TARGET)" ; \
	EXIT_CODE=$$? ; \
	kill $$log_pids 2>/dev/null ; \
	kubectl -n $(KUBE_NAMESPACE) cp ska-low-mccs-k8s-test-runner:$(K8S_TEST_RUNNER_WORKING_DIRECTORY)/build/ ./build/ ; \
	source $(K8S_SUPPORT); \
	k8sSaveLogs $(KUBE_NAMESPACE); \
	rm -r build/k8s-logs/logs ; \
	mv build/k8s-logs/stream build/k8s-logs/logs ; \
	helm  -n $(KUBE_NAMESPACE) uninstall $(K8S_TEST_RUNNER_CHART_RELEASE) ; \
	echo $$EXIT_CODE > build/status
	exit $$EXIT_CODE

telmodel-deps:
	pip install --extra-index-url https://artefact.skao.int/repository/pypi-internal/simple ska-telmodel-client jsonschema jsonschema-specifications fqdn

k8s-pre-install-chart: telmodel-deps
k8s-pre-uninstall-chart: telmodel-deps

python-pre-format:
	uv run python docs/scripts/document_schemas.py

python-pre-lint:
	uv run python docs/scripts/document_schemas.py -c

.PHONY: docs-pre-build python-pre-format python-pre-lint python-post-format python-post-lint k8s-do-test k8s-pre-install-chart k8s-pre-uninstall-chart

########################################################################
# HELMFILE
########################################################################
helmfile-lint: telmodel-deps
	SKIPDEPS=""
	for environment in minikube-ci stfc-ci aa0.5 arcetri gmrt low-itf low-itf-minikube oxford ral-1 ral-2 ral-3 ral-4 ral-5 ; do \
        echo "Linting helmfile against environment '$$environment'" ; \
		helmfile -e $$environment lint $$SKIPDEPS; \
		EXIT_CODE=$$? ; \
		if [ $$EXIT_CODE -gt 0 ]; then \
		echo "Linting of helmfile against environment '$$environment' FAILED." ; \
		break ; \
		fi ; \
		SKIPDEPS="--skip-deps" ; \
	done ; \
	exit $$EXIT_CODE

.PHONY: helmfile-lint telmodel-deps



########################################################################
# PRIVATE OVERRIDES
########################################################################

-include PrivateRules.mak
