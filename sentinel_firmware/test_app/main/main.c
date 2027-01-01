#include "unity.h"

void force_link_nvs(void);
void force_link_ota(void);

//nvs tests
extern void test_boot_loop_true_after_three_reboots(void);
extern void test_boot_loop_false_below_threshold(void);
extern void test_nvs_increment_cb_increments_by_one(void);

//ota tests
extern void test_updated_check_aborts_on_304(void);

void app_main(void) {
    force_link_nvs();
    force_link_ota();

    UNITY_BEGIN();
    RUN_TEST(test_boot_loop_true_after_three_reboots);
    RUN_TEST(test_boot_loop_false_below_threshold);
    RUN_TEST(test_nvs_increment_cb_increments_by_one);
    RUN_TEST(test_updated_check_aborts_on_304);
    UNITY_END();
}