# Sentinel

**ESP32-S3 Fault Recovery Engine & OTA Delivery Pipeline** — an embedded reliability layer built on ESP-IDF `v5.5.5` and FreeRTOS that detects boot loops in NVS, isolates failing firmware behind a UART Safe Mode REPL, provisions credentials over NimBLE GATT, and streams TLS firmware updates from a Spring Boot `4.1.0` backend with A/B partition rollback.

> If the application crashes before proving stability, Sentinel intercepts startup below application logic so the device stays diagnosable and recoverable without physical reflashing.

---

## 1. Headline Overview & System Architecture

Sentinel pairs a firmware recovery engine (`Sentinel-Engine v1.1.0`, ESP32-S3, 8 MB flash) with a minimal HTTPS OTA server (`sentinel-api`, Java 21 / Spring Boot 4.1.0), a stdlib-only Python binary verification/publishing tool (`tools/sentinel.py`), and a multi-container `Jenkinsfile`.

```mermaid
flowchart TB
    subgraph Device["ESP32-S3 - Sentinel-Engine v1.1.0"]
        BOOT["app_main boot check"]
        NVS["NVS namespace Debug"]
        SAFE["Safe Mode and UART REPL"]
        BLE["NimBLE GATT Provisioning"]
        WIFI["Wi-Fi STA and SNTP"]
        OTA["perform_ota_task - HTTPS client"]
        VALID["loop_validation_task - 2 s stabilize"]
        AB["A/B Flash - ota_0 and ota_1"]
    end

    subgraph Server["Spring Boot 4.1 - Java 21"]
        API["OTAController - port 8443 TLS"]
        SVC["OTAService - 8 KB SHA-256"]
        BIN["firmware_binaries"]
    end

    subgraph CI["Tooling and CI/CD"]
        PY["tools/sentinel.py verify and publish"]
        JK["Jenkinsfile - 3 Docker images"]
    end

    BOOT --> NVS
    BOOT -->|"boot_count >= 3"| SAFE
    BOOT -->|"boot_count < 3"| VALID
    VALID -->|"clear boot_count and cancel rollback"| AB
    SAFE -->|"ota_force"| WIFI
    BOOT -->|"missing creds or timeout"| BLE
    BLE -->|"SSID, pass, server_ip"| WIFI
    BLE -->|"persist on connect"| NVS
    WIFI --> OTA
    OTA -->|"GET /api/ota/check"| API
    API --> SVC
    SVC --> BIN
    API -->|"200 stream + X-Sentinel-Hash or 304"| OTA
    OTA -->|"flash inactive slot"| AB
    PY -->|"sentinel_vX.Y.Z.bin"| BIN
    JK --> PY
```

### Repository Components

