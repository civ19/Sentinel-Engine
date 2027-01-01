#include "unity.h"
#include "ota.h"
#include "esp_https_ota.h"

void test_updated_check_aborts_on_304(void) {
    int mock_addr = 0;
    esp_https_ota_handle_t mock_handle = (esp_https_ota_handle_t)&mock_addr;

    esp_err_t ret = updated_check(mock_handle, 304);

    TEST_ASSERT_EQUAL(ESP_OK, ret);
}

void force_link_ota(void) {}