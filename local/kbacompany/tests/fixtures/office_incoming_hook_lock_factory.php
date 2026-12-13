<?php
// PHPUnit fixture only (DOC-W3, review #196 p.1). Never configured outside tests.

defined('MOODLE_INTERNAL') || die();

/**
 * A real database lock factory that, right after a matching lock has been acquired, runs a one-shot hook. The hook
 * stands for another request that completes while this request was waiting for that lock (for example a role or
 * membership revocation), so the code after the wait must see its effect. Enabled per test via $CFG->lock_factory;
 * advanced_testcase restores $CFG after the test.
 */
class local_kbacompany_office_incoming_hook_lock_factory extends \core\lock\db_record_lock_factory {
    /** @var callable[] resource prefix => hook, each run once */
    public static $hooks = [];

    /** @var string[] resources acquired, in order */
    public static $acquired = [];

    public function get_lock($resource, $timeout, $maxlifetime = 86400) {
        $lock = parent::get_lock($resource, $timeout, $maxlifetime);
        if ($lock) {
            self::$acquired[] = (string)$resource;
            foreach (self::$hooks as $prefix => $hook) {
                if (strpos((string)$resource, (string)$prefix) === 0) {
                    unset(self::$hooks[$prefix]);
                    $hook();
                }
            }
        }
        return $lock;
    }
}