| Path | Stack / Artifact | Responsibility |
|---|---|---|
| `CMakeLists.txt` | CMake (`project(Sentinel-OS)`) | Top-level ESP-IDF project stub |
| `sentinel_firmware/` | ESP-IDF `v5.5.5`, C, FreeRTOS (`Sentinel-Engine VERSION 1.1.0`) | Production ESP32-S3 firmware, custom `partitions.csv`, `sdkconfig.defaults` |
| `sentinel_firmware/main/safe_mode/` | `debug.c`, `safe_cmd.c` | Wake/reset reporting, ELF core dump summary, `Sentinel>` UART REPL |
| `sentinel_firmware/main/nvs_store/` | `nvs_store.c` | NVS `"Debug"` handle, boot/crash counters, credential persistence |
| `sentinel_firmware/main/ble_prov/` | `prov_master.c`, `gap_evt.c`, `nimble_gatt.c` | NimBLE GAP advertising (`ESP32_Node`) & GATT provisioning service |
| `sentinel_firmware/main/wifi/` | `wifi.c` | Wi-Fi STA init, retry loop (`max_retry = 5`), `app_evt_group` |
| `sentinel_firmware/main/ota/` | `ota.c`, `sentinel_cert.pem` | HTTPS OTA begin, `X-Sentinel-Hash` capture, `304` abort handling |
| `sentinel_firmware/main/tasks/` | `ota_task.c`, `w_task.c`, `server_task.c` | FreeRTOS OTA streaming loop, Wi-Fi/server provisioning triggers |
| `sentinel_firmware/main/wdt/` | `wdt.c` | Task Watchdog reconfiguration for Core 1 during OTA |
| `sentinel_firmware/main/abstractions/` | `abstractions.c`, `abstractions.h` | `printMutex`, `mutex_log()`, `CHECK_ERR()` macro |
| `sentinel_firmware/test_app/` | ESP-IDF Unity (`sentinel_tests`) | Target unit tests (`test_nvs.c`, `test_ota.c`) with `--wrap=sentinel_ota_abort` |
| `sentinel_server/sentinel-api/` | Spring Boot `4.1.0`, Java `21`, Maven | PKCS#12 TLS OTA server on port `8443`, `OTAController`, `OTAService`, `SecurityConfig` |
| `tools/sentinel.py` | Python 3 stdlib (`python:3.12-slim`) | ESP image header gates, version check, `manifest.json`, atomic publish rename |
| `Makefile` | GNU Make (Windows IDF `v5.5.5` defaults) | Wraps `idf.py` firmware/test targets and `tools/sentinel.py` gates |
| `Jenkinsfile` | Jenkins declarative pipeline | Multi-container build, test, keystore verification, and artifact packaging |

---

## 2. Boot Integrity, Safe Mode & Recovery CLI

Boot integrity runs immediately at the top of `app_main()` before Wi-Fi, BLE, or application tasks are started.

```mermaid
flowchart LR
    RST["Hardware Reset"] --> INIT["init_nvs - open Debug"]
    INIT -->|"NVS error"| SM["Safe Mode REPL"]
    INIT -->|"OK"| INC["isBootLoop - increment boot_count"]
    INC -->|"count >= 3"| SM
    INC -->|"count < 3"| LV["loop_validation_task - Core 0"]
    LV -->|"delay 2000 ms"| CLR["nvs_reset 0 - clear boot_count"]
    CLR --> MARK["esp_ota_mark_app_valid_cancel_rollback"]
    SM -->|"ota_force"| FOTA["perform_ota_task - Core 1"]
    SM -->|"clear"| CRST["nvs_reset 1 - reset both counters"]
    SM -->|"crash_report"| CD["esp_core_dump_get_summary"]
```

### Boot-Loop NVS Threshold

- `init_nvs()` initializes flash and opens namespace `"Debug"` (`NVS_READWRITE`). On `ESP_ERR_NVS_NO_FREE_PAGES` or `ESP_ERR_NVS_NEW_VERSION_FOUND`, it erases and re-initializes NVS. Any remaining failure immediately enters `activate_safe_mode()`.
- `isBootLoop()` calls `nvs_increment_cb("boot_count")`. When `"boot_count"` is absent (`ESP_ERR_NVS_NOT_FOUND`), it initializes to `1` and commits; subsequent boots increment and commit.
- **Threshold:** `n >= 3` triggers `activate_safe_mode()` and returns from `app_main()`.
- **Stabilization:** on normal boot (`boot_count < 3`), `loop_validation_task` waits `2000 ms` (`pdMS_TO_TICKS(2000)`), calls `nvs_reset(0)` (resets `"boot_count"` to `0` while leaving `"crash_count"` intact), and calls `esp_ota_mark_app_valid_cancel_rollback()`. Calling rollback cancel from the `factory` slot logs an error, which is expected.

### Safe Mode Diagnostics & Core Dump Summary

