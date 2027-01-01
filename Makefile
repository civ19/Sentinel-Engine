# The firmware builds with idf.py (sentinel_firmware/) and the backend with
# Maven (sentinel_server/). This Makefile wraps only the verify/publish path,
# which lives in tools/sentinel.py.
#
# Every path is overridable. `make verify FW_BIN=other/build.bin` because
# as soon as the project version bumps, the binary name changes with it
#
# Tooling targets (verify/publish/publish-dry/verify-adversarial/clean-dist)
# are repo-root only -- $(CLI) is relative, so `make verify` must be run from
# the repo root. The IDF targets work from either place via $(FIRM_DIR).

PY  ?= python
CLI := tools/sentinel.py

DIST ?= dist
DEST ?= sentinel_server/firmware_binaries

IDF_TOOLS_PATH      ?= C:\esp\v5.5.5\.espressif\v5.5.5
IDF_PATH            ?= C:\esp\v5.5.5\.espressif\v5.5.5\esp-idf
IDF_PYTHON_ENV_PATH ?= C:\Espressif\tools\python\v5.5.5\venv
IDF_PYTHON          ?= $(IDF_PYTHON_ENV_PATH)/Scripts/python.exe

export IDF_TOOLS_PATH
export IDF_PATH
export IDF_PYTHON_ENV_PATH
export IDF_CCACHE_ENABLE := 1
unexport IDF_TARGET

PORT ?= COM5
FIRM_DIR := $(if $(wildcard sentinel_firmware/CMakeLists.txt),sentinel_firmware,.)
TEST_DIR := $(FIRM_DIR)/test_app

FW_BIN   ?= $(FIRM_DIR)/build/Sentinel-Engine.bin
BOOT_BIN ?= $(FIRM_DIR)/build/bootloader/bootloader.bin
OTA_BIN  ?= $(FIRM_DIR)/build/ota_data_initial.bin

.DEFAULT_GOAL := build

# IDF guard, only when an IDF target is actually wanted 
# $(error) fires at parse time, so an unconditional one also kills
# `make verify` -- and verify needs no IDF at all, it's stdlib python on a file.
GOALS := $(or $(MAKECMDGOALS),build)
IDF_TARGETS := build build-test flash flash-test mon mon-test menuconfig \
               erase-flash reconfig reconf-test clean set-target set-target-test

ifneq ($(filter $(IDF_TARGETS),$(GOALS)),)
  ifeq ($(wildcard $(IDF_PYTHON)),)
    $(error IDF_PYTHON not found: "$(IDF_PYTHON)" -- set IDF_PYTHON=... on the command line)
  endif

  # Extract PATH from idf_tools.py export (check=False so missing optional tools like riscv32-gdb don't abort)
  IDF_ADD_PATHS := $(shell "$(IDF_PYTHON)" -c "import subprocess, sys; p = subprocess.run([sys.executable, r'$(IDF_PATH)/tools/idf_tools.py', 'export', '--format', 'key-value'], capture_output=True, text=True); print(next((l[5:].replace(';%PATH%', '').replace('%PATH%', '') for l in p.stdout.splitlines() if l.startswith('PATH=')), ''))")
endif

# empty IDF_ADD_PATHS would give PATH a leading ';' == an empty entry
ifneq ($(strip $(IDF_ADD_PATHS)),)
export PATH := $(IDF_ADD_PATHS);$(PATH)
endif

IDF = "$(IDF_PYTHON)" "$(IDF_PATH)/tools/idf.py"

.PHONY: build menuconfig mon flash clean erase-flash reconfig mon-test flash-test build-test reconf-test set-target set-target-test
.PHONY: verify publish publish-dry verify-adversarial clean-dist

menuconfig:
	$(IDF) -C $(FIRM_DIR) -p $(PORT) menuconfig 

#Production/main cmds
mon:
	$(IDF) -C $(FIRM_DIR) -p $(PORT) flash monitor

flash:
	$(IDF) -C $(FIRM_DIR) -p $(PORT) flash

build:
	$(IDF) -C $(FIRM_DIR) build

erase-flash:
	$(IDF) -C $(FIRM_DIR) -p $(PORT) erase-flash

reconfig:
	powershell -NoProfile -Command "Remove-Item -Force '$(FIRM_DIR)/sdkconfig' -ErrorAction SilentlyContinue"
	$(IDF) -C $(FIRM_DIR) reconfigure

reconf-test:
	powershell -NoProfile -Command "Remove-Item -Force '$(TEST_DIR)/sdkconfig' -ErrorAction SilentlyContinue"
	$(IDF) -C $(TEST_DIR) reconfigure

clean:
	$(IDF) -C $(FIRM_DIR) clean

# hand the chip to idf.py explicitly: it drops build/ itself and writes
# CONFIG_IDF_TARGET into a fresh sdkconfig, instead of hoping a defaults line
# was honoured. this is the fix for the build-was-for-esp32-not-esp32s3 thing.
set-target:
	$(IDF) -C $(FIRM_DIR) set-target esp32s3

set-target-test:
	$(IDF) -C $(TEST_DIR) set-target esp32s3

#tests
mon-test:
	$(IDF) -C $(TEST_DIR) -p $(PORT) flash monitor 

flash-test:
	$(IDF) -C $(TEST_DIR) -p $(PORT) flash 

build-test:
	$(IDF) -C $(TEST_DIR) build 

#Tooling

verify:
	$(PY) $(CLI) verify --bin $(FW_BIN)

# CI mode: gate + manifest, copy nothing.
publish-dry:
	$(PY) $(CLI) publish --bin $(FW_BIN) --dry-run --out $(DIST)

# Install into the server's firmware directory under the name it expects.
publish:
	$(PY) $(CLI) publish --bin $(FW_BIN) --dest $(DEST)

# the checkpoint: actually proving the gate closes
# The `-` prefix tells make to keep going after a non-zero exit, so you get
# all four results in one run instead of one per run. make will print
# "Error 4 (ignored)" for the first three -- that IS the confirmation.
verify-adversarial:
	@echo "== expect FAIL, exit 4 =="
	-$(PY) $(CLI) verify --bin $(BOOT_BIN)
	-$(PY) $(CLI) verify --bin $(OTA_BIN)
	-$(PY) $(CLI) verify --bin README.md
	@echo "== expect OK, exit 0 =="
	$(PY) $(CLI) verify --bin $(FW_BIN)

# rm -rf doesnt exist in cmd.exe, so go through python. Otherwise this
# fyi, target is a Windows-only landmine that will bite the first Linux runner.
clean-dist:
	$(PY) -c "import shutil; shutil.rmtree('$(DIST)', ignore_errors=True)"