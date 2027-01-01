IDF_TOOLS_PATH      ?= C:\esp\v5.5.5\.espressif\v5.5.5
IDF_PATH            ?= C:\esp\v5.5.5\.espressif\v5.5.5\esp-idf
IDF_PYTHON_ENV_PATH ?= C:\Espressif\tools\python\v5.5.5\venv
IDF_PYTHON          ?= $(IDF_PYTHON_ENV_PATH)/Scripts/python.exe


export IDF_TOOLS_PATH
export IDF_PATH
export IDF_PYTHON_ENV_PATH
export IDF_CCACHE_ENABLE := 1
unexport IDF_TARGET

ifeq ($(wildcard $(IDF_PYTHON)),)
$(error IDF_PYTHON not found: $(IDF_PYTHON) — set IDF_PYTHON=... on the command line)
endif

# Extract PATH from idf_tools.py export (check=False so missing optional tools like riscv32-gdb don't abort)
IDF_ADD_PATHS := $(shell "$(IDF_PYTHON)" -c "import subprocess, sys; p = subprocess.run([sys.executable, r'$(IDF_PATH)/tools/idf_tools.py', 'export', '--format', 'key-value'], capture_output=True, text=True); print(next((l[5:].replace(';%PATH%', '').replace('%PATH%', '') for l in p.stdout.splitlines() if l.startswith('PATH=')), ''))")

export PATH := $(IDF_ADD_PATHS);$(PATH)

IDF = "$(IDF_PYTHON)" "$(IDF_PATH)/tools/idf.py"

PORT ?= COM5
FIRM_DIR := $(if $(wildcard sentinel_firmware/CMakeLists.txt),sentinel_firmware,.)
TEST_DIR := $(FIRM_DIR)/test_app

.PHONY: build menuconfig mon flash build clean erase-flash reconfig mon-test flash-test build-test reconf-test

menuconfig:
	$(IDF) -C $(FIRM_DIR) -p $(PORT) menuconfig 

#production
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

#tests
mon-test:
	$(IDF) -C $(TEST_DIR) -p $(PORT) flash monitor 

flash-test:
	$(IDF) -C $(TEST_DIR) -p $(PORT) flash 

build-test:
	$(IDF) -C $(TEST_DIR) build 