`activate_safe_mode()` silences ESP logging (`esp_log_level_set("*", ESP_LOG_NONE)`), clears the terminal (`\033[2J\033[H`), and reports:
- **Wake reason** (`esp_wake_reason()`): `ESP_SLEEP_WAKEUP_TIMER`, `ESP_SLEEP_WAKEUP_EXT0`, standard power-on/RST, or raw cause mask.
- **Reset reason** (`esp_rst_reason()`): `ESP_RST_POWERON`, `ESP_RST_WDT`, `ESP_RST_TASK_WDT`, `ESP_RST_SW`, or numeric code.
- **Core dump summary** (`check_panic_data()`): backed by flash ELF core dumps (`CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH=y`, `coredump` partition at `0x590000`, `64 KB`). Calls `esp_core_dump_get_summary()` and prints `exc_task`, `ex_info.exc_cause`, `exc_pc`, `ex_info.exc_vaddr`, `SP`, and `*(ex_info.exc_a)` (labeled `Return Addr LR (A0)`).

### Recovery CLI (`Sentinel> ` REPL)

Initialized via `esp_console_new_repl_uart()` on `CONFIG_ESP_CONSOLE_UART_NUM` with `max_history_len = 10` (plus built-in `help`). All commands reject extra arguments.

| Command | Implementation | Behavior |
|---|---|---|
| `clear` | `do_clear_nvs` | Calls `nvs_reset(1)`, zeroing and committing both `boot_count` and `crash_count` |
| `ota_force` | `do_force_ota` | Guarded by `isOtaRunning`; loads `wifi_ssid`, `wifi_pass`, `server_ip` from NVS, connects Wi-Fi (10 s timeout), runs SNTP `sync_time()`, spawns `OtaForce` (`perform_ota_task`) on Core 1 |
| `reboot` | `do_reboot` | Executes `esp_restart()` |
| `crash_report` | `do_core_dump` | Allocates `esp_core_dump_summary_t`, runs `check_panic_data()`, frees buffer |
| `crash_clear` | `do_clear_dump` | Calls `esp_core_dump_image_erase()` to wipe the flash core dump partition |

---

## 3. RTOS & Concurrency Design

### FreeRTOS Task Layout

| Task Name | Entry Function | Core | Stack (bytes) | Priority | Lifecycle |
|---|---|---:|---:|---:|---|
| `LoopValid` | `loop_validation_task` | 0 | 4096 | 1 | Created on normal boot; delays `2000 ms`, clears `boot_count`, cancels rollback, `vTaskDelete(NULL)` |
| `wifiConnect` | `wifi_connect_task` | 1 | 4096 | 5 | Created on BLE fallback; waits on `wifi_task_handle`, delays `500 ms`, calls `wifi_conf()`, self-deletes |
| `serverConnect` | `server_prov_task` | 1 | 4096 | 5 | Created on BLE fallback; loops forever waiting on `server_ip_handle`, delays `500 ms`, sets `SVR_CONN_BIT` |
| *(NimBLE host)* | `ble_host_task` | IDF default | IDF default | IDF default | Launched via `nimble_port_freertos_init()`, runs `nimble_port_run()`, logs `xPortGetCoreID()` |
| `OtaUpdateTask` | `perform_ota_task` | 1 | 8192 | 2 | Created after Wi-Fi + SNTP on normal boot; downloads, flashes, reboots or self-deletes |
| `OtaForce` | `perform_ota_task` | 1 | 8192 | 2 | Created from Safe Mode `ota_force` with NVS `saved_ip`; same OTA loop as `OtaUpdateTask` |

### Synchronization Primitives

| Primitive | Scope | Contract |
|---|---|---|
| `app_evt_group` (`EventGroupHandle_t`) | `wifi.h` / `server_task.h` | `WIFI_CONN_BIT = (1 << 0)` set on `IP_EVENT_STA_GOT_IP`, cleared on `WIFI_EVENT_STA_DISCONNECTED`. `SVR_CONN_BIT = (1 << 1)` cleared in `trigger_server_prov()`, set by `server_prov_task`. |
| Wait timeouts | `main.c` / `safe_cmd.c` | Fast-path NVS Wi-Fi waits `WIFI_TIMEOUT` (`15000 ms`); Safe Mode `ota_force` waits `10000 ms`; BLE fallback waits `portMAX_DELAY` for both `WIFI_CONN_BIT` and `SVR_CONN_BIT`. |
| `wifi_task_handle` notification | `nimble_gatt.c` -> `w_task.c` | `pass_write()` copies SSID/pass into `dyn_ssid[33]` / `dyn_pass[85]` via `strlcpy()` and calls `xTaskNotifyGive()`. `wifi_connect_task` wakes via `ulTaskNotifyTake(pdTRUE, portMAX_DELAY)`. |
| `server_ip_handle` notification | `nimble_gatt.c` -> `server_task.c` | `server_ip_write()` triggers `xTaskNotifyGive()` after clearing `SVR_CONN_BIT`. `server_prov_task` wakes via `ulTaskNotifyTake(pdTRUE, portMAX_DELAY)`. |
| `printMutex` (`SemaphoreHandle_t`) | `abstractions.c` / `wifi.c` | Serializes UART output across tasks inside `mutex_log()` (256-byte format buffer `new_format[256]`) and inside `wifi_event_callback()`. Falls back to unlocked `esp_log_writev()` if `printMutex == NULL`. |

### Task Watchdog Feeding During OTA

`wdt_ota_conf()` (`sentinel_firmware/main/wdt/wdt.c`) reconfigures the ESP-IDF Task Watchdog with:
- `idle_core_mask = (1 << 1)` (monitors Core 1 idle task, matching `perform_ota_task` pinning)
- `timeout_ms = 15000`
- `trigger_panic = true`

Inside `perform_ota_task()`:
1. `wdt_ota_conf()` runs before opening the TLS session.
2. `esp_task_wdt_add(NULL)` is called **after** `init_ota()` succeeds and the HTTP `304` early exit is checked.
3. Every iteration of the `esp_https_ota_perform()` streaming loop calls `esp_task_wdt_reset()`.
4. On non-reboot exit, `esp_task_wdt_delete(NULL)` unsubscribes before `vTaskDelete(NULL)`.

---

## 4. Firmware Subsystem

### NimBLE GATT Provisioning

When NVS lacks credentials or saved Wi-Fi times out after `15000 ms`, `ble_prov_task()` initializes NimBLE with GAP device name `"ESP32_Node"`, `BLE_OWN_ADDR_PUBLIC`, undirected connectable / general discoverable advertising (`BLE_HS_FOREVER`), and advertises the 128-bit provisioning service UUID in the scan response. Advertising restarts automatically on disconnect or failed connect.

| Role | `BLE_UUID128_DECLARE` Bytes (LSB → MSB) | Max Len | Flags | Side Effect |
|---|---|---:|---|---|
| Primary Service | `0xed, 0x71, 0xa1, 0x2e, 0xd3, 0x75, 0x49, 0x73, 0xad, 0x57, 0x17, 0x72, 0xab, 0x39, 0x10, 0x11` | — | Primary | Provisioning service container |
| Wi-Fi SSID | `0x2d, 0x71, 0xa1, 0x20, 0x23, 0x75, 0x49, 0xb3, 0xad, 0x57, 0x17, 0x72, 0xab, 0xe9, 0x10, 0x12` | `32` (`MAX_SSID_LEN`) | `WRITE` | Copies into `wifi_ssid[33]` |
| Wi-Fi Password | `0x2d, 0x51, 0xa1, 0x20, 0x53, 0x75, 0x49, 0x93, 0xbd, 0x57, 0x17, 0x72, 0xab, 0x39, 0x10, 0x13` | `64` (`MAX_PASS_LEN`) | `WRITE` | Copies into `wifi_pass[65]`, triggers `wifi_connect_task` |
| Server IP / Host | `0x1d, 0xaf, 0xbd, 0x8d, 0x81, 0x94, 0x91, 0xe8, 0xe1, 0xe2, 0xb1, 0xb2, 0x9e, 0xa3, 0x67, 0xf7` | `64` (`MAX_SVR_LEN`) | `WRITE` | Copies into `server_ip[65]`, triggers `server_prov_task` |

- Reads return `BLE_ATT_ERR_READ_NOT_PERMITTED`; oversized writes return `BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN`.
- **Write ordering contract:** write SSID **before** Password, because `pass_write()` immediately invokes `trigger_wifi_provisioning(wifi_ssid, wifi_pass)`.
- `app_main()` commits `wifi_ssid` and `wifi_pass` to NVS once `WIFI_CONN_BIT` is set, and commits `server_ip` once `SVR_CONN_BIT` is set.

### NVS Persistence

All keys live in namespace `"Debug"` (`sentinel_firmware/main/nvs_store/nvs_store.c`):

| Key | Type | Written By | Cleared By |
|---|---|---|---|
| `boot_count` | `i32` | `isBootLoop()` via `nvs_increment_cb()` | `nvs_reset(0)` (2 s stabilize) or `nvs_reset(1)` (REPL `clear`) |
| `crash_count` | `i32` | *(reserved — not incremented yet)* | `nvs_reset(1)` (REPL `clear`) |
| `wifi_ssid` | `str` | `app_main()` after `WIFI_CONN_BIT` | — |
| `wifi_pass` | `str` | `app_main()` after `WIFI_CONN_BIT` | — |
| `server_ip` | `str` | `app_main()` after `SVR_CONN_BIT` | — |

### Custom A/B Partition Table (8 MB Flash)

Identical in `sentinel_firmware/partitions.csv` and `sentinel_firmware/test_app/partitions.csv`:

```mermaid
flowchart LR
    P1["nvs - 0x9000 - 16 KB"] --- P2["phy_init - 0xd000 - 4 KB"]
    P2 --- P3["otadata - 0xe000 - 8 KB"]
    P3 --- P4["factory - 0x10000 - 1.5 MB"]
    P4 --- P5["ota_0 - 0x190000 - 2 MB"]
    P5 --- P6["ota_1 - 0x390000 - 2 MB"]
    P6 --- P7["coredump - 0x590000 - 64 KB"]
```

| Partition | Type / SubType | Offset | Length | Size |
|---|---|---:|---:|---:|
| `nvs` | `data` / `nvs` | `0x9000` | `0x4000` | 16 KB |
| `phy_init` | `data` / `phy` | `0xd000` | `0x1000` | 4 KB |
| `otadata` | `data` / `ota` | `0xe000` | `0x2000` | 8 KB |
| `factory` | `app` / `factory` | `0x10000` | `0x180000` | 1.5 MB |
| `ota_0` | `app` / `ota_0` | `0x190000` | `0x200000` | 2 MB |
| `ota_1` | `app` / `ota_1` | `0x390000` | `0x200000` | 2 MB |
| `coredump` | `data` / `coredump` | `0x590000` | `0x10000` | 64 KB |

`sentinel_firmware/sdkconfig.defaults` enables `CONFIG_IDF_TARGET="esp32s3"`, `CONFIG_ESPTOOLPY_FLASHSIZE_8MB=y`, `CONFIG_PARTITION_TABLE_CUSTOM=y`, `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y`, `CONFIG_BT_ENABLED=y`, `CONFIG_BT_NIMBLE_ENABLED=y`, and `CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH=y`.

### HTTPS OTA Streaming & Rollback Cancellation

1. After Wi-Fi connects, `sync_time()` polls `pool.ntp.org` (up to 10 retries × `1000 ms`) for SNTP time sync.
2. `init_ota()` builds `https://<server_ip>:8443/api/ota/check?ver=<app_desc->version>` (`OTA_URL_SIZE = 256`), pins `sentinel_firmware/main/sentinel_cert.pem` (embedded via `EMBED_TXTFILES` as `_binary_sentinel_cert_pem_start`), enables `keep_alive_enable = true`, sets `timeout_ms = 15000`, and sets `skip_cert_common_name_check = true`.
3. `_http_event_handler()` captures `X-Sentinel-Hash` into `global_hash_header[65]` and records HTTP status on `HTTP_EVENT_ON_FINISH`.
4. `updated_check()` aborts cleanly via `sentinel_ota_abort()` when the backend returns `304`.
5. `esp_https_ota_perform()` streams chunks into the inactive slot, extracts `esp_app_desc_t` once for `validate_img_header()`, and feeds the Task Watchdog each iteration.
6. When `esp_https_ota_is_complete_data_received()` succeeds, `esp_https_ota_finish()` commits the boot slot and calls `esp_restart()`.
7. On the next boot, `loop_validation_task()` cancels bootloader rollback via `esp_ota_mark_app_valid_cancel_rollback()` after `2000 ms` of healthy execution.

### Firmware Unit Tests (`sentinel_firmware/test_app/`)

Built with Unity, `UNIT_TEST`, and `-Wl,--wrap=sentinel_ota_abort` (serial baud `115200`):
- `test_nvs.c` — `test_boot_loop_true_after_three_reboots`, `test_boot_loop_false_below_threshold`, `test_nvs_increment_cb_increments_by_one` (erases & re-inits NVS in `setUp()`, de-inits in `tearDown()`).
- `test_ota.c` — `test_updated_check_aborts_on_304`.

---

## 5. Backend OTA Server

`sentinel_server/sentinel-api/` is a Spring Boot `4.1.0` / Java `21` Maven service (`com.sentinel:sentinel-api:0.0.1-SNAPSHOT`).

### TLS & Configuration (`application.properties`)

| Property | Value / Source | Notes |
|---|---|---|
| `server.port` | `8443` | HTTPS only |
| `server.ssl.bundle` | `sentinel-bundle` | PKCS#12 (`classpath:keystore.p12`, alias `sentinel`) |
| `...key-store.password` | `${SERVER_PASS}` | Injected at runtime / CI |
| `sentinel.firmware.bin-dir` | `${BIN_PATH:../firmware_binaries/}` | Relative to `sentinel_server/sentinel-api/` |
| `server.tomcat.accesslog.*` | `enabled=true`, `logs/access.log`, `buffered=false` | Immediate flush per request |

### HTTP Contract (`OTAController.java` / `OTAService.java`)

- **Endpoint:** `GET /api/ota/check?ver=<current_version>`
- **Discovery:** Scans `BIN_DIR` for regular files ending in `.bin` and picks the newest by `lastModified()`. Throws `FileNotFoundException` (`HTTP 404`) if none exist.
- **Filename version contract:** parses `baseName.substring(baseName.lastIndexOf('v') + 1)` — e.g., `sentinel_v1.1.0.bin` resolves to `"1.1.0"`.
- **Responses:**
  - `304 Not Modified` (empty body) when `curr_ver.trim().equals(l_ver.trim())`.
  - `200 OK`, `Content-Type: application/octet-stream`, header `X-Sentinel-Hash: <lowercase hex SHA-256>`, body streamed via `FileSystemResource`.
- **Hashing:** `OTAService.calc_sha256()` computes SHA-256 incrementally using an `8192`-byte (`8 KB`) buffer so firmware images are never buffered whole into JVM heap for hashing.
- **Security (`SecurityConfig.java`):** CSRF disabled, `/api/ota/**` is `permitAll()`, all other routes require authentication (HTTP Basic enabled; `BCryptPasswordEncoder` bean declared).
- **Test:** `SentinelApiApplicationTests.contextLoads()`.

---

## 6. Tooling & CI/CD Pipeline

### Binary Verification & Publishing (`tools/sentinel.py`)

Stdlib-only Python 3 CLI (runs unchanged in `python:3.12-slim`). Currently implements `verify` and `publish`.

**Binary header gates (evaluated cheapest-first):**

| Gate | Offset / Rule | Expected | Catches |
|---|---|---|---|
| Size / readability | File exists, `> 0`, `>= 0x70` bytes | Valid head read | Missing, empty, or truncated files |
| 1. ESP image magic | Byte `0x00` | `0xE9` | Non-ESP files (text, zips, jars) |
| 2. Partition fit | File size | `<= 0x200000` (2 MB `ota_0`) | Oversized images that would fail mid-flash |
| 3. App descriptor magic | `0x20` (`uint32` LE) | `0xABCD5432` | `bootloader.bin` & `ota_data_initial.bin` (also start with `0xE9`) |
| 4. Version agreement | `0x30` (32 B NUL-terminated ASCII) | Non-empty and matches `project(... VERSION x.y.z)` in `sentinel_firmware/CMakeLists.txt` | Permanent `304` from binary/CMake mismatch (`0x50` `project_name != "Sentinel-Engine"` warns only) |

**Subcommands:**
- `python tools/sentinel.py verify --bin <path>` — runs all gates and prints size (% of `ota_0`), version, project, and SHA-256.
- `python tools/sentinel.py publish --bin <path> [--dry-run] [--out dist] [--dest sentinel_server/firmware_binaries]` — gates first, writes `<out>/manifest.json` (`version`, `file`, `sha256`, `size`, `source`), renames to `sentinel_v<version>.bin` (matching `OTAService`'s filename contract), and copies with `shutil.copy2` (preserves mtime). `--dry-run` skips copying (CI mode). Warns if the destination version already exists.

**Exit codes (CI contract):**

| Code | Meaning |
|---:|---|
| `0` | Verification / publish succeeded |
| `2` | Reserved for planned `serve` subcommand (device aborted mid-stream) |
| `3` | Reserved for planned `serve` subcommand (timed out waiting for device) |
| `4` | Binary failed a gate or version mismatch |

### `Makefile` Targets

Defaults target Windows ESP-IDF `v5.5.5` (`PORT ?= COM5`, `IDF_CCACHE_ENABLE := 1`, override any path on CLI). The IDF existence check is skipped for Python-only targets so `make verify` runs with no IDF installed.

| Group | Targets |
|---|---|
| Firmware | `build`, `flash`, `mon`, `menuconfig`, `erase-flash`, `reconfig`, `clean`, `set-target` |
| Unit tests | `build-test`, `flash-test`, `mon-test`, `reconf-test`, `set-target-test` |
| Tooling | `verify`, `publish-dry`, `publish`, `verify-adversarial` (verifies `bootloader.bin`, `ota_data_initial.bin`, `README.md` fail with exit `4`, then `Sentinel-Engine.bin` passes with `0`), `clean-dist` |

### Multi-Container `Jenkinsfile`

Triggers via `pollSCM('* * * * *')`, 20-minute timeout, `disableConcurrentBuilds()`, keeps 25 builds.

| Stage | Docker Image | Condition | Key Steps |
|---|---|---|---|
| `Firmware build` | `espressif/idf:v5.5.5` | `changeset "sentinel_firmware/**"` | Conditional `idf.py set-target esp32s3` + `idf.py build` |
| `Firmware tests build` | `espressif/idf:v5.5.5` | `changeset "sentinel_firmware/**"` | Conditional `idf.py set-target esp32s3` + `idf.py build` in `test_app` |
| `Backend build & test` | `eclipse-temurin:21-jdk` | `changeset "sentinel_server/**"` or empty changeset | Copies Jenkins `sentinel-keystore` credential to `src/main/resources/keystore.p12`, runs `./mvnw -B package` with `SERVER_PASS`, asserts `BOOT-INF/classes/keystore.p12` is inside the JAR, records surefire JUnit XML |
| `Verify & package firmware` | `python:3.12-slim` | Always | Runs `tools/sentinel.py verify` + `publish --dry-run --out dist`, prints `dist/manifest.json`, archives `dist/*` with fingerprinting |

---

## 7. Findings, Security Boundaries & Roadmap

### Honest Caveats in Current Code

| Area | Finding | Source |
|---|---|---|
| Integrity check | `X-Sentinel-Hash` is captured and logged, **not yet hashed/compared** against the downloaded image before `esp_https_ota_finish()` | `ota_task.c` |
| TLS verification | `skip_cert_common_name_check = true` (self-signed `sentinel_cert.pem` is pinned, but CN/SAN is not matched against the server IP) | `ota.c` |
| Endpoint auth | `/api/ota/**` is `permitAll()`. `spring-boot-starter-oauth2-resource-server` is in `pom.xml` but not wired into `SecurityConfig` | `SecurityConfig.java`, `pom.xml` |
| Anti-rollback | `validate_img_header()` logs versions and unconditionally returns `ESP_OK` (no version comparison) | `ota.c` |
| Abort fallthrough | If `validate_img_header()` ever returns non-`ESP_OK`, `ota_task.c` calls `esp_https_ota_abort()` and breaks into `esp_https_ota_is_complete_data_received()` on the aborted handle | `ota_task.c` |
| BLE teardown & security | NimBLE is not stopped/deinitialized after Wi-Fi connects (despite the log message in `w_task.c`); GATT writes are unencrypted/unauthenticated; `server_ip_write()` logs "saved to NVS" before `app_main()` commits it | `w_task.c`, `nimble_gatt.c` |
| Crash diagnostics | `crash_count` is cleared by `clear` but never incremented anywhere; `check_panic_data()` prints live CLI `SP` instead of the crashed task's SP; `do_clear_dump()` prints `"Cleared successfully."` unconditionally even on error | `nvs_store.c`, `debug.c`, `safe_cmd.c` |
| Buffer sizing / comments | `safe_cmd.c` sizes `saved_ssid`/`saved_pass`/`saved_ip` without `+ 1` for NUL termination (unlike `nimble_gatt.h`); `loop_validation_task` comment says `10s check` but delays `2000 ms` | `safe_cmd.c`, `main.c` |
| Server discovery | `OTAService.getLatestFirmwarePath()` selects by file `mtime` rather than semver; filenames without `'v'` break version slicing | `OTAService.java` |
| CI scope | `test_app` is built in CI but not executed on QEMU/hardware; `Verify & package firmware` relies on the workspace retaining `Sentinel-Engine.bin` when `Firmware build` is skipped by `changeset` | `Jenkinsfile` |
| Unused / minor | `UpdateCheckResponse.java` is unused; `str_nvs_get()` error log prints `"NVS String Set failed."`; `prov_master.c` passes an extra `'W'` arg to `mutex_log()` | `sentinel_server/`, `nvs_store.c`, `prov_master.c` |

### Roadmap

- **On-device integrity & bug fixes:** Compute and verify SHA-256 against `X-Sentinel-Hash` before switching OTA slots; fix `ota_task.c` abort fallthrough, `do_clear_dump()` error path, `saved_*` NUL padding, and actual NimBLE teardown after Wi-Fi bring-up.
- **Tooling (`tools/sentinel.py`):** Implement `serve` and `deploy` subcommands using Tomcat's unbuffered access log to surface exit codes `2` (mid-stream abort) and `3` (timeout).
- **Security & backend:** Wire OAuth2/JWT or device auth onto `/api/ota/**`, enforce SAN/IP validation on TLS certs, replace `mtime` discovery with semantic version sorting, and containerize the Spring Boot OTA server.
- **Verification:** Expand Unity coverage across boot-loop, Safe Mode, and provisioning paths; add CMock component isolation; execute firmware tests in CI via QEMU or hardware-in-the-loop.